import asyncio
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from starlette.requests import Request

from api import access_policy as policy, database, main as api_main


def user(role: str, permissions: list[str] | None = None) -> dict:
    return {
        "username": "u",
        "role": role,
        "permissions": permissions if permissions is not None else policy.PERMISSIONS_BY_ROLE[role],
    }


def report_row(report_type: str, file_name: str = "r.pdf") -> dict:
    return {
        "id": "rep-1",
        "seq": 7,
        "file_name": file_name,
        "name": "Reporte",
        "report_type": report_type,
        "period": "2026",
        "username": "otro",
        "role": policy.SUPERVISOR,
        "size_bytes": 3,
        "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }


def fake_connection(conn: MagicMock):
    @contextmanager
    def _connection():
        yield conn

    return _connection


def make_request(body: bytes, content_type: str = "application/pdf", declared: int | None = None) -> Request:
    headers = [(b"content-type", content_type.encode())]
    headers.append((b"content-length", str(len(body) if declared is None else declared).encode()))
    chunks = [body[i:i + 4] for i in range(0, len(body), 4)] or [b""]
    messages = [{"type": "http.request", "body": c, "more_body": i < len(chunks) - 1} for i, c in enumerate(chunks)]

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    return Request({"type": "http", "method": "POST", "path": "/api/generated-reports", "headers": headers}, receive)


class ReportAccessPolicyTests(unittest.TestCase):
    def test_role_sees_only_its_report_types(self) -> None:
        for role in policy.ROLES:
            self.assertEqual(
                set(policy.accessible_report_types(user(role))),
                set(policy.REPORT_TYPES_BY_ROLE[role]),
                role,
            )

    def test_manager_cannot_access_audit_or_compliance_reports(self) -> None:
        manager = user(policy.GERENTE)
        self.assertFalse(policy.can_access_report_type(manager, "Reporte de Auditoría"))
        self.assertFalse(policy.can_access_report_type(manager, "Reporte de Cumplimiento"))
        self.assertTrue(policy.can_access_report_type(manager, "Dashboard Ejecutivo"))

    def test_missing_module_permission_hides_the_report_type(self) -> None:
        limited = user(policy.SUPERVISOR, ["reportes", "dashboard", "supervision"])
        self.assertFalse(policy.can_access_report_type(limited, "Reporte de Auditoría"))
        self.assertTrue(policy.can_access_report_type(limited, "Dashboard Ejecutivo"))

    def test_without_reportes_permission_nothing_is_accessible(self) -> None:
        self.assertEqual(policy.accessible_report_types(user(policy.SUPERVISOR, ["dashboard", "supervision"])), [])

    def test_unknown_legacy_types_only_for_supervision(self) -> None:
        self.assertTrue(policy.can_access_report_type(user(policy.SUPERVISOR), "Reporte histórico"))
        for role in (policy.GERENTE, policy.ANALISTA, policy.INGENIERO):
            self.assertFalse(policy.can_access_report_type(user(role), "Reporte histórico"), role)


class GeneratedReportEndpointTests(unittest.TestCase):
    def test_listing_filters_by_the_types_the_user_may_access(self) -> None:
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = []
        with patch.object(database, "connection", fake_connection(conn)):
            api_main.get_generated_reports(user(policy.GERENTE))

        sql, params = conn.execute.call_args.args
        self.assertIn("report_type = ANY(%s)", sql)
        allowed, include_unknown, _known = params
        self.assertEqual(set(allowed), {"Dashboard Ejecutivo", "Reporte de Trazabilidad"})
        self.assertFalse(include_unknown)

    def test_supervisor_listing_includes_legacy_types(self) -> None:
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = []
        with patch.object(database, "connection", fake_connection(conn)):
            api_main.get_generated_reports(user(policy.SUPERVISOR))
        self.assertTrue(conn.execute.call_args.args[1][1])

    def test_download_of_a_forbidden_report_type_is_a_404(self) -> None:
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = report_row("Reporte de Auditoría")
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "r.pdf").write_bytes(b"pdf")
            with (
                patch.object(database, "connection", fake_connection(conn)),
                patch.object(database, "REPORTS_PATH", Path(folder)),
            ):
                with self.assertRaises(HTTPException) as error:
                    api_main.download_generated_report("rep-1", user=user(policy.GERENTE))
                self.assertEqual(error.exception.status_code, 404)

                allowed = api_main.download_generated_report("rep-1", user=user(policy.SUPERVISOR))
                self.assertEqual(Path(allowed.path).name, "r.pdf")

    def test_oversized_report_is_rejected_while_streaming(self) -> None:
        body = b"x" * 40
        with patch.object(database, "connection") as connection:
            with self.assertRaises(HTTPException) as error:
                asyncio.run(api_main._read_limited_body(make_request(body, declared=0), 16))
        self.assertEqual(error.exception.status_code, 413)
        connection.assert_not_called()

    def test_declared_length_over_the_limit_is_rejected_before_reading(self) -> None:
        with self.assertRaises(HTTPException) as error:
            asyncio.run(api_main._read_limited_body(make_request(b"", declared=10_000), 16))
        self.assertEqual(error.exception.status_code, 413)

    def test_body_within_the_limit_is_returned_whole(self) -> None:
        body = b"0123456789abcdef"
        self.assertEqual(asyncio.run(api_main._read_limited_body(make_request(body), 16)), body)

    def test_saving_a_report_lets_postgres_assign_the_sequence(self) -> None:
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = report_row("Dashboard Ejecutivo")
        with tempfile.TemporaryDirectory() as folder:
            with (
                patch.object(database, "connection", fake_connection(conn)),
                patch.object(database, "REPORTS_PATH", Path(folder)),
            ):
                result = asyncio.run(api_main.save_generated_report(
                    make_request(b"%PDF-1.7"),
                    name="Reporte", report_type="Dashboard Ejecutivo", period="2026", sections="[]",
                    user=user(policy.GERENTE),
                ))
        insert_sql = conn.execute.call_args_list[0].args[0]
        self.assertNotIn("MAX(seq)", insert_sql)
        self.assertNotIn("seq", insert_sql.split("VALUES")[0])
        self.assertEqual(result["codigo"], "RPT-007")

    def test_sequence_resync_locks_the_table_before_reading_max(self) -> None:
        conn = MagicMock()
        with patch.object(database, "connection", fake_connection(conn)):
            database.resync_report_sequence()
        statements = [c.args[0] for c in conn.execute.call_args_list]
        self.assertEqual(len(statements), 2)
        self.assertIn("LOCK TABLE generated_reports IN SHARE ROW EXCLUSIVE MODE", statements[0])
        self.assertIn("pg_get_serial_sequence('generated_reports', 'seq')", statements[1])
        self.assertIn("MAX(seq)", statements[1])

    def test_sequence_resync_runs_after_the_legacy_migration(self) -> None:
        # migrate_legacy_reports consume un valor de la secuencia por cada fila omitida por
        # ON CONFLICT; resincronizar antes dejaría huecos en los códigos RPT-xxx a cada reinicio.
        order: list[str] = []
        with (
            patch.object(database, "wait_for_connection"),
            patch.object(database, "connection", fake_connection(MagicMock())),
            patch.object(database, "seed_initial_supervisor"),
            patch.object(database, "initialize_audit_workflow"),
            patch.object(database, "initialize_ai_governance_schema"),
            patch.object(database, "initialize_demand_model_schema"),
            patch.object(database, "clear_ai_governance_risk_history_once"),
            patch.object(database, "import_source_files", return_value=(set(), {})),
            patch.object(database, "import_source_datasets"),
            patch.object(database, "migrate_legacy_reports", side_effect=lambda: order.append("migrate")),
            patch.object(database, "resync_report_sequence", side_effect=lambda: order.append("resync")),
        ):
            database.initialize_database()
        self.assertEqual(order, ["migrate", "resync"])

    def test_schema_statements_no_longer_set_the_sequence(self) -> None:
        conn = MagicMock()
        with (
            patch.object(database, "wait_for_connection"),
            patch.object(database, "connection", fake_connection(conn)),
            patch.object(database, "seed_initial_supervisor"),
            patch.object(database, "initialize_audit_workflow"),
            patch.object(database, "initialize_ai_governance_schema"),
            patch.object(database, "initialize_demand_model_schema"),
            patch.object(database, "clear_ai_governance_risk_history_once"),
            patch.object(database, "import_source_files", return_value=(set(), {})),
            patch.object(database, "import_source_datasets"),
            patch.object(database, "migrate_legacy_reports"),
            patch.object(database, "resync_report_sequence"),
        ):
            database.initialize_database()
        self.assertFalse(any("setval" in str(c.args[0]) for c in conn.execute.call_args_list))


class ReportSizeLimitMessageTests(unittest.TestCase):
    def test_limits_are_never_shown_as_zero(self) -> None:
        self.assertEqual(api_main._format_size_limit(50 * 1024 * 1024), "50 MB")
        self.assertEqual(api_main._format_size_limit(1536 * 1024), "1.5 MB")
        self.assertEqual(api_main._format_size_limit(512 * 1024), "512 KB")
        self.assertEqual(api_main._format_size_limit(100), "1 KB")

    def test_413_detail_uses_the_readable_limit(self) -> None:
        with self.assertRaises(HTTPException) as error:
            asyncio.run(api_main._read_limited_body(make_request(b"x" * 20), 16))
        self.assertNotIn("0 MB", error.exception.detail)
        self.assertIn("1 KB", error.exception.detail)


if __name__ == "__main__":
    unittest.main()
