import asyncio
import logging
import os
import tempfile
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from starlette.requests import ClientDisconnect, Request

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
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "x.part"
            with patch.object(database, "connection") as connection:
                with self.assertRaises(HTTPException) as error:
                    asyncio.run(api_main._stream_body_to_file(make_request(b"x" * 40, declared=0), 16, target))
            self.assertEqual(error.exception.status_code, 413)
            connection.assert_not_called()

    def test_declared_length_over_the_limit_is_rejected_before_reading(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "x.part"
            with self.assertRaises(HTTPException) as error:
                asyncio.run(api_main._stream_body_to_file(make_request(b"", declared=10_000), 16, target))
            self.assertEqual(error.exception.status_code, 413)
            self.assertFalse(target.exists())

    def test_body_within_the_limit_is_streamed_to_the_file(self) -> None:
        body = b"0123456789abcdef"
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "x.part"
            written = asyncio.run(api_main._stream_body_to_file(make_request(body), 16, target))
            self.assertEqual(written, 16)
            self.assertEqual(target.read_bytes(), body)

    def _save(self, request: Request, folder: str, conn: MagicMock | None = None, report_type: str = "Dashboard Ejecutivo"):
        with (
            patch.object(database, "connection", fake_connection(conn or MagicMock())),
            patch.object(database, "REPORTS_PATH", Path(folder)),
        ):
            return asyncio.run(api_main.save_generated_report(
                request, name="Reporte", report_type=report_type, period="2026", sections="[]",
                user=user(policy.GERENTE),
            ))

    def test_413_leaves_no_files_behind(self) -> None:
        with tempfile.TemporaryDirectory() as folder, patch.object(api_main, "MAX_REPORT_BYTES", 16):
            with self.assertRaises(HTTPException) as error:
                self._save(make_request(b"x" * 40, declared=0), folder)
            self.assertEqual(error.exception.status_code, 413)
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_empty_body_is_422_and_leaves_no_files(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(HTTPException) as error:
                self._save(make_request(b""), folder)
            self.assertEqual(error.exception.status_code, 422)
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_client_disconnect_is_400_and_leaves_no_files(self) -> None:
        async def receive():
            return {"type": "http.disconnect"}

        request = Request({"type": "http", "method": "POST", "path": "/x", "headers": [(b"content-type", b"application/pdf")]}, receive)
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(HTTPException) as error:
                self._save(request, folder)
            self.assertEqual(error.exception.status_code, 400)
            self.assertEqual(list(Path(folder).iterdir()), [])
        self.assertTrue(issubclass(ClientDisconnect, Exception))

    def test_database_error_removes_the_stored_file(self) -> None:
        conn = MagicMock()
        conn.execute.side_effect = RuntimeError("db caída")
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(HTTPException) as error:
                self._save(make_request(b"%PDF-1.7"), folder, conn)
            self.assertEqual(error.exception.status_code, 503)
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_successful_save_stores_the_real_size_and_no_part_file(self) -> None:
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = report_row("Dashboard Ejecutivo")
        with tempfile.TemporaryDirectory() as folder:
            self._save(make_request(b"%PDF-1.7"), folder, conn)
            names = [p.name for p in Path(folder).iterdir()]
            self.assertEqual(len(names), 1)
            self.assertTrue(names[0].endswith(".pdf"))
        params = conn.execute.call_args_list[0].args[1]
        self.assertEqual(params[-1], 8)

    def test_upload_cap_returns_429_without_queueing_and_releases_slots(self) -> None:
        with tempfile.TemporaryDirectory() as folder, patch.object(api_main, "MAX_CONCURRENT_REPORT_UPLOADS", 1):
            with patch.object(api_main, "_active_report_uploads", 1):
                with self.assertRaises(HTTPException) as error:
                    self._save(make_request(b"%PDF-1.7"), folder)
                self.assertEqual(error.exception.status_code, 429)
                self.assertEqual(error.exception.headers["Retry-After"], "5")
            # Tras un fallo el contador vuelve a 0 y la siguiente subida entra.
            with self.assertRaises(HTTPException):
                self._save(make_request(b""), folder)
            self.assertEqual(api_main._active_report_uploads, 0)
            conn = MagicMock()
            conn.execute.return_value.fetchone.return_value = report_row("Dashboard Ejecutivo")
            self._save(make_request(b"%PDF-1.7"), folder, conn)
            self.assertEqual(api_main._active_report_uploads, 0)

    def _download(self, owner_role: str, report_type: str, *, download: bool = False, append: MagicMock | None = None):
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = report_row(report_type)
        append = append if append is not None else MagicMock()
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "r.pdf").write_bytes(b"pdf")
            with (
                patch.object(database, "connection", fake_connection(conn)),
                patch.object(database, "REPORTS_PATH", Path(folder)),
                patch.object(api_main, "_append_access_event", append),
            ):
                try:
                    return api_main.download_generated_report("rep-1", download=download, user=user(owner_role)), append
                except HTTPException as error:
                    return error, append

    def test_view_and_download_are_logged_by_the_server(self) -> None:
        for download, action in ((False, "Consulta de reporte"), (True, "Descarga de reporte")):
            _response, append = self._download(policy.SUPERVISOR, "Reporte de Auditoría", download=download)
            append.assert_called_once_with(
                username="u", role=policy.SUPERVISOR, action=action,
                resource="Reporte de Auditoría · RPT-007", result="Permitido",
            )

    def test_denied_access_is_logged_and_still_404(self) -> None:
        error, append = self._download(policy.GERENTE, "Reporte de Auditoría", download=True)
        self.assertIsInstance(error, HTTPException)
        self.assertEqual(error.status_code, 404)
        append.assert_called_once_with(
            username="u", role=policy.GERENTE, action="Descarga de reporte",
            resource="Reporte de Auditoría · RPT-007", result="Denegado",
        )

    def test_event_write_failure_does_not_break_the_download(self) -> None:
        response, append = self._download(
            policy.SUPERVISOR, "Reporte de Auditoría", append=MagicMock(side_effect=RuntimeError("log caído")),
        )
        self.assertEqual(Path(response.path).name, "r.pdf")
        append.assert_called_once()

    def test_denied_event_failure_keeps_the_404(self) -> None:
        error, _append = self._download(
            policy.GERENTE, "Reporte de Auditoría", append=MagicMock(side_effect=RuntimeError("log caído")),
        )
        self.assertEqual(error.status_code, 404)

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
        entries = []

        @contextmanager
        def counting_connection():
            entries.append(1)
            yield conn

        with patch.object(database, "connection", counting_connection):
            database.resync_report_sequence()
        self.assertEqual(len(entries), 1)
        statements = [c.args[0] for c in conn.execute.call_args_list]
        self.assertEqual(len(statements), 3)
        self.assertIn("SET LOCAL lock_timeout = '5s'", statements[0])
        self.assertIn("LOCK TABLE generated_reports IN SHARE ROW EXCLUSIVE MODE", statements[1])
        self.assertIn("pg_get_serial_sequence('generated_reports', 'seq')", statements[2])
        self.assertIn("MAX(seq)", statements[2])

    def test_sequence_resync_failure_is_logged_and_not_fatal(self) -> None:
        conn = MagicMock()
        conn.execute.side_effect = RuntimeError("lock timeout")
        with patch.object(database, "connection", fake_connection(conn)):
            with self.assertLogs(database.logger, level=logging.WARNING) as logs:
                database.resync_report_sequence()
        self.assertTrue(logs.records[0].exc_info)

    def test_sequence_resync_runs_after_the_legacy_migration(self) -> None:
        # migrate_legacy_reports consume un valor de la secuencia por cada fila omitida por
        # ON CONFLICT; resincronizar antes dejaría huecos en los códigos RPT-xxx a cada reinicio.
        order: list[str] = []
        reports_dir = tempfile.TemporaryDirectory()
        self.addCleanup(reports_dir.cleanup)
        with (
            patch.object(database, "REPORTS_PATH", Path(reports_dir.name) / "reportes_generados"),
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
        reports_dir = tempfile.TemporaryDirectory()
        self.addCleanup(reports_dir.cleanup)
        with (
            patch.object(database, "REPORTS_PATH", Path(reports_dir.name) / "reportes_generados"),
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


class ReportUploadRobustnessTests(unittest.TestCase):
    """Limpieza de archivos y contador de subidas simultáneas en todas las rutas de salida."""

    def setUp(self) -> None:
        patcher = patch.object(api_main, "_active_report_uploads", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def _save(self, request: Request, conn: MagicMock | None = None):
        with (
            patch.object(database, "connection", fake_connection(conn or MagicMock())),
            patch.object(database, "REPORTS_PATH", self.folder),
        ):
            return asyncio.run(api_main.save_generated_report(
                request, name="Reporte", report_type="Dashboard Ejecutivo", period="2026",
                sections="[]", user=user(policy.GERENTE),
            ))

    def _files(self) -> list[Path]:
        return list(self.folder.iterdir())

    def _ok_conn(self) -> MagicMock:
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = report_row("Dashboard Ejecutivo")
        return conn

    @staticmethod
    def _cancelled_request(first_chunk: bytes = b"abcd") -> Request:
        calls = {"n": 0}

        async def receive():
            calls["n"] += 1
            if calls["n"] == 1:
                return {"type": "http.request", "body": first_chunk, "more_body": True}
            raise asyncio.CancelledError()

        scope = {"type": "http", "method": "POST", "path": "/x", "headers": [(b"content-type", b"application/pdf")]}
        return Request(scope, receive)

    # --- defecto sospechado A ---
    def test_cancellation_mid_stream_leaves_no_part_file(self) -> None:
        # Regresión: CancelledError es BaseException; la limpieza en `finally` de
        # _store_generated_report debe borrar igualmente el .part.
        with self.assertRaises(asyncio.CancelledError):
            self._save(self._cancelled_request())
        self.assertEqual(self._files(), [])

    def test_cancellation_mid_stream_releases_the_upload_slot(self) -> None:
        with self.assertRaises(asyncio.CancelledError):
            self._save(self._cancelled_request())
        self.assertEqual(api_main._active_report_uploads, 0)

    # --- contador ---
    def test_counter_is_incremented_while_the_upload_is_in_flight(self) -> None:
        seen: list[int] = []
        original = api_main._stream_body_to_file

        async def spy(*args, **kwargs):
            seen.append(api_main._active_report_uploads)
            return await original(*args, **kwargs)

        with patch.object(api_main, "_stream_body_to_file", spy):
            self._save(make_request(b"%PDF"), self._ok_conn())
        self.assertEqual(seen, [1])
        self.assertEqual(api_main._active_report_uploads, 0)

    def test_counter_is_released_after_every_outcome(self) -> None:
        failing_db = MagicMock()
        failing_db.execute.side_effect = RuntimeError("db")
        disconnect_scope = {"type": "http", "method": "POST", "path": "/x", "headers": [(b"content-type", b"application/pdf")]}

        async def gone():
            return {"type": "http.disconnect"}

        cases = [
            ("success", lambda: self._save(make_request(b"%PDF"), self._ok_conn()), None),
            ("413", lambda: self._save(make_request(b"x" * 40, declared=0)), 413),
            ("422", lambda: self._save(make_request(b"")), 422),
            ("400", lambda: self._save(Request(disconnect_scope, gone)), 400),
            ("503", lambda: self._save(make_request(b"%PDF"), failing_db), 503),
        ]
        with patch.object(api_main, "MAX_REPORT_BYTES", 16):
            for label, run, status in cases:
                with self.subTest(label):
                    if status is None:
                        run()
                    else:
                        with self.assertRaises(HTTPException) as error:
                            run()
                        self.assertEqual(error.exception.status_code, status)
                    self.assertEqual(api_main._active_report_uploads, 0)
                    if status:
                        self.assertEqual(self._files(), [])
                    else:
                        self.assertEqual([p.name for p in self._files() if p.name.endswith(".part")], [])
                        for leftover in self._files():
                            leftover.unlink()

    def test_429_does_not_increment_the_counter_nor_touch_disk_or_db(self) -> None:
        conn = MagicMock()
        with patch.object(api_main, "MAX_CONCURRENT_REPORT_UPLOADS", 2), patch.object(api_main, "_active_report_uploads", 2):
            with self.assertRaises(HTTPException) as error:
                self._save(make_request(b"%PDF"), conn)
            self.assertEqual(error.exception.status_code, 429)
            self.assertEqual(api_main._active_report_uploads, 2)
        conn.execute.assert_not_called()
        self.assertEqual(self._files(), [])

    def test_unsupported_content_type_does_not_consume_a_slot(self) -> None:
        with self.assertRaises(HTTPException) as error:
            self._save(make_request(b"x", content_type="text/plain"))
        self.assertEqual(error.exception.status_code, 415)
        self.assertEqual(api_main._active_report_uploads, 0)

    # --- 413 ---
    def test_declared_length_over_limit_creates_no_file(self) -> None:
        created: list[Path] = []
        original = api_main.anyio.open_file

        async def spy(path, *args, **kwargs):
            created.append(Path(path))
            return await original(path, *args, **kwargs)

        with patch.object(api_main, "MAX_REPORT_BYTES", 16), patch.object(api_main.anyio, "open_file", spy):
            with self.assertRaises(HTTPException) as error:
                self._save(make_request(b"x" * 8, declared=17))
        self.assertEqual(error.exception.status_code, 413)
        self.assertEqual(created, [])
        self.assertEqual(self._files(), [])

    def test_streaming_over_limit_removes_the_partial_file(self) -> None:
        with patch.object(api_main, "MAX_REPORT_BYTES", 16):
            with self.assertRaises(HTTPException) as error:
                self._save(make_request(b"x" * 20, declared=1))
        self.assertEqual(error.exception.status_code, 413)
        self.assertEqual(self._files(), [])

    def test_body_exactly_at_the_limit_is_accepted(self) -> None:
        conn = self._ok_conn()
        with patch.object(api_main, "MAX_REPORT_BYTES", 16):
            self._save(make_request(b"x" * 16), conn)
        self.assertEqual(conn.execute.call_args_list[0].args[1][-1], 16)
        self.assertEqual(len(self._files()), 1)

    def test_one_byte_over_the_limit_is_rejected(self) -> None:
        with patch.object(api_main, "MAX_REPORT_BYTES", 16):
            with self.assertRaises(HTTPException) as error:
                self._save(make_request(b"x" * 17, declared=16))
        self.assertEqual(error.exception.status_code, 413)

    # --- éxito ---
    def test_success_stores_exact_bytes_under_the_inserted_file_name(self) -> None:
        body = bytes(range(256)) * 3 + b"%PDF-end"
        conn = self._ok_conn()
        self._save(make_request(body), conn)
        files = self._files()
        self.assertEqual(len(files), 1)
        self.assertFalse(files[0].name.endswith(".part"))
        self.assertEqual(files[0].read_bytes(), body)
        params = conn.execute.call_args_list[0].args[1]
        self.assertEqual(params[1], files[0].name)
        self.assertEqual(params[-1], len(body))

    def test_db_error_after_rename_removes_the_final_file(self) -> None:
        conn = MagicMock()
        conn.execute.side_effect = RuntimeError("db")
        with self.assertRaises(HTTPException):
            self._save(make_request(b"%PDF"), conn)
        self.assertEqual(self._files(), [])

    def test_download_logs_nothing_for_a_missing_report(self) -> None:
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = None
        append = MagicMock()
        with (
            patch.object(database, "connection", fake_connection(conn)),
            patch.object(api_main, "_append_access_event", append),
        ):
            with self.assertRaises(HTTPException) as error:
                api_main.download_generated_report("nope", user=user(policy.SUPERVISOR))
        self.assertEqual(error.exception.status_code, 404)
        append.assert_not_called()

    def test_download_logs_nothing_when_the_file_is_missing_on_disk(self) -> None:
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = report_row("Reporte de Auditoría")
        append = MagicMock()
        with (
            patch.object(database, "connection", fake_connection(conn)),
            patch.object(database, "REPORTS_PATH", self.folder),
            patch.object(api_main, "_append_access_event", append),
        ):
            with self.assertRaises(HTTPException) as error:
                api_main.download_generated_report("rep-1", user=user(policy.SUPERVISOR))
        self.assertEqual(error.exception.status_code, 404)
        append.assert_not_called()

    def test_download_inline_vs_attachment_disposition(self) -> None:
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = report_row("Reporte de Auditoría")
        (self.folder / "r.pdf").write_bytes(b"pdf")
        with (
            patch.object(database, "connection", fake_connection(conn)),
            patch.object(database, "REPORTS_PATH", self.folder),
            patch.object(api_main, "_append_access_event", MagicMock()),
        ):
            inline = api_main.download_generated_report("rep-1", download=False, user=user(policy.SUPERVISOR))
            attach = api_main.download_generated_report("rep-1", download=True, user=user(policy.SUPERVISOR))
        self.assertTrue(inline.headers["content-disposition"].startswith("inline"))
        self.assertTrue(attach.headers["content-disposition"].startswith("attachment"))

    def test_resync_failure_on_connection_entry_is_also_swallowed(self) -> None:
        @contextmanager
        def broken():
            raise RuntimeError("sin conexión")
            yield  # pragma: no cover

        with patch.object(database, "connection", broken):
            with self.assertLogs(database.logger, level=logging.ERROR):
                database.resync_report_sequence()

    def test_resync_does_not_swallow_keyboard_interrupt(self) -> None:
        conn = MagicMock()
        conn.execute.side_effect = KeyboardInterrupt()
        with patch.object(database, "connection", fake_connection(conn)):
            with self.assertRaises(KeyboardInterrupt):
                database.resync_report_sequence()


class ReportUploadAbuseProtectionTests(unittest.TestCase):
    """Tope por usuario y plazo total de lectura del cuerpo."""

    # Se reutilizan los auxiliares sin heredar (heredar volvería a ejecutar todas las pruebas base).
    _save = ReportUploadRobustnessTests._save
    _files = ReportUploadRobustnessTests._files
    _ok_conn = ReportUploadRobustnessTests._ok_conn
    _cancelled_request = staticmethod(ReportUploadRobustnessTests._cancelled_request)

    def setUp(self) -> None:
        ReportUploadRobustnessTests.setUp(self)
        patcher = patch.object(api_main, "_active_report_uploads_by_user", {})
        self.by_user = patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _stalled_request() -> Request:
        async def receive():
            await asyncio.sleep(30)
            return {"type": "http.disconnect"}

        scope = {"type": "http", "method": "POST", "path": "/x", "headers": [(b"content-type", b"application/pdf")]}
        return Request(scope, receive)

    def test_per_user_cap_returns_429_with_distinct_message_and_keeps_counters(self) -> None:
        self.by_user["u"] = 1
        with patch.object(api_main, "MAX_REPORT_UPLOADS_PER_USER", 1):
            with self.assertRaises(HTTPException) as error:
                self._save(make_request(b"%PDF"))
        self.assertEqual(error.exception.status_code, 429)
        self.assertEqual(error.exception.headers["Retry-After"], "5")
        self.assertIn("Ya tienes una subida", error.exception.detail)
        self.assertEqual(api_main._active_report_uploads, 0)
        self.assertEqual(self.by_user, {"u": 1})

    def test_other_users_are_not_blocked_by_one_user(self) -> None:
        self.by_user["otro"] = 1
        self._save(make_request(b"%PDF-1.7"), self._ok_conn())
        self.assertEqual(self.by_user, {"otro": 1})

    def test_user_slot_is_released_after_success_and_failure(self) -> None:
        self._save(make_request(b"%PDF-1.7"), self._ok_conn())
        self.assertEqual(self.by_user, {})
        with self.assertRaises(HTTPException):
            self._save(make_request(b""))
        self.assertEqual(self.by_user, {})

    def test_user_slot_is_released_on_cancellation(self) -> None:
        with self.assertRaises(asyncio.CancelledError):
            self._save(self._cancelled_request())
        self.assertEqual(self.by_user, {})
        self.assertEqual(api_main._active_report_uploads, 0)
        self.assertEqual(self._files(), [])

    def test_slow_body_times_out_with_408_and_cleans_up(self) -> None:
        with patch.object(api_main, "REPORT_UPLOAD_TIMEOUT_SECONDS", 0.2):
            with self.assertRaises(HTTPException) as error:
                self._save(self._stalled_request())
        self.assertEqual(error.exception.status_code, 408)
        self.assertIn("tiempo máximo", error.exception.detail)
        self.assertEqual(self._files(), [])
        self.assertEqual(api_main._active_report_uploads, 0)
        self.assertEqual(self.by_user, {})

    def test_part_file_is_closed_when_the_timeout_fires(self) -> None:
        # Si el plazo envolviera el `async with`, el cierre correría dentro del ámbito cancelado y no
        # llegaría a ejecutarse: en Windows el .part abierto no se puede borrar (500 en vez de 408).
        import anyio

        opened = []
        real_open_file = anyio.open_file

        async def tracking_open_file(*args, **kwargs):
            handle = await real_open_file(*args, **kwargs)
            opened.append(handle)
            return handle

        with patch.object(api_main, "REPORT_UPLOAD_TIMEOUT_SECONDS", 0.2), \
                patch.object(api_main.anyio, "open_file", tracking_open_file):
            with self.assertRaises(HTTPException) as error:
                self._save(self._stalled_request())
        self.assertEqual(error.exception.status_code, 408)
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].wrapped.closed)
        self.assertEqual(self._files(), [])


class ReportUploadPerUserEdgeCaseTests(unittest.TestCase):
    """Casos límite de los contadores global y por usuario (sin claves ni cuentas colgadas)."""

    _files = ReportUploadRobustnessTests._files
    _ok_conn = ReportUploadRobustnessTests._ok_conn

    def setUp(self) -> None:
        for name, value in (("_active_report_uploads", 0), ("_active_report_uploads_by_user", {})):
            patcher = patch.object(api_main, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def _call(self, username: str, request: Request):
        account = user(policy.GERENTE)
        account["username"] = username
        return api_main.save_generated_report(
            request, name="Reporte", report_type="Dashboard Ejecutivo", period="2026",
            sections="[]", user=account,
        )

    def _run(self, username: str, request: Request, conn: MagicMock | None = None):
        with (
            patch.object(database, "connection", fake_connection(conn or self._ok_conn())),
            patch.object(database, "REPORTS_PATH", self.folder),
        ):
            return asyncio.run(self._call(username, request))

    def _assert_clean(self) -> None:
        self.assertEqual(api_main._active_report_uploads, 0)
        self.assertEqual(api_main._active_report_uploads_by_user, {})

    @staticmethod
    def _scope() -> dict:
        return {"type": "http", "method": "POST", "path": "/x", "headers": [(b"content-type", b"application/pdf")]}

    def test_counters_are_clean_after_every_outcome(self) -> None:
        async def gone():
            return {"type": "http.disconnect"}

        async def stalled():
            await asyncio.sleep(30)

        cases = [
            ("success", lambda: self._run("ana", make_request(b"%PDF-1.7")), None),
            ("413", lambda: self._run("ana", make_request(b"x" * 40, declared=0)), 413),
            ("415", lambda: self._run("ana", make_request(b"x", content_type="text/plain")), 415),
            ("422", lambda: self._run("ana", make_request(b"")), 422),
            ("400 desconexion", lambda: self._run("ana", Request(self._scope(), gone)), 400),
            ("408", lambda: self._run("ana", Request(self._scope(), stalled)), 408),
        ]
        with patch.object(api_main, "MAX_REPORT_BYTES", 16), patch.object(api_main, "REPORT_UPLOAD_TIMEOUT_SECONDS", 0.1):
            for label, run, status in cases:
                with self.subTest(label):
                    if status is None:
                        run()
                    else:
                        with self.assertRaises(HTTPException) as error:
                            run()
                        self.assertEqual(error.exception.status_code, status)
                    self._assert_clean()
                    self.assertEqual([p for p in self._files() if p.name.endswith(".part")], [])
                    for leftover in self._files():
                        leftover.unlink()

    def test_timeout_after_partial_body_leaves_no_files_and_no_db_insert(self) -> None:
        calls = {"n": 0}

        async def receive():
            calls["n"] += 1
            if calls["n"] == 1:
                return {"type": "http.request", "body": b"%PDF-partial", "more_body": True}
            await asyncio.sleep(30)

        conn = MagicMock()
        with patch.object(api_main, "REPORT_UPLOAD_TIMEOUT_SECONDS", 0.2):
            with self.assertRaises(HTTPException) as error:
                self._run("ana", Request(self._scope(), receive), conn)
        self.assertEqual(error.exception.status_code, 408)
        self.assertEqual(self._files(), [])
        conn.execute.assert_not_called()
        self._assert_clean()

    def test_user_can_upload_again_after_a_timeout(self) -> None:
        async def stalled():
            await asyncio.sleep(30)

        with patch.object(api_main, "REPORT_UPLOAD_TIMEOUT_SECONDS", 0.1):
            with self.assertRaises(HTTPException):
                self._run("ana", Request(self._scope(), stalled))
        self._run("ana", make_request(b"%PDF-1.7"))
        self._assert_clean()

    def test_global_cap_does_not_touch_the_user_counter(self) -> None:
        conn = MagicMock()
        with patch.object(api_main, "MAX_CONCURRENT_REPORT_UPLOADS", 1), patch.object(api_main, "_active_report_uploads", 1):
            with self.assertRaises(HTTPException) as error:
                self._run("ana", make_request(b"%PDF"), conn)
            self.assertEqual(api_main._active_report_uploads, 1)
        self.assertEqual(error.exception.status_code, 429)
        self.assertEqual(error.exception.headers["Retry-After"], "5")
        self.assertIn("demasiadas subidas", error.exception.detail)
        self.assertNotIn("Ya tienes", error.exception.detail)
        self.assertEqual(api_main._active_report_uploads_by_user, {})
        conn.execute.assert_not_called()
        self.assertEqual(self._files(), [])

    def test_different_users_upload_concurrently_while_the_same_user_is_blocked(self) -> None:
        async def scenario() -> None:
            gate = asyncio.Event()

            def held_request() -> Request:
                sent = {"first": False}

                async def receive():
                    if not sent["first"]:
                        sent["first"] = True
                        return {"type": "http.request", "body": b"%PDF", "more_body": True}
                    await gate.wait()
                    return {"type": "http.request", "body": b"-1.7", "more_body": False}

                return Request(self._scope(), receive)

            with (
                patch.object(database, "connection", fake_connection(self._ok_conn())),
                patch.object(database, "REPORTS_PATH", self.folder),
                patch.object(api_main, "MAX_CONCURRENT_REPORT_UPLOADS", 4),
                patch.object(api_main, "MAX_REPORT_UPLOADS_PER_USER", 1),
            ):
                first = asyncio.create_task(self._call("ana", held_request()))
                second = asyncio.create_task(self._call("beto", held_request()))
                await asyncio.sleep(0.05)
                self.assertEqual(api_main._active_report_uploads, 2)
                self.assertEqual(api_main._active_report_uploads_by_user, {"ana": 1, "beto": 1})
                with self.assertRaises(HTTPException) as blocked:
                    await self._call("ana", make_request(b"%PDF"))
                self.assertEqual(blocked.exception.status_code, 429)
                self.assertEqual(blocked.exception.headers["Retry-After"], "5")
                self.assertIn("Ya tienes una subida", blocked.exception.detail)
                self.assertEqual(api_main._active_report_uploads, 2)
                self.assertEqual(api_main._active_report_uploads_by_user, {"ana": 1, "beto": 1})
                gate.set()
                await asyncio.gather(first, second)
                self.assertEqual(api_main._active_report_uploads, 0)
                self.assertEqual(api_main._active_report_uploads_by_user, {})
                await self._call("ana", make_request(b"%PDF-1.7"))

        asyncio.run(scenario())
        self._assert_clean()

    def test_per_user_limit_above_one_allows_that_many_and_no_more(self) -> None:
        by_user = api_main._active_report_uploads_by_user
        by_user["ana"] = 1
        with patch.object(api_main, "MAX_REPORT_UPLOADS_PER_USER", 2):
            self._run("ana", make_request(b"%PDF-1.7"))
            self.assertEqual(by_user, {"ana": 1})
            by_user["ana"] = 2
            with self.assertRaises(HTTPException) as error:
                self._run("ana", make_request(b"%PDF-1.7"))
        self.assertEqual(error.exception.status_code, 429)
        self.assertEqual(by_user, {"ana": 2})

    def test_cancellation_and_disconnect_leave_no_user_keys(self) -> None:
        with self.assertRaises(asyncio.CancelledError):
            self._run("ana", ReportUploadRobustnessTests._cancelled_request())
        self._assert_clean()
        self.assertEqual(self._files(), [])


class StaleReportPartCleanupTests(unittest.TestCase):
    def test_removes_only_old_part_files(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            old, fresh, report = root / ".old.part", root / ".fresh.part", root / "r.pdf"
            for path in (old, fresh, report):
                path.write_bytes(b"x")
            stale = time.time() - 2 * 3600
            os.utime(old, (stale, stale))
            os.utime(report, (stale, stale))
            with patch.object(database, "REPORTS_PATH", root), self.assertLogs(database.logger, level=logging.INFO):
                removed = database.cleanup_stale_report_parts()
            self.assertEqual(removed, 1)
            self.assertFalse(old.exists())
            self.assertTrue(fresh.exists())
            self.assertTrue(report.exists())

    def test_failure_is_not_fatal(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            part = Path(folder) / ".old.part"
            part.write_bytes(b"x")
            stale = time.time() - 2 * 3600
            os.utime(part, (stale, stale))
            with (
                patch.object(database, "REPORTS_PATH", Path(folder)),
                patch.object(Path, "unlink", side_effect=PermissionError("denegado")),
                self.assertLogs(database.logger, level=logging.WARNING),
            ):
                self.assertEqual(database.cleanup_stale_report_parts(), 0)

    def test_missing_directory_is_not_fatal(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(database, "REPORTS_PATH", Path(folder) / "no-existe"):
                self.assertEqual(database.cleanup_stale_report_parts(), 0)

    def test_counts_every_old_part_and_keeps_old_final_reports(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            old_parts = [root / f".rep-{i}.pdf.part" for i in range(3)]
            finals = [root / "RPT-001.pdf", root / "RPT-002.docx", root / "part", root / "x.part"]
            fresh = root / ".fresh.pdf.part"
            for path in (*old_parts, *finals, fresh):
                path.write_bytes(b"x")
            stale = time.time() - 5 * 3600
            for path in (*old_parts, *finals):
                os.utime(path, (stale, stale))
            with patch.object(database, "REPORTS_PATH", root), self.assertLogs(database.logger, level=logging.INFO):
                removed = database.cleanup_stale_report_parts()
            self.assertEqual(removed, 3)
            self.assertFalse(any(path.exists() for path in old_parts))
            self.assertTrue(all(path.exists() for path in (*finals, fresh)))

    def test_nothing_to_remove_returns_zero_without_logging_info(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            fresh = Path(folder) / ".fresh.part"
            fresh.write_bytes(b"x")
            with patch.object(database, "REPORTS_PATH", Path(folder)), self.assertNoLogs(database.logger, level=logging.INFO):
                self.assertEqual(database.cleanup_stale_report_parts(), 0)
            self.assertTrue(fresh.exists())

    def test_custom_max_age_and_directories_named_part_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            recent = root / ".recent.part"
            recent.write_bytes(b"x")
            folder_part = root / ".dir.part"
            folder_part.mkdir()
            ago = time.time() - 120
            os.utime(recent, (ago, ago))
            os.utime(folder_part, (ago, ago))
            with patch.object(database, "REPORTS_PATH", root), self.assertLogs(database.logger, level=logging.INFO):
                self.assertEqual(database.cleanup_stale_report_parts(max_age_seconds=60), 1)
            self.assertFalse(recent.exists())
            self.assertTrue(folder_part.is_dir())

    def test_one_failed_unlink_does_not_stop_the_others(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            parts = [root / ".a.part", root / ".b.part"]
            stale = time.time() - 2 * 3600
            for path in parts:
                path.write_bytes(b"x")
                os.utime(path, (stale, stale))
            original = Path.unlink
            seen: list[str] = []

            def flaky(self_path, *args, **kwargs):
                seen.append(self_path.name)
                if len(seen) == 1:
                    raise PermissionError("denegado")
                return original(self_path, *args, **kwargs)

            with (
                patch.object(database, "REPORTS_PATH", root),
                patch.object(Path, "unlink", flaky),
                self.assertLogs(database.logger, level=logging.INFO),
            ):
                removed = database.cleanup_stale_report_parts()
            self.assertEqual(removed, 1)
            self.assertEqual(len(seen), 2)
            self.assertEqual(sum(path.exists() for path in parts), 1)


class ReportSizeLimitMessageTests(unittest.TestCase):
    def test_limits_are_readable(self) -> None:
        self.assertEqual(api_main._format_size_limit(50 * 1024 * 1024), "50 MB")
        self.assertEqual(api_main._format_size_limit(1536 * 1024), "1,5 MB")
        self.assertEqual(api_main._format_size_limit(10_000_000), "9,5 MB")
        self.assertEqual(api_main._format_size_limit(512 * 1024), "512 KB")
        self.assertEqual(api_main._format_size_limit(100), "100 bytes")

    def test_413_detail_uses_the_readable_limit(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(HTTPException) as error:
                asyncio.run(api_main._stream_body_to_file(make_request(b"x" * 200, declared=0), 100, Path(folder) / "x.part"))
        self.assertNotIn("0 MB", error.exception.detail)
        self.assertIn("100 bytes", error.exception.detail)


if __name__ == "__main__":
    unittest.main()
