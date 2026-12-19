"""Casos límite de `RequestBodyLimitMiddleware`: content-type, rutas, Content-Length, multiarchivo, respuestas, ajuste de configuración."""
import asyncio
import json
import logging
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import anyio

from api import database, main as api_main
from test_request_body_limits import BodyLimitTestCase, MULTIPART, Result, multipart_body, streaming_chunks

ROOT = Path(__file__).resolve().parents[1]
Middleware = api_main.RequestBodyLimitMiddleware


async def stub_post(
    path: str, chunks: list[bytes], content_type: str | None, method: str = "POST",
    declared: str | None = None, extra_headers: list | None = None,
) -> Result:
    """Ejecuta SOLO el middleware sobre una app que drena el cuerpo y responde 200 (sin auth ni BD)."""
    result = Result()
    pending = list(chunks)

    async def app(scope, receive, send):
        while True:
            message = await receive()
            if message["type"] != "http.request" or not message.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive() -> dict:
        result.reads += 1
        chunk = pending.pop(0) if pending else b""
        result.bytes_read += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": bool(pending)}

    async def send(message: dict) -> None:
        if message["type"] == "http.response.start":
            result.status = message["status"]
            result.headers = dict(message["headers"])
        elif message["type"] == "http.response.body":
            result.body += message.get("body", b"")

    headers = list(extra_headers or [])
    if content_type is not None:
        headers.append((b"content-type", content_type.encode("latin-1")))
    if declared is not None:
        headers.append((b"content-length", declared.encode()))
    scope = {"type": "http", "method": method, "path": path, "headers": headers}
    await Middleware(app)(scope, receive, send)
    return result


def stub(*args, **kwargs) -> Result:
    return asyncio.run(stub_post(*args, **kwargs))


class ContentTypeLimitTests(BodyLimitTestCase):
    FORM_TYPES = [
        MULTIPART,
        "Multipart/Form-Data; boundary=abc",
        "MULTIPART/FORM-DATA;boundary=abc",
        "multipart/form-data ;   boundary=abc",
        "  multipart/form-data  ; boundary=abc",
        "multipart/form-data",
        "application/x-www-form-urlencoded",
        "Application/X-WWW-Form-Urlencoded; charset=UTF-8",
    ]
    GENERAL_TYPES = [
        "application/json", "application/json; charset=utf-8", "application/pdf",
        "text/plain", "multipart/mixed; boundary=abc", "multipart/form-datax", "",
    ]

    def setUp(self) -> None:
        super().setUp()
        self.limits(MAX_FORM_BODY_BYTES=100, MAX_REQUEST_BODY_BYTES=1000, MAX_MULTI_FILE_FORM_BODY_BYTES=500)

    def test_form_content_type_variants_use_the_form_limit(self) -> None:
        for content_type in self.FORM_TYPES:
            with self.subTest(content_type=content_type):
                self.assertEqual(stub("/api/x", [b"x" * 100], content_type).status, 200)
                over = stub("/api/x", [b"x" * 101], content_type)
                self.assertEqual(over.status, 413)
                self.assertIn("100 bytes", json.loads(over.body)["detail"])

    def test_other_content_types_use_the_general_limit(self) -> None:
        for content_type in self.GENERAL_TYPES:
            with self.subTest(content_type=content_type):
                self.assertEqual(stub("/api/x", [b"x" * 900], content_type).status, 200)
                self.assertEqual(stub("/api/x", [b"x" * 1001], content_type).status, 413)

    def test_missing_content_type_uses_the_general_limit(self) -> None:
        self.assertEqual(stub("/api/x", [b"x" * 900], None).status, 200)
        self.assertEqual(stub("/api/x", [b"x" * 1001], None).status, 413)

    def test_declared_length_uses_the_same_per_type_limit(self) -> None:
        self.assertEqual(stub("/api/x", [b"x"], "Multipart/Form-Data; boundary=a", declared="101").status, 413)
        self.assertEqual(stub("/api/x", [b"x"], "application/pdf", declared="101").status, 200)

    def test_put_and_patch_are_limited_too(self) -> None:
        for method in ("PUT", "PATCH"):
            with self.subTest(method=method):
                self.assertEqual(stub("/api/x", [b"x" * 1001], "application/json", method=method).status, 413)


class PathAndMethodTests(BodyLimitTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.limits(MAX_FORM_BODY_BYTES=10, MAX_REQUEST_BODY_BYTES=10)

    def test_only_paths_under_api_slash_are_limited(self) -> None:
        for path in ("/api", "/apix/foo", "/apix", "/", "/api2/x", "/static/api/x", "/API/x"):
            with self.subTest(path=path):
                result = stub(path, [b"x" * 100], "application/json", declared="100")
                self.assertEqual(result.status, 200)
                self.assertEqual(result.bytes_read, 100)  # el cuerpo se leyó entero, sin recorte

    def test_api_subpath_is_limited(self) -> None:
        self.assertEqual(stub("/api/x", [b"x" * 100], "application/json").status, 413)
        self.assertEqual(stub("/api/", [b"x" * 100], "application/json").status, 413)

    def test_methods_without_body_semantics_are_untouched(self) -> None:
        for method in ("GET", "HEAD", "DELETE", "OPTIONS", "TRACE"):
            with self.subTest(method=method):
                result = stub("/api/x", [b"x" * 100], "application/json", method=method, declared="100")
                self.assertEqual(result.status, 200)
                self.assertEqual(result.bytes_read, 100)

    def test_non_http_scopes_pass_through(self) -> None:
        seen = []

        async def app(scope, receive, send):
            seen.append((scope["type"], receive))

        async def go() -> None:
            sentinel = object()
            await Middleware(app)({"type": "websocket", "method": "POST", "path": "/api/x"}, sentinel, None)
            await Middleware(app)({"type": "lifespan"}, sentinel, None)
            self.assertTrue(all(receive is sentinel for _, receive in seen))

        asyncio.run(go())
        self.assertEqual([kind for kind, _ in seen], ["websocket", "lifespan"])

    def test_non_api_post_on_the_real_app_is_not_limited(self) -> None:
        result = self.run_post("/", [b"x" * 100], "application/json", declared=100)
        self.assertNotEqual(result.status, 413)


class ContentLengthEdgeTests(BodyLimitTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.limits(MAX_REQUEST_BODY_BYTES=50, MAX_FORM_BODY_BYTES=50)

    def test_exactly_at_the_limit_is_accepted(self) -> None:
        result = stub("/api/x", [b"x" * 50], "application/json", declared="50")
        self.assertEqual(result.status, 200)
        self.assertEqual(result.bytes_read, 50)

    def test_limit_plus_one_is_rejected_before_reading(self) -> None:
        result = stub("/api/x", [b"x" * 51], "application/json", declared="51")
        self.assertEqual(result.status, 413)
        self.assertEqual(result.reads, 0)

    def test_streamed_body_at_limit_ok_and_one_over_rejected(self) -> None:
        self.assertEqual(stub("/api/x", [b"x" * 25, b"x" * 25], "application/json").status, 200)
        self.assertEqual(stub("/api/x", [b"x" * 25, b"x" * 26], "application/json").status, 413)

    def test_invalid_content_length_falls_back_to_streamed_counting(self) -> None:
        for declared in ("abc", "-5", "-999999999", "", "1e9", "12 34", "+60", "0x40", "１００"):
            with self.subTest(declared=declared):
                ok = stub("/api/x", [b"x" * 10], "application/json", declared=declared)
                self.assertEqual(ok.status, 200)
                big = stub("/api/x", [b"x" * 100], "application/json", declared=declared)
                self.assertEqual(big.status, 413)
                self.assertGreater(big.reads, 0)  # se contó en streaming, no por cabecera

    def test_lying_content_length_does_not_bypass_the_limit(self) -> None:
        result = stub("/api/x", [b"x" * 100], "application/json", declared="5")
        self.assertEqual(result.status, 413)

    def test_zero_length_and_empty_body(self) -> None:
        self.assertEqual(stub("/api/x", [], "application/json", declared="0").status, 200)


class MultiFileEndpointTests(BodyLimitTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.limits(MAX_REQUEST_BODY_BYTES=10_000, MAX_FORM_BODY_BYTES=1_000, MAX_MULTI_FILE_FORM_BODY_BYTES=5_000)

    def chunked(self, size: int) -> list[bytes]:
        """Multipart válido de `size` bytes en total, en bloques de 500."""
        body = multipart_body(max(size - len(multipart_body(0)), 0))
        return [body[i:i + 500] for i in range(0, len(body), 500)]

    def test_between_form_and_multi_limits_reaches_auth(self) -> None:
        for declared in (True, False):
            with self.subTest(declared=declared):
                size = 3_000
                result = self.run_post(
                    "/api/ai-governance/risks", self.chunked(size), MULTIPART,
                    declared=sum(map(len, self.chunked(size))) if declared else None,
                )
                self.assertEqual(result.status, 401)
                self.assertEqual(json.loads(result.body)["detail"], "Autenticación requerida.")

    def test_above_multi_limit_is_413(self) -> None:
        for declared in (True, False):
            with self.subTest(declared=declared):
                size = 5_500
                result = self.run_post(
                    "/api/ai-governance/risks", self.chunked(size), MULTIPART,
                    declared=sum(map(len, self.chunked(size))) if declared else None,
                )
                self.assertEqual(result.status, 413)
                self.assertIn("tamaño máximo", json.loads(result.body)["detail"])

    def test_same_size_on_a_single_file_endpoint_is_413(self) -> None:
        result = self.run_post("/api/audits/a1/documents", self.chunked(3_000), MULTIPART)
        self.assertEqual(result.status, 413)

    def test_multi_path_with_non_form_type_uses_general_limit(self) -> None:
        self.assertEqual(stub("/api/ai-governance/risks", [b"x" * 6_000], "application/json").status, 200)

    def test_multi_path_is_exact_match(self) -> None:
        self.assertEqual(stub("/api/ai-governance/risks/", [b"x" * 3_000], MULTIPART).status, 413)
        self.assertEqual(stub("/api/ai-governance/risks", [b"x" * 3_000], MULTIPART).status, 200)


class ResponseShapeTests(BodyLimitTestCase):
    def assert_json_close(self, result: Result, status: int) -> dict:
        self.assertEqual(result.status, status)
        self.assertEqual(result.headers[b"content-type"], b"application/json")
        self.assertEqual(result.headers[b"connection"], b"close")
        body = json.loads(result.body)
        self.assertEqual(list(body), ["detail"])
        self.assertEqual(int(result.headers[b"content-length"]), len(result.body))
        return body

    def test_413_from_header_and_from_stream(self) -> None:
        self.limits(MAX_REQUEST_BODY_BYTES=10)
        by_header = stub("/api/x", [b"x"], "application/json", declared="99")
        by_stream = stub("/api/x", [b"x" * 99], "application/json")
        for result in (by_header, by_stream):
            self.assertIn("10 bytes", self.assert_json_close(result, 413)["detail"])

    def test_408_response_shape(self) -> None:
        self.limits(REQUEST_BODY_TIMEOUT_SECONDS=0.1)
        result = self.run_post("/api/audits/a1/documents", streaming_chunks(0), MULTIPART, never_end=True)
        self.assertIn("0.1 segundos", self.assert_json_close(result, 408)["detail"])

    def test_503_initializing_still_answers_for_small_bodies(self) -> None:
        api_main.authentication_initialized.clear()
        api_main.database_initialized.clear()
        self.addCleanup(api_main.authentication_initialized.set)
        self.addCleanup(api_main.database_initialized.set)
        result = self.run_post("/api/audits/a1/documents", [b"x" * 10], MULTIPART, declared=10)
        self.assertEqual(result.status, 503)
        self.assertIn("autenticación", json.loads(result.body)["detail"])
        api_main.authentication_initialized.set()
        result = self.run_post("/api/audits/a1/documents", [b"x" * 10], MULTIPART, declared=10)
        self.assertEqual(result.status, 503)
        self.assertIn("datos iniciales", json.loads(result.body)["detail"])

    def test_oversized_body_is_413_even_while_initializing(self) -> None:
        self.limits(MAX_FORM_BODY_BYTES=10)
        api_main.authentication_initialized.clear()
        self.addCleanup(api_main.authentication_initialized.set)
        result = self.run_post("/api/audits/a1/documents", [b"x" * 100], MULTIPART, declared=100)
        self.assertEqual(result.status, 413)


class ReportStreamedOverflowTests(BodyLimitTestCase):
    def setUp(self) -> None:
        super().setUp()
        from test_request_body_limits import ReportUploadTests
        self._inner = ReportUploadTests("post_report")
        self._inner.setUp()
        self.addCleanup(self._inner.doCleanups)

    def test_pdf_between_report_and_global_limit_gets_the_endpoint_message(self) -> None:
        # MAX_REPORT_BYTES=100, MAX_REQUEST_BODY_BYTES=1000, form limit 50: un PDF no es formulario.
        for size in (101, 500, 1000):
            for declared in (True, False):
                with self.subTest(size=size, declared=declared):
                    result = self._inner.post_report(size, declared=declared)
                    self.assertEqual(result.status, 413)
                    self.assertIn("El reporte supera el tamaño máximo", json.loads(result.body)["detail"])

    def test_pdf_above_global_limit_gets_the_generic_message(self) -> None:
        result = self._inner.post_report(1001, declared=True)
        self.assertEqual(result.status, 413)
        self.assertIn("El cuerpo de la petición", json.loads(result.body)["detail"])

    def test_streamed_pdf_is_stopped_by_the_endpoint_before_the_global_limit(self) -> None:
        # Sin Content-Length el endpoint corta en MAX_REPORT_BYTES, antes de llegar al tope global.
        result = self._inner.post_report(5000, declared=False)
        self.assertEqual(result.status, 413)
        self.assertIn("El reporte supera el tamaño máximo", json.loads(result.body)["detail"])


class DeadlineAfterBodyTests(BodyLimitTestCase):
    def test_body_completing_just_in_time_then_no_deadline_on_later_receives(self) -> None:
        self.limits(REQUEST_BODY_TIMEOUT_SECONDS=0.2)
        outcome: list[str] = []

        async def app(scope, receive, send):
            while (await receive()).get("more_body"):
                pass
            await anyio.sleep(0.4)  # más que el plazo
            outcome.append((await receive())["type"])
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        queue = [
            {"type": "http.request", "body": b"a", "more_body": True},
            {"type": "http.request", "body": b"b", "more_body": False},
        ]
        statuses: list[int] = []

        async def receive() -> dict:
            if queue:
                return queue.pop(0)
            await anyio.sleep(0.5)  # la desconexión llega tarde, pasado el plazo
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            if message["type"] == "http.response.start":
                statuses.append(message["status"])

        scope = {"type": "http", "method": "POST", "path": "/api/x", "headers": []}
        asyncio.run(Middleware(app)(scope, receive, send))
        self.assertEqual(statuses, [200])
        self.assertEqual(outcome, ["http.disconnect"])

    def test_deadline_is_total_not_per_chunk(self) -> None:
        self.limits(REQUEST_BODY_TIMEOUT_SECONDS=0.3)
        chunks = streaming_chunks(20, 1)  # cada bloque llega antes del plazo, pero la suma lo supera
        result = asyncio.run(self._slow(chunks))
        self.assertEqual(result.status, 408)

    async def _slow(self, chunks: list[bytes]) -> Result:
        from test_request_body_limits import asgi_post
        return await asgi_post("/api/audits/a1/documents", chunks, MULTIPART, delay=0.05)


class ConfigClampingTests(unittest.TestCase):
    """Recarga la configuración en un subproceso para no contaminar el módulo compartido."""

    def run_main(self, env: dict[str, str], snippet: str) -> tuple[dict, str]:
        clean = {k: v for k, v in os.environ.items() if not k.startswith(
            ("MAX_REQUEST", "MAX_FORM", "MAX_MULTI", "MAX_REPORT", "REQUEST_BODY", "REPORT_UPLOAD"))}
        clean.update(env)
        code = (
            "import json, logging, io, sys\n"
            "buf = io.StringIO(); logging.basicConfig(stream=buf, level=logging.WARNING)\n"
            "from api import main as m\n"
            f"{snippet}\n"
            "print(json.dumps(out)); sys.stderr.write(buf.getvalue())\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code], cwd=ROOT, env=clean, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1]), proc.stderr

    FIELDS = (
        "out = {k: getattr(m, k) for k in ('MAX_REPORT_BYTES','MAX_REQUEST_BODY_BYTES','MAX_FORM_BODY_BYTES',"
        "'MAX_MULTI_FILE_FORM_BODY_BYTES','REQUEST_BODY_TIMEOUT_SECONDS','REPORT_UPLOAD_TIMEOUT_SECONDS')}"
    )

    def test_request_limit_below_report_limit_clamps_up_and_warns(self) -> None:
        values, log = self.run_main({"MAX_REPORT_BYTES": "5000000", "MAX_REQUEST_BODY_BYTES": "1000"}, self.FIELDS)
        self.assertEqual(values["MAX_REQUEST_BODY_BYTES"], 5_000_000)
        self.assertLessEqual(values["MAX_FORM_BODY_BYTES"], 5_000_000)
        self.assertLessEqual(values["MAX_MULTI_FILE_FORM_BODY_BYTES"], 5_000_000)
        self.assertIn("MAX_REQUEST_BODY_BYTES", log)
        self.assertIn("1000", log)

    def test_timeout_below_report_timeout_clamps_up_and_warns(self) -> None:
        values, log = self.run_main(
            {"REPORT_UPLOAD_TIMEOUT_SECONDS": "200", "REQUEST_BODY_TIMEOUT_SECONDS": "10"}, self.FIELDS,
        )
        self.assertEqual(values["REQUEST_BODY_TIMEOUT_SECONDS"], 230)
        self.assertIn("REQUEST_BODY_TIMEOUT_SECONDS", log)

    def test_timeout_equal_to_report_timeout_also_clamps(self) -> None:
        values, _ = self.run_main(
            {"REPORT_UPLOAD_TIMEOUT_SECONDS": "100", "REQUEST_BODY_TIMEOUT_SECONDS": "100"}, self.FIELDS,
        )
        self.assertEqual(values["REQUEST_BODY_TIMEOUT_SECONDS"], 130)

    def test_sane_values_are_kept_without_warnings(self) -> None:
        env = {"MAX_REPORT_BYTES": "1000000", "MAX_REQUEST_BODY_BYTES": "9000000",
               "REPORT_UPLOAD_TIMEOUT_SECONDS": "60", "REQUEST_BODY_TIMEOUT_SECONDS": "300"}
        values, log = self.run_main(env, self.FIELDS)
        self.assertEqual(values["MAX_REQUEST_BODY_BYTES"], 9_000_000)
        self.assertEqual(values["REQUEST_BODY_TIMEOUT_SECONDS"], 300)
        self.assertNotIn("MAX_REQUEST_BODY_BYTES (", log)
        self.assertNotIn("REQUEST_BODY_TIMEOUT_SECONDS (", log)

    def test_invalid_values_fall_back_to_defaults(self) -> None:
        env = {"MAX_REQUEST_BODY_BYTES": "abc", "REQUEST_BODY_TIMEOUT_SECONDS": "-3", "MAX_FORM_BODY_BYTES": "0"}
        values, _ = self.run_main(env, self.FIELDS)
        self.assertEqual(values["MAX_REQUEST_BODY_BYTES"], 60 * 1024 * 1024)
        self.assertEqual(values["REQUEST_BODY_TIMEOUT_SECONDS"], 150)
        self.assertEqual(values["MAX_FORM_BODY_BYTES"], 12 * 1024 * 1024)

    def test_ceilings_are_enforced(self) -> None:
        env = {"MAX_REQUEST_BODY_BYTES": str(10 * 1024 ** 3), "REQUEST_BODY_TIMEOUT_SECONDS": "999999"}
        values, _ = self.run_main(env, self.FIELDS)
        self.assertEqual(values["MAX_REQUEST_BODY_BYTES"], 1024 ** 3)
        self.assertEqual(values["REQUEST_BODY_TIMEOUT_SECONDS"], 3600)

    def test_form_limit_never_exceeds_global_and_multi_never_below_form(self) -> None:
        env = {"MAX_REPORT_BYTES": "1000", "MAX_REQUEST_BODY_BYTES": "2000", "MAX_FORM_BODY_BYTES": "999999"}
        values, _ = self.run_main(env, self.FIELDS)
        self.assertEqual(values["MAX_FORM_BODY_BYTES"], 2000)
        self.assertEqual(values["MAX_MULTI_FILE_FORM_BODY_BYTES"], 2000)


if __name__ == "__main__":
    unittest.main()
