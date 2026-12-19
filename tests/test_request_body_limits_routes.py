"""Clasificación por ruta de los límites del cuerpo, `form_limits` y conservación de la conexión."""
import re
import typing
import unittest
from unittest.mock import patch

from fastapi import UploadFile
from fastapi.routing import APIRoute

from api import database, main as api_main
from test_request_body_limits import BOUNDARY, MULTIPART, BodyLimitTestCase, multipart_body

Middleware = api_main.RequestBodyLimitMiddleware
URLENCODED = "application/x-www-form-urlencoded"
BODY_METHODS = {"POST", "PUT", "PATCH"}


def _sample_path(route: APIRoute) -> str:
    return re.sub(r"\{[^}]+\}", "x", route.path)


def _takes_upload(route: APIRoute) -> bool:
    hints = typing.get_type_hints(route.endpoint)
    for hint in hints.values():
        if hint is UploadFile or UploadFile in typing.get_args(hint):
            return True
    return False


class RouteRegistrationTests(unittest.TestCase):
    """Si alguien añade un endpoint con archivos sin registrarlo, recibiría el tope JSON y fallaría."""

    def _api_body_routes(self) -> list[APIRoute]:
        return [
            route for route in api_main.app.routes
            if isinstance(route, APIRoute) and route.path.startswith("/api/") and route.methods & BODY_METHODS
        ]

    def test_there_are_upload_routes_to_check(self) -> None:
        uploads = [route.path for route in self._api_body_routes() if _takes_upload(route)]
        self.assertGreaterEqual(len(uploads), 5, uploads)

    def test_every_upload_route_gets_a_form_limit_for_multipart(self) -> None:
        for route in self._api_body_routes():
            if not _takes_upload(route):
                continue
            with self.subTest(route=route.path):
                limit, timeout = Middleware._limits_for(_sample_path(route), MULTIPART)
                self.assertGreater(limit, api_main.MAX_JSON_BODY_BYTES)
                self.assertGreaterEqual(limit, api_main.MAX_AI_EVIDENCE_BYTES)
                self.assertEqual(timeout, api_main.REQUEST_BODY_TIMEOUT_SECONDS)

    def test_every_other_body_route_gets_the_json_limit_whatever_the_content_type(self) -> None:
        for route in self._api_body_routes():
            if _takes_upload(route) or route.path in api_main.RAW_BODY_PATHS:
                continue
            for content_type in (MULTIPART, URLENCODED, "application/json", ""):
                with self.subTest(route=route.path, content_type=content_type):
                    self.assertEqual(
                        Middleware._limits_for(_sample_path(route), content_type),
                        (api_main.MAX_JSON_BODY_BYTES, api_main.JSON_BODY_TIMEOUT_SECONDS),
                    )

    def test_raw_body_paths_are_real_routes_without_uploads(self) -> None:
        routes = {route.path: route for route in self._api_body_routes()}
        for path in api_main.RAW_BODY_PATHS:
            with self.subTest(path=path):
                self.assertIn(path, routes)
                self.assertFalse(_takes_upload(routes[path]))


class FormContentTypeOnJsonRoutesTests(BodyLimitTestCase):
    """Declararse formulario no da a una ruta JSON el tope de formularios."""

    def setUp(self) -> None:
        super().setUp()
        self.limits(MAX_JSON_BODY_BYTES=1000, MAX_FORM_BODY_BYTES=100_000, MAX_MULTI_FILE_FORM_BODY_BYTES=200_000)

    def test_declared_form_body_to_login_is_rejected_before_the_app(self) -> None:
        for content_type in (URLENCODED, MULTIPART, "Multipart/Form-Data; boundary=x"):
            with self.subTest(content_type=content_type):
                result = self.run_post("/api/auth/login", [b"a" * 5000], content_type, declared=5000)
                self.assertEqual(result.status, 413)
                self.assertEqual(result.reads, 0)
                self.assertEqual(result.headers[b"connection"], b"close")

    def test_streamed_form_body_to_login_stops_near_the_json_limit(self) -> None:
        for content_type in (URLENCODED, MULTIPART):
            with self.subTest(content_type=content_type):
                result = self.run_post("/api/auth/login", [b"a" * 100] * 50, content_type)
                self.assertEqual(result.status, 413)
                self.assertLessEqual(result.bytes_read, 1100)
                self.db_mock.assert_not_called()

    def test_form_body_to_another_json_route_gets_the_json_limit(self) -> None:
        result = self.run_post("/api/access-events", [b"a" * 100] * 50, URLENCODED)
        self.assertEqual(result.status, 413)
        self.assertLessEqual(result.bytes_read, 1100)

    def test_urlencoded_to_form_routes_gets_the_json_limit(self) -> None:
        for path in ("/api/audits/a1/documents", "/api/ai-governance/risks"):
            with self.subTest(path=path):
                result = self.run_post(path, [b"a" * 5000], URLENCODED, declared=5000)
                self.assertEqual(result.status, 413)
                self.assertEqual(result.reads, 0)

    def test_multipart_under_the_form_limit_reaches_auth(self) -> None:
        body = multipart_body(5000)
        for path in ("/api/audits/a1/documents", "/api/ai-governance/risks"):
            with self.subTest(path=path):
                result = self.run_post(path, [body], MULTIPART, declared=len(body))
                self.assertEqual(result.status, 401)


def _part(name: str, value: bytes, filename: str | None = None) -> bytes:
    disposition = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename else "")
    content_type = "Content-Type: text/plain\r\n" if filename else ""
    return f"--{BOUNDARY}\r\nContent-Disposition: {disposition}\r\n{content_type}\r\n".encode() + value + b"\r\n"


def _multipart(*parts: bytes) -> bytes:
    return b"".join(parts) + f"--{BOUNDARY}--\r\n".encode()


class FormLimitsTests(BodyLimitTestCase):
    """`form_limits` (10 archivos, 10 campos, 256 KB por campo de texto) los aplica FastAPI/Starlette."""

    def setUp(self) -> None:
        super().setUp()
        account = {"username": "u", "role": "Supervisor de Cumplimiento", "permissions": ["auditoria"]}
        api_main.app.dependency_overrides[api_main.get_audit_manager] = lambda: account
        saver = patch.object(database, "save_audit_document", side_effect=AssertionError("no debe guardarse"))
        self.save = saver.start()
        self.addCleanup(saver.stop)

    def post(self, body: bytes):
        return self.run_post("/api/audits/a1/documents", [body], MULTIPART, declared=len(body))

    def assert_rejected_by_form_parser(self, body: bytes, message: str) -> None:
        # Se comprueba el mensaje del parser: un 422 por otro motivo (p. ej. validar `category`) no vale.
        result = self.post(body)
        self.assertEqual(result.status, 400, result.body)
        self.assertIn(message, result.body.decode())
        self.save.assert_not_called()

    def test_eleven_text_fields_are_rejected(self) -> None:
        fields = [_part(f"extra{i}", b"v") for i in range(10)]
        self.assert_rejected_by_form_parser(
            _multipart(_part("file", b"data", "a.txt"), _part("category", b"Otro documento relacionado"), *fields),
            "Maximum number of fields is 10",
        )

    def test_text_field_over_256_kb_is_rejected(self) -> None:
        self.assert_rejected_by_form_parser(
            _multipart(_part("file", b"data", "a.txt"), _part("category", b"x" * (256 * 1024 + 1))),
            "maximum size of 256KB",
        )

    def test_eleven_files_are_rejected(self) -> None:
        files = [_part("file", b"data", f"a{i}.txt") for i in range(11)]
        self.assert_rejected_by_form_parser(
            _multipart(*files, _part("category", b"Otro documento relacionado")), "Maximum number of files is 10",
        )

    def test_form_within_limits_reaches_the_endpoint(self) -> None:
        # Llega hasta guardar (el mock falla a propósito): prueba que los límites no rechazan un caso válido.
        body = _multipart(_part("file", b"data", "a.txt"), _part("category", b"Otro documento relacionado"))
        result = self.post(body)
        self.save.assert_called_once()
        self.assertNotIn(result.status, (400, 413))


class KeepAliveTests(BodyLimitTestCase):
    """Una petición cuyo cuerpo se lee completo no debe recibir `Connection: close`."""

    def test_fully_read_json_keeps_the_connection(self) -> None:
        for chunks in ([b"{}"], [b"{", b"}"], [b"no es json"]):
            with self.subTest(chunks=chunks):
                result = self.run_post("/api/auth/login", chunks, "application/json", declared=sum(map(len, chunks)))
                self.assertEqual(result.status, 422)
                self.assertNotIn(b"connection", result.headers)

    def test_fully_read_multipart_answered_401_keeps_the_connection(self) -> None:
        body = multipart_body(100)
        result = self.run_post("/api/audits/a1/documents", [body], MULTIPART, declared=len(body))
        self.assertEqual(result.status, 401)
        self.assertNotIn(b"connection", result.headers)

    def test_unread_body_answered_early_closes_the_connection(self) -> None:
        # Contraste: logout no lee el cuerpo, así que la respuesta debe cerrar la conexión.
        result = self.run_post("/api/auth/logout", [b"x" * 10], "application/json", declared=10)
        self.assertEqual(result.headers.get(b"connection"), b"close")


if __name__ == "__main__":
    unittest.main()
