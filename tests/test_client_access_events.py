import re
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from api import main as api_main

AUTH_CONTEXT = Path(__file__).resolve().parents[1] / "src" / "app" / "AuthContext.tsx"
SRC = Path(__file__).resolve().parents[1] / "src"


class ClientAccessEventTests(unittest.TestCase):
    def test_server_only_actions_cannot_be_posted_by_the_client(self) -> None:
        for action in ("Inicio de sesión", "Cierre de sesión", "Generación de reporte", "Cambio de contraseña"):
            with self.assertRaises(ValidationError, msg=action):
                api_main.AccessEventRequest(action=action, resource="Autenticación", result="Permitido")

    def test_whitelisted_action_is_recorded_under_the_session_user(self) -> None:
        request = api_main.AccessEventRequest(action="Acceso a módulo", resource="Reportes")
        session_user = {"username": "ana", "role": "Analista de Datos"}
        with patch.object(api_main, "_append_access_event") as append:
            api_main.create_access_event(request, user=session_user)
        append.assert_called_once_with(
            username="ana", role="Analista de Datos", action="Acceso a módulo", resource="Reportes", result="Permitido",
        )

    def test_resource_with_control_characters_is_rejected(self) -> None:
        for resource in ("a\nb", "a\tb", "a\x00b", "a\x7fb", "a\x85b", "a\rb"):
            with self.assertRaises(ValidationError, msg=repr(resource)):
                api_main.AccessEventRequest(action="Acceso a módulo", resource=resource)

    def test_resource_with_invisible_or_bidi_characters_is_rejected(self) -> None:
        for char in ("\u200b", "\u200d", "\u200e", "\u200f", "\u2028", "\u2029",
                     "\u202a", "\u202e", "\u2066", "\u2069", "\ufeff"):
            with self.assertRaises(ValidationError, msg=repr(char)):
                api_main.AccessEventRequest(action="Acceso a módulo", resource=f"Reportes{char}x")

    def test_resource_keeps_ordinary_accents_and_symbols(self) -> None:
        resource = "Gestión de Riesgos · Año 2026 – ñ ü €"
        self.assertEqual(api_main.AccessEventRequest(action="Acceso a módulo", resource=resource).resource, resource)

    def test_resource_is_stripped_and_keeps_the_dot_separator(self) -> None:
        request = api_main.AccessEventRequest(action="Vista previa web de reporte", resource="  Dashboard · 2026  ")
        self.assertEqual(request.resource, "Dashboard · 2026")
        with self.assertRaises(ValidationError):
            api_main.AccessEventRequest(action="Acceso a módulo", resource="   ")

    def test_report_view_and_download_are_server_only_actions(self) -> None:
        for action in ("Consulta de reporte", "Descarga de reporte"):
            with self.assertRaises(ValidationError, msg=action):
                api_main.AccessEventRequest(action=action, resource="Reporte")

    @unittest.skipUnless(AUTH_CONTEXT.is_file(), "AuthContext.tsx no está disponible.")
    def test_frontend_action_list_matches_the_backend(self) -> None:
        source = AUTH_CONTEXT.read_text(encoding="utf-8")
        block = source[source.index("CLIENT_ACCESS_ACTIONS = ["):source.index("] as const")]
        self.assertEqual(tuple(re.findall(r'"([^"]+)"', block)), api_main.CLIENT_ACCESS_ACTIONS)

    @unittest.skipUnless(SRC.is_dir(), "src no está disponible.")
    def test_every_frontend_record_access_call_uses_a_whitelisted_action(self) -> None:
        used = set()
        for path in SRC.rglob("*.ts*"):
            used.update(re.findall(r'recordAccess\(\s*"([^"]+)"', path.read_text(encoding="utf-8")))
        self.assertTrue(used)
        self.assertLessEqual(used, set(api_main.CLIENT_ACCESS_ACTIONS))


if __name__ == "__main__":
    unittest.main()
