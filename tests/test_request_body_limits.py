"""Límites globales del cuerpo de las peticiones /api/* (middleware ASGI `RequestBodyLimitMiddleware`)."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import anyio

from api import access_policy as policy, database, main as api_main

BOUNDARY = "xBOUNDARYx"
MULTIPART = f"multipart/form-data; boundary={BOUNDARY}"
REPORT_QUERY = "nombre=R&tipo=Dashboard%20Ejecutivo&periodo=2026"


def multipart_body(file_size: int) -> bytes:
    head = (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="a.pdf"\r\n'
        "Content-Type: application/pdf\r\n\r\n"
    ).encode()
    tail = f'\r\n--{BOUNDARY}\r\nContent-Disposition: form-data; name="category"\r\n\r\nOtro documento relacionado\r\n--{BOUNDARY}--\r\n'
    return head + b"x" * file_size + tail.encode()


def streaming_chunks(count: int, size: int = 1024) -> list[bytes]:
    """Multipart válido y sin terminar (cabecera de archivo + `count` bloques de datos)."""
    head = multipart_body(0).split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
    return [head] + [b"x" * size for _ in range(count)]


class Result:
    def __init__(self) -> None:
        self.status = 0
        self.headers: dict[bytes, bytes] = {}
        self.body = b""
        self.bytes_read = 0
        self.reads = 0


async def asgi_post(
    path: str,
    chunks: list[bytes],
    content_type: str,
    declared: int | None = None,
    delay: float = 0,
    query: str = "",
    authorization: bool = False,
    never_end: bool = False,
) -> Result:
    """Llama a la app ASGI completa; `receive` entrega `chunks` (con `delay` entre ellos)."""
    result = Result()
    pending = list(chunks)
    headers = [(b"content-type", content_type.encode()), (b"host", b"testserver")]
    if declared is not None:
        headers.append((b"content-length", str(declared).encode()))
    if authorization:
        headers.append((b"authorization", b"Bearer token"))

    async def receive() -> dict:
        result.reads += 1
        if not pending:
            await anyio.sleep(3600)  # el cliente no cierra: solo un plazo puede cortar la lectura
        if delay:
            await anyio.sleep(delay)
        chunk = pending.pop(0)
        result.bytes_read += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": never_end or bool(pending)}

    async def send(message: dict) -> None:
        if message["type"] == "http.response.start":
            result.status = message["status"]
            result.headers = dict(message["headers"])
        elif message["type"] == "http.response.body":
            result.body += message.get("body", b"")

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(),
        "query_string": query.encode(), "root_path": "", "headers": headers,
        "client": ("127.0.0.1", 1), "server": ("testserver", 80),
    }
    await api_main.app(scope, receive, send)
    return result


class BodyLimitTestCase(unittest.TestCase):
    def setUp(self) -> None:
        for event in (api_main.authentication_initialized, api_main.database_initialized):
            if not event.is_set():
                event.set()
                self.addCleanup(event.clear)
        # Cualquier acceso a la base de datos (p. ej. validar la sesión) sería un fallo del test.
        for name in ("lookup_session", "connection"):
            mock = patch.object(database, name, side_effect=AssertionError(f"database.{name} no debe llamarse"))
            self.db_mock = mock.start()
            self.addCleanup(mock.stop)
        self.addCleanup(api_main.app.dependency_overrides.clear)

    def limits(self, **values: float) -> None:
        for name, value in values.items():
            patcher = patch.object(api_main, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_post(self, *args, **kwargs) -> Result:
        return asyncio.run(asgi_post(*args, **kwargs))


class DeclaredLengthTests(BodyLimitTestCase):
    def test_oversized_content_length_is_rejected_without_calling_the_app(self) -> None:
        self.limits(MAX_FORM_BODY_BYTES=1000)
        result = self.run_post(
            "/api/audits/a1/documents", [b"x"], MULTIPART, declared=5000,
        )
        self.assertEqual(result.status, 413)
        self.assertEqual(result.reads, 0)
        self.assertIn("tamaño máximo", json.loads(result.body)["detail"])
        self.assertEqual(result.headers[b"connection"], b"close")

    def test_json_posts_use_the_global_limit(self) -> None:
        self.limits(MAX_FORM_BODY_BYTES=10, MAX_REQUEST_BODY_BYTES=1000, MAX_JSON_BODY_BYTES=1000)
        ok = self.run_post("/api/auth/login", [b"{}"], "application/json", declared=2)
        self.assertNotEqual(ok.status, 413)
        big = self.run_post("/api/auth/login", [b"x"], "application/json", declared=2000)
        self.assertEqual(big.status, 413)

    def test_multi_file_endpoint_keeps_room_for_five_ten_mb_files(self) -> None:
        self.assertGreater(
            api_main.MAX_MULTI_FILE_FORM_BODY_BYTES,
            api_main.MAX_AI_RISK_EVIDENCE_FILES * api_main.MAX_AI_EVIDENCE_BYTES,
        )
        self.assertLess(api_main.MAX_FORM_BODY_BYTES, api_main.MAX_MULTI_FILE_FORM_BODY_BYTES)
        limits_for = api_main.RequestBodyLimitMiddleware._limits_for
        self.assertEqual(limits_for("/api/ai-governance/risks", MULTIPART)[0], api_main.MAX_MULTI_FILE_FORM_BODY_BYTES)
        self.assertEqual(limits_for("/api/audits/a1/documents", MULTIPART)[0], api_main.MAX_FORM_BODY_BYTES)
        # Un cuerpo de 5 x 10 MB declarado en el endpoint multiarchivo no se corta en el middleware.
        declared = api_main.MAX_AI_RISK_EVIDENCE_FILES * api_main.MAX_AI_EVIDENCE_BYTES
        result = self.run_post("/api/ai-governance/risks", [b"x"], MULTIPART, declared=declared)
        self.assertNotEqual(result.status, 413)

    def test_defaults_keep_the_ordering_the_report_endpoint_relies_on(self) -> None:
        self.assertGreater(api_main.MAX_REQUEST_BODY_BYTES, api_main.MAX_REPORT_BYTES)
        self.assertGreaterEqual(
            api_main.MAX_REQUEST_BODY_BYTES, api_main.MAX_REPORT_BYTES + api_main.MULTIPART_OVERHEAD_BYTES,
        )
        self.assertEqual(api_main.MAX_JSON_BODY_BYTES, 1024 * 1024)
        self.assertEqual(api_main.JSON_BODY_TIMEOUT_SECONDS, 30)
        self.assertGreater(api_main.REQUEST_BODY_TIMEOUT_SECONDS, api_main.REPORT_UPLOAD_TIMEOUT_SECONDS)


class StreamedBodyTests(BodyLimitTestCase):
    def test_chunked_unauthenticated_multipart_stops_at_the_limit(self) -> None:
        self.limits(MAX_FORM_BODY_BYTES=10_000)
        chunks = streaming_chunks(10_000)  # ~10 MB sin Content-Length
        with patch.object(tempfile, "SpooledTemporaryFile", wraps=tempfile.SpooledTemporaryFile) as spooled:
            result = self.run_post("/api/audits/a1/documents", chunks, MULTIPART)
        self.assertEqual(result.status, 413)
        self.assertLessEqual(result.bytes_read, 10_000 + 1024)
        self.assertLess(result.bytes_read, 20 * 1024)
        self.assertGreater(len(chunks), 9_000)  # el resto de bloques no se consumió
        spooled.assert_not_called()  # ningún archivo temporal para el cuerpo rechazado

    def test_real_multipart_over_limit_never_reaches_the_endpoint_or_the_database(self) -> None:
        self.limits(MAX_FORM_BODY_BYTES=5_000)
        body = multipart_body(50_000)
        chunks = [body[i:i + 1024] for i in range(0, len(body), 1024)]
        result = self.run_post("/api/audits/a1/documents", chunks, MULTIPART)
        self.assertEqual(result.status, 413)
        self.assertLessEqual(result.bytes_read, 5_000 + 1024)
        self.db_mock.assert_not_called()

    def test_endpoint_that_swallows_the_error_still_yields_413(self) -> None:
        self.limits(MAX_REQUEST_BODY_BYTES=100, MAX_JSON_BODY_BYTES=100, MAX_FORM_BODY_BYTES=100)

        async def swallowing_endpoint(scope, receive, send):
            try:
                while (await receive()).get("more_body"):
                    pass
            except Exception:
                pass
            await send({"type": "http.response.start", "status": 503, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})

        statuses: list[int] = []

        async def send(message: dict) -> None:
            if message["type"] == "http.response.start":
                statuses.append(message["status"])

        chunks = [b"x" * 60, b"x" * 60, b"x" * 60]

        async def receive() -> dict:
            return {"type": "http.request", "body": chunks.pop(0), "more_body": bool(chunks)}

        scope = {"type": "http", "method": "POST", "path": "/api/x", "headers": [(b"content-type", b"application/json")]}
        asyncio.run(api_main.RequestBodyLimitMiddleware(swallowing_endpoint)(scope, receive, send))
        self.assertEqual(statuses, [413])


class SlowBodyTests(BodyLimitTestCase):
    def test_slow_body_gets_408(self) -> None:
        self.limits(REQUEST_BODY_TIMEOUT_SECONDS=0.3)
        chunks = streaming_chunks(100, 10)
        result = self.run_post("/api/audits/a1/documents", chunks, MULTIPART, delay=0.1)
        self.assertEqual(result.status, 408)
        self.assertIn("tiempo máximo", json.loads(result.body)["detail"])
        self.assertLess(result.reads, 10)
        self.db_mock.assert_not_called()

    def test_client_that_stalls_gets_408(self) -> None:
        self.limits(REQUEST_BODY_TIMEOUT_SECONDS=0.2)
        # El cliente envía la cabecera y se queda callado sin cerrar el cuerpo.
        result = self.run_post("/api/audits/a1/documents", streaming_chunks(0), MULTIPART, never_end=True)
        self.assertEqual(result.status, 408)

    def test_deadline_does_not_apply_after_the_body_is_complete(self) -> None:
        self.limits(REQUEST_BODY_TIMEOUT_SECONDS=0.1)
        outcome: dict = {}

        async def app(scope, receive, send):
            await receive()  # cuerpo completo
            await anyio.sleep(0.3)  # p. ej. una descarga larga escuchando la desconexión
            outcome["message"] = (await receive())["type"]
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        calls = [{"type": "http.request", "body": b"{}", "more_body": False}, {"type": "http.disconnect"}]
        statuses: list[int] = []

        async def receive() -> dict:
            return calls.pop(0)

        async def send(message: dict) -> None:
            if message["type"] == "http.response.start":
                statuses.append(message["status"])

        scope = {"type": "http", "method": "POST", "path": "/api/x", "headers": []}
        asyncio.run(api_main.RequestBodyLimitMiddleware(app)(scope, receive, send))
        self.assertEqual(statuses, [204])
        self.assertEqual(outcome["message"], "http.disconnect")


class PassThroughTests(BodyLimitTestCase):
    def test_multipart_under_the_limit_reaches_the_endpoint(self) -> None:
        body = multipart_body(500)
        result = self.run_post("/api/audits/a1/documents", [body], MULTIPART, declared=len(body))
        self.assertEqual(result.status, 401)  # lo responde la dependencia de autenticación, no el middleware
        self.assertEqual(json.loads(result.body)["detail"], "Autenticación requerida.")

    def test_get_and_non_api_paths_are_untouched(self) -> None:
        self.limits(MAX_REQUEST_BODY_BYTES=10, MAX_JSON_BODY_BYTES=10, MAX_FORM_BODY_BYTES=10)
        from fastapi.testclient import TestClient
        client = TestClient(api_main.app)
        self.assertEqual(client.get("/api/generated-reports", headers={"content-length": "999999"}).status_code, 401)
        result = self.run_post("/otra/ruta", [b"x" * 100], "application/json", declared=100)
        self.assertNotEqual(result.status, 413)

    def test_form_limits_are_configured(self) -> None:
        self.assertEqual(
            api_main.app.router.form_limits, {"max_files": 10, "max_fields": 10, "max_part_size": 256 * 1024},
        )


class ReportUploadTests(BodyLimitTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.limits(MAX_REPORT_BYTES=100, MAX_REQUEST_BODY_BYTES=1000, MAX_JSON_BODY_BYTES=50, MAX_FORM_BODY_BYTES=50)
        # JSON (50) < MAX_REPORT_BYTES (100) < tope crudo (1000): si RAW_BODY_PATHS dejara de incluir la ruta
        # de reportes, los tests de esta clase fallarían (cortaría el middleware a 50 en vez del endpoint).
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = patch.object(database, "REPORTS_PATH", Path(tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        account = {
            "username": "u", "role": policy.SUPERVISOR,
            "permissions": policy.PERMISSIONS_BY_ROLE[policy.SUPERVISOR],
        }
        api_main.app.dependency_overrides[api_main.get_current_user] = lambda: account

    def post_report(self, size: int, declared: bool = True) -> Result:
        body = b"x" * size
        return self.run_post(
            "/api/generated-reports", [body[i:i + 64] for i in range(0, size, 64)], "application/pdf",
            declared=size if declared else None, query=REPORT_QUERY,
        )

    def test_report_above_its_own_limit_gets_the_endpoint_message(self) -> None:
        for declared in (True, False):
            result = self.post_report(400, declared=declared)
            self.assertEqual(result.status, 413)
            self.assertIn("El reporte supera el tamaño máximo", json.loads(result.body)["detail"])

    def test_report_above_the_global_limit_is_cut_by_the_middleware(self) -> None:
        result = self.post_report(5000)
        self.assertEqual(result.status, 413)
        self.assertIn("El cuerpo de la petición", json.loads(result.body)["detail"])

    def test_report_timeout_message_wins_over_the_global_one(self) -> None:
        self.limits(REPORT_UPLOAD_TIMEOUT_SECONDS=0.2, REQUEST_BODY_TIMEOUT_SECONDS=5)
        chunks = [b"x" * 10 for _ in range(50)]
        result = self.run_post(
            "/api/generated-reports", chunks, "application/pdf", query=REPORT_QUERY, delay=0.1,
        )
        self.assertEqual(result.status, 408)
        self.assertIn("La subida del reporte", json.loads(result.body)["detail"])

    def test_report_within_limits_is_stored_path_reaches_database(self) -> None:
        # Con la BD simulada para fallar, un reporte válido llega a la persistencia (503), no al 413/408.
        result = self.post_report(50)
        self.assertEqual(result.status, 503)
        self.assertEqual(json.loads(result.body)["detail"], "No se pudo guardar el reporte.")


if __name__ == "__main__":
    unittest.main()
