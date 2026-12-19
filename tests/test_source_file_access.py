"""Acceso a /api/source-files (permiso Fuentes) y a los datos de hidrocarburos (permiso dashboard).

Los reportes del Dashboard Ejecutivo obtienen la sección Hidrocarburos de
/api/datasets/hydrocarbons, por lo que retirar el permiso Fuentes no debe romperla.
"""

import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from api import access_policy as policy, database, main as api_main

ROOT = Path(__file__).resolve().parents[1]
FRONTEND_HYDROCARBON_DATA = ROOT / "src" / "utils" / "hydrocarbonData.ts"
FRONTEND_CONFIGURED_REPORT = ROOT / "src" / "utils" / "reportGenerators" / "configuredReport.ts"

SOURCE_FILE = "Determinación+2026.xlsx"
SOURCE_FILES_DENIED = "No tienes permiso para consultar las fuentes de datos."
DASHBOARD_DENIED = "No tienes permiso para consultar el dashboard."

HYDROCARBON_ROWS = {
    "determinations": [
        {"year": 2025, "month": 12, "label": "Dic", "productionValueUsd": 410_000_000.0, "canonAndParticipationUsd": 120_000_000.0},
        {"year": 2026, "month": 1, "label": "Ene", "productionValueUsd": 425_000_000.0, "canonAndParticipationUsd": 125_500_000.0},
    ],
    "supervision": [
        {"year": 2026, "month": 1, "label": "Ene", "supervisions": 38, "pas": 4},
    ],
}


def user(role: str, permissions: list[str] | None = None) -> dict:
    return {
        "username": "usuario",
        "role": role,
        "permissions": list(policy.PERMISSIONS_BY_ROLE[role]) if permissions is None else permissions,
    }


def without(role: str, permission: str) -> dict:
    return user(role, [item for item in policy.PERMISSIONS_BY_ROLE[role] if item != permission])


def ts_type_fields(source: str, type_name: str) -> set[str]:
    body = re.search(rf"export type {type_name} = \{{(.*?)\}};", source, re.S)
    assert body, type_name
    return set(re.findall(r"^\s*(\w+):", body.group(1), re.M))


class ApiTestCase(unittest.TestCase):
    """Cliente HTTP sin `lifespan` (no conecta a PostgreSQL) y con la sesión simulada."""

    def setUp(self) -> None:
        self.current_user: dict = user(policy.ANALISTA)
        api_main.app.dependency_overrides[api_main.get_current_user] = lambda: self.current_user
        self.addCleanup(api_main.app.dependency_overrides.clear)
        for event in (api_main.authentication_initialized, api_main.database_initialized):
            if not event.is_set():
                event.set()
                self.addCleanup(event.clear)
        self.client = TestClient(api_main.app)


class SourceFilePermissionTests(ApiTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.list_files = self._patch(database, "list_source_files", return_value=[{"fileName": SOURCE_FILE}])
        self.get_file = self._patch(database, "get_source_file", return_value={
            "fileName": SOURCE_FILE,
            "fileType": "xlsx",
            "mediaType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "sizeBytes": 4,
            "content": b"PK\x03\x04",
        })
        self.preview_file = self._patch(database, "preview_source_file", return_value={"fileName": SOURCE_FILE, "rows": []})
        self.access_events = self._patch(api_main, "_append_access_event")

    def _patch(self, target: object, name: str, **kwargs):
        patcher = patch.object(target, name, **kwargs)
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def _source_requests(self):
        quoted = SOURCE_FILE.replace("+", "%2B")
        return {
            "catálogo": lambda: self.client.get("/api/source-files"),
            "descarga": lambda: self.client.get(f"/api/source-files/{quoted}"),
            "vista previa": lambda: self.client.get(f"/api/source-files/{quoted}/preview"),
        }

    def test_every_role_without_fuentes_gets_403_on_all_source_endpoints(self) -> None:
        for role in policy.ROLES:
            self.current_user = without(role, "fuentes")
            for name, request in self._source_requests().items():
                with self.subTest(role=role, endpoint=name):
                    response = request()
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(response.json()["detail"], SOURCE_FILES_DENIED)
        # Rechazado antes de leer PostgreSQL o registrar una consulta de fuente.
        self.list_files.assert_not_called()
        self.get_file.assert_not_called()
        self.preview_file.assert_not_called()
        self.access_events.assert_not_called()

    def test_users_with_fuentes_can_list_download_and_preview(self) -> None:
        self.current_user = user(policy.GERENTE)
        responses = {name: request() for name, request in self._source_requests().items()}
        for name, response in responses.items():
            self.assertEqual(response.status_code, 200, name)
        self.assertEqual(responses["catálogo"].json(), [{"fileName": SOURCE_FILE}])
        self.assertEqual(responses["descarga"].content, b"PK\x03\x04")
        self.get_file.assert_called_once_with(SOURCE_FILE)
        actions = [call.kwargs["action"] for call in self.access_events.call_args_list]
        self.assertEqual(actions, ["Consulta de fuente", "Vista previa de fuente"])

    def test_source_dependency_denies_with_403(self) -> None:
        from fastapi import HTTPException

        with self.assertRaises(HTTPException) as error:
            api_main.get_source_reader(without(policy.SUPERVISOR, "fuentes"))
        self.assertEqual(error.exception.status_code, 403)
        self.assertEqual(api_main.get_source_reader(user(policy.SUPERVISOR))["role"], policy.SUPERVISOR)


class HydrocarbonDataEndpointTests(ApiTestCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = patch.object(database, "load_datasets", return_value={
            "hydrocarbonData": {"rows": HYDROCARBON_ROWS, "sourceFiles": [], "updatedAt": "2026-01-31T00:00:00"},
        })
        self.load_datasets = patcher.start()
        self.addCleanup(patcher.stop)

    def test_returns_the_parsed_hydrocarbon_data(self) -> None:
        response = self.client.get("/api/datasets/hydrocarbons")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), HYDROCARBON_ROWS)

    def test_requires_dashboard_permission(self) -> None:
        self.current_user = without(policy.ANALISTA, "dashboard")
        response = self.client.get("/api/datasets/hydrocarbons")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"], DASHBOARD_DENIED)
        self.load_datasets.assert_not_called()

    def test_returns_404_when_not_imported(self) -> None:
        self.load_datasets.return_value = {}
        self.assertEqual(self.client.get("/api/datasets/hydrocarbons").status_code, 404)

    def test_every_role_allowed_to_generate_the_dashboard_report_gets_data_without_fuentes(self) -> None:
        report_type = "Dashboard Ejecutivo"
        required = policy.REPORT_PERMISSION_BY_TYPE[report_type]
        self.assertEqual(required, "dashboard")
        roles = [role for role, types in policy.REPORT_TYPES_BY_ROLE.items() if report_type in types]
        self.assertEqual(set(roles), set(policy.ROLES))
        for role in roles:
            self.current_user = without(role, "fuentes")
            with self.subTest(role=role):
                self.assertIn(required, self.current_user["permissions"])
                response = self.client.get("/api/datasets/hydrocarbons")
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.json()["determinations"])
                self.assertTrue(response.json()["supervision"])


class DatasetsWhitelistTests(ApiTestCase):
    def test_only_whitelisted_datasets_are_returned(self) -> None:
        stored = {key: {"rows": [key], "sourceFiles": [], "updatedAt": "x"} for key in (
            "facilities", "complaints", "fuelDictionary", "cases", "resolutions",
            "hydrocarbonData", "operationalData", "registryData", "environmentalData", "priceObservations",
        )}
        with patch.object(database, "load_datasets", return_value=stored):
            response = self.client.get("/api/datasets")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.json()), set(api_main.PUBLIC_DATASET_KEYS))
        self.assertEqual(response.json()["cases"], ["cases"])

    def test_missing_keys_are_omitted(self) -> None:
        stored = {"cases": {"rows": [1]}, "hydrocarbonData": {"rows": {}}}
        with patch.object(database, "load_datasets", return_value=stored):
            self.assertEqual(self.client.get("/api/datasets").json(), {"cases": [1]})

    def test_whitelist_matches_the_importer_dataset_files(self) -> None:
        self.assertEqual(set(api_main.PUBLIC_DATASET_KEYS), set(database.DATASET_FILES))


class ImportedDatasetsAccessTests(ApiTestCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = patch.object(database, "load_imported_data", return_value={"registryData": {"a": 1}})
        self.load_imported = patcher.start()
        self.addCleanup(patcher.stop)

    def test_requires_fuentes_permission(self) -> None:
        self.current_user = without(policy.ANALISTA, "fuentes")
        response = self.client.get("/api/datasets/imported")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"], SOURCE_FILES_DENIED)
        self.load_imported.assert_not_called()

    def test_returns_data_with_fuentes_permission(self) -> None:
        response = self.client.get("/api/datasets/imported")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["registries"], {"a": 1})


class DatasetsWhitelistEdgeCaseTests(ApiTestCase):
    SENSITIVE = ("hydrocarbonData", "operationalData", "registryData", "environmentalData", "priceObservations")

    def test_sensitive_datasets_never_leak_even_when_stored(self) -> None:
        stored = {key: {"rows": [{"secret": key}]} for key in self.SENSITIVE}
        stored["cases"] = {"rows": [1]}
        with patch.object(database, "load_datasets", return_value=stored):
            response = self.client.get("/api/datasets")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"cases": [1]})
        for key in self.SENSITIVE:
            self.assertNotIn(key, response.json())
            self.assertNotIn(key, response.text)

    def test_only_sensitive_datasets_stored_returns_empty_object(self) -> None:
        stored = {key: {"rows": [1]} for key in self.SENSITIVE}
        with patch.object(database, "load_datasets", return_value=stored):
            self.assertEqual(self.client.get("/api/datasets").json(), {})

    def test_whitelist_never_includes_a_sensitive_key(self) -> None:
        self.assertFalse(set(self.SENSITIVE) & set(api_main.PUBLIC_DATASET_KEYS))

    def test_requires_authentication(self) -> None:
        api_main.app.dependency_overrides.clear()
        with patch.object(database, "load_datasets") as load:
            self.assertEqual(self.client.get("/api/datasets").status_code, 401)
        load.assert_not_called()

    def test_database_failure_returns_503(self) -> None:
        with patch.object(database, "load_datasets", side_effect=RuntimeError("db")):
            with self.assertLogs(api_main.logger, level="ERROR"):
                self.assertEqual(self.client.get("/api/datasets").status_code, 503)


class ImportedDatasetsAuthEdgeCaseTests(ApiTestCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = patch.object(database, "load_imported_data", return_value={"registryData": {"a": 1}})
        self.load_imported = patcher.start()
        self.addCleanup(patcher.stop)

    def test_unauthenticated_gets_401(self) -> None:
        api_main.app.dependency_overrides.clear()
        response = self.client.get("/api/datasets/imported")
        self.assertEqual(response.status_code, 401)
        self.load_imported.assert_not_called()

    def test_every_role_without_fuentes_is_denied_and_with_fuentes_allowed(self) -> None:
        for role in policy.ROLES:
            with self.subTest(role=role, fuentes=False):
                self.current_user = without(role, "fuentes")
                self.assertEqual(self.client.get("/api/datasets/imported").status_code, 403)
            if "fuentes" in policy.PERMISSIONS_BY_ROLE[role]:
                with self.subTest(role=role, fuentes=True):
                    self.current_user = user(role)
                    self.assertEqual(self.client.get("/api/datasets/imported").status_code, 200)
        self.load_imported.assert_called()

    def test_granted_fuentes_permission_overrides_role_default(self) -> None:
        self.current_user = user(policy.ANALISTA, ["fuentes"])
        self.assertEqual(self.client.get("/api/datasets/imported").status_code, 200)

    def test_hydrocarbons_still_requires_dashboard_not_fuentes(self) -> None:
        stored = {"hydrocarbonData": {"rows": HYDROCARBON_ROWS}}
        with patch.object(database, "load_datasets", return_value=stored):
            self.current_user = user(policy.ANALISTA, ["fuentes"])
            self.assertEqual(self.client.get("/api/datasets/hydrocarbons").status_code, 403)
            self.current_user = user(policy.ANALISTA, ["dashboard"])
            self.assertEqual(self.client.get("/api/datasets/hydrocarbons").status_code, 200)
            api_main.app.dependency_overrides.clear()
            self.assertEqual(self.client.get("/api/datasets/hydrocarbons").status_code, 401)


class HydrocarbonShapeTests(unittest.TestCase):
    """Lo que guarda la importación coincide con el tipo `HydrocarbonData` del frontend."""

    @classmethod
    def setUpClass(cls) -> None:
        from openpyxl import Workbook

        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)

        determination = Workbook()
        sheet = determination.active
        sheet.title = "Ene"
        sheet.append(["Determinación del valor de producción", None])
        sheet.append(["Correspondiente a Enero 2026"])
        sheet.append(["Total General", *([None] * 13), 425_000_000, 125_500_000])
        cls.determination_path = tmp / "Determinación+2026.xlsx"
        determination.save(cls.determination_path)

        supervision = Workbook()
        supervisions = supervision.active
        supervisions.title = "MNHL1_Supervisones"
        supervisions.append(["AÑO", "MES_NUMERO", "CANTIDAD"])
        supervisions.append([2026, 1, 30])
        supervisions.append([2026, 1, 8])
        pas = supervision.create_sheet("MNHL1_PAS")
        pas.append(["AÑO", "MES", "CANTIDAD_PAS"])
        pas.append([2026, "Ene", 4])
        cls.supervision_path = tmp / "MNHL1-PAS HL.xlsx"
        supervision.save(cls.supervision_path)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_parsers_produce_the_expected_rows(self) -> None:
        self.assertEqual(database._parse_determination_workbook(self.determination_path, 2026), [
            {"year": 2026, "month": 1, "label": "Ene", "productionValueUsd": 425_000_000.0, "canonAndParticipationUsd": 125_500_000.0},
        ])
        self.assertEqual(database._parse_supervision_workbook(self.supervision_path), [
            {"year": 2026, "month": 1, "label": "Ene", "supervisions": 38.0, "pas": 4.0},
        ])

    @unittest.skipUnless(FRONTEND_HYDROCARBON_DATA.is_file(), "hydrocarbonData.ts no está disponible.")
    def test_parsed_rows_match_the_frontend_type(self) -> None:
        source = FRONTEND_HYDROCARBON_DATA.read_text(encoding="utf-8")
        self.assertEqual(ts_type_fields(source, "HydrocarbonData"), {"determinations", "supervision"})
        determination = database._parse_determination_workbook(self.determination_path, 2026)[0]
        supervision = database._parse_supervision_workbook(self.supervision_path)[0]
        self.assertEqual(set(determination), ts_type_fields(source, "HydrocarbonMonth"))
        self.assertEqual(set(supervision), ts_type_fields(source, "HydrocarbonSupervisionMonth"))


class FrontendHydrocarbonSourceTests(unittest.TestCase):
    @unittest.skipUnless(FRONTEND_HYDROCARBON_DATA.is_file(), "hydrocarbonData.ts no está disponible.")
    def test_loader_uses_the_dashboard_endpoint_instead_of_raw_workbooks(self) -> None:
        source = FRONTEND_HYDROCARBON_DATA.read_text(encoding="utf-8")
        self.assertIn('"/api/datasets/hydrocarbons"', source)
        for forbidden in ("/api/source-files", "/imports/", 'from "xlsx"'):
            self.assertNotIn(forbidden, source)

    @unittest.skipUnless(FRONTEND_CONFIGURED_REPORT.is_file(), "configuredReport.ts no está disponible.")
    def test_configured_report_loads_hydrocarbons_through_the_loader(self) -> None:
        source = FRONTEND_CONFIGURED_REPORT.read_text(encoding="utf-8")
        self.assertIn('import { loadHydrocarbonData } from "../hydrocarbonData";', source)
        self.assertNotIn("/api/source-files", source)


if __name__ == "__main__":
    unittest.main()
