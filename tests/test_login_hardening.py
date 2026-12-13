"""Tests de endurecimiento de POST /api/auth/login (bloqueo progresivo, tiempos, token).

LIMITACION IMPORTANTE: login_attempts / access_events / auth_sessions se simulan con
FakeConn, que reimplementa en Python la semantica ESPERADA de cada sentencia (reconocida
por fragmentos del texto SQL). El try-lock solo se modela como libre/ocupado (lock_busy) y la
transaccion como copia al entrar / restauracion si sale con excepcion (rollback). Por tanto el
SQL real (COUNT/EXTRACT/make_interval, DELETE ... FOR UPDATE SKIP LOCKED, pg_try_advisory_xact_lock
(int, hashtext), el DDL de login_attempts y su indice) NO queda validado por estos tests;
requiere una instancia PostgreSQL real.
"""
import base64
import os
import re
import time
import unittest
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

from api import database, main as api_main

MAX_FAILS = api_main.LOGIN_MAX_FAILED_ATTEMPTS
BASE = api_main.LOGIN_LOCKOUT_BASE_SECONDS
CAP = api_main.LOGIN_LOCKOUT_MAX_SECONDS
WINDOW = api_main.LOGIN_LOCKOUT_WINDOW_SECONDS
INVALID = api_main.LOGIN_INVALID_USERNAME_KEY
PASSWORD = "contraseña-correcta-123"


class FakeConn:
    """Simula la conexion: tablas en memoria y reloj en segundos (ver aviso del modulo)."""

    def __init__(self, account=None) -> None:
        self.account = account
        self.attempts: list[dict] = []  # login_attempts: {"username","at"}
        self.events: list[dict] = []  # access_events: {"username","result"}
        self.sessions: list[str] = []
        self.now = 10_000.0
        self.sql_log: list[str] = []
        self.lock_keys: list[str] = []
        self.lock_busy = False
        self.tx = 0  # numero de transaccion en curso
        self.ops: list[tuple[int, str]] = []  # (tx, "purge"|"lock")

    @contextmanager
    def transaction(self):
        """Modela `with database.connection()`: commit al salir bien, rollback si sale con excepcion."""
        self.tx += 1
        saved = (list(self.attempts), list(self.events), list(self.sessions))
        try:
            yield self
        except BaseException:
            self.attempts, self.events, self.sessions = saved
            raise

    def execute(self, sql, params=()):
        self.sql_log.append(sql)
        result = MagicMock()
        text = " ".join(sql.split())
        if "pg_try_advisory_xact_lock" in text:
            self.ops.append((self.tx, "lock"))
            self.lock_keys.append(params[1])
            result.fetchone.return_value = {"locked": not self.lock_busy}
        elif text.startswith("DELETE FROM login_attempts WHERE id IN"):
            self.ops.append((self.tx, "purge"))
            assert "FOR UPDATE SKIP LOCKED" in text and "clock_timestamp" not in text
            cutoff = self.now - params[0]
            old = [a for a in self.attempts if a["at"] < cutoff][: params[1]]
            self.attempts = [a for a in self.attempts if a not in old]
        elif text.startswith("SELECT COUNT(*)") and "FROM login_attempts" in text:
            recent = [a["at"] for a in self.attempts if a["username"] == params[0] and a["at"] > self.now - params[1]]
            result.fetchone.return_value = {
                "failures": len(recent),
                "since_last": (self.now - max(recent)) if recent else 0.0,
            }
        elif text.startswith("INSERT INTO login_attempts"):
            self.attempts.append({"username": params[0], "at": self.now})
        elif text.startswith("DELETE FROM login_attempts WHERE username"):
            self.attempts = [a for a in self.attempts if a["username"] != params[0]]
        elif "FROM managed_users" in text:
            result.fetchone.return_value = self.account
        elif "INSERT INTO access_events" in text:
            outcome = "Denegado" if "'Denegado'" in text else "Permitido"
            self.events.append({"username": params[0], "result": outcome})
        elif "INSERT INTO auth_sessions" in text:
            self.sessions.append(params[0])
        return result

    def inserted(self, outcome: str) -> int:
        return sum(1 for e in self.events if e["result"] == outcome)

    def attempts_for(self, key: str) -> int:
        return sum(1 for a in self.attempts if a["username"] == key)


def make_account(active: bool = True) -> dict:
    return {
        "username": "ana",
        "display_name": "Ana",
        "role": "Analista de Datos",
        "permissions": ["dashboard"],
        "active": active,
        "password_hash": database.hash_password(PASSWORD),
    }


def do_login(fake: FakeConn, username="ana", password=PASSWORD):
    api_main._login_last_purge = 0.0  # permite la purga en cada llamada de test
    with patch.object(api_main.database, "connection", side_effect=fake.transaction):
        return api_main.login(api_main.LoginRequest(username=username, password=password))


def fail_login(fake: FakeConn, username="ana", password="incorrecta") -> HTTPException:
    with unittest.TestCase().assertRaises(HTTPException) as ctx:
        do_login(fake, username=username, password=password)
    return ctx.exception


def fail_until_locked(fake: FakeConn) -> None:
    for _ in range(MAX_FAILS):
        assert fail_login(fake).status_code == 401


class LoginHardeningTests(unittest.TestCase):
    def test_wrong_password_returns_401_and_records_failure(self) -> None:
        fake = FakeConn(make_account())
        error = fail_login(fake)
        self.assertEqual(error.status_code, 401)
        self.assertEqual(fake.inserted("Denegado"), 1)
        self.assertEqual(fake.events[0]["username"], "ana")
        self.assertEqual(fake.attempts_for("ana"), 1)
        self.assertEqual(fake.sessions, [])
        self.assertEqual(fake.lock_keys, ["login:ana"])  # el lock se pide antes de comprobar

    def test_lockout_after_threshold_returns_429_with_retry_after(self) -> None:
        fake = FakeConn(make_account())
        fail_until_locked(fake)
        fake.now += 10
        error = fail_login(fake)
        self.assertEqual(error.status_code, 429)
        self.assertEqual(int(error.headers["Retry-After"]), BASE - 10)

    def test_lockout_rejects_even_correct_password_without_new_records(self) -> None:
        fake = FakeConn(make_account())
        fail_until_locked(fake)
        attempts, events = list(fake.attempts), list(fake.events)
        for pwd in ("incorrecta", PASSWORD):
            self.assertEqual(fail_login(fake, password=pwd).status_code, 429)
        self.assertEqual(fake.attempts, attempts)
        self.assertEqual(fake.events, events)
        self.assertEqual(fake.sessions, [])

    def test_below_threshold_is_not_locked(self) -> None:
        fake = FakeConn(make_account())
        for _ in range(MAX_FAILS - 1):
            self.assertEqual(fail_login(fake).status_code, 401)
        self.assertIn("token", do_login(fake))

    def test_lockout_ends_after_delay_and_progressive_delay_grows(self) -> None:
        fake = FakeConn(make_account())
        fail_until_locked(fake)
        fake.now += BASE  # termina la primera espera
        self.assertEqual(fail_login(fake).status_code, 401)  # fallo N+1
        fake.now += 1
        error = fail_login(fake)  # ahora la espera total es 2*BASE
        self.assertEqual(error.status_code, 429)
        self.assertEqual(int(error.headers["Retry-After"]), min(2 * BASE, CAP) - 1)

    def test_delay_is_capped(self) -> None:
        self.assertEqual(api_main._login_lockout_seconds(MAX_FAILS - 1), 0)
        self.assertEqual(api_main._login_lockout_seconds(MAX_FAILS), BASE)
        self.assertEqual(api_main._login_lockout_seconds(MAX_FAILS + 1), min(2 * BASE, CAP))
        for failures in (MAX_FAILS + 30, MAX_FAILS + 1000, 10**6):
            self.assertEqual(api_main._login_lockout_seconds(failures), CAP)
        fake = FakeConn(make_account())
        fake.attempts = [{"username": "ana", "at": fake.now} for _ in range(MAX_FAILS + 40)]
        error = fail_login(fake)
        self.assertEqual(error.status_code, 429)
        self.assertLessEqual(int(error.headers["Retry-After"]), CAP)

    def test_lockout_expires_after_window(self) -> None:
        fake = FakeConn(make_account())
        fail_until_locked(fake)
        fake.now += WINDOW + 1
        self.assertIn("token", do_login(fake))

    def test_old_attempts_are_purged_opportunistically(self) -> None:
        fake = FakeConn(make_account())
        fake.attempts = [{"username": "otro", "at": fake.now - WINDOW - 5}]
        do_login(fake)
        self.assertEqual(fake.attempts, [])

    def test_lockout_is_per_user(self) -> None:
        fake = FakeConn(make_account())
        fake.attempts = [{"username": "otro", "at": fake.now} for _ in range(MAX_FAILS)]
        self.assertIn("token", do_login(fake))

    def test_success_clears_previous_failures(self) -> None:
        fake = FakeConn(make_account())
        for _ in range(MAX_FAILS - 1):
            fail_login(fake)
        fake.attempts.append({"username": "otro", "at": fake.now})
        do_login(fake)
        self.assertEqual(fake.attempts_for("ana"), 0)
        self.assertEqual(fake.attempts_for("otro"), 1)  # solo borra los de ese usuario
        for _ in range(MAX_FAILS - 1):
            self.assertEqual(fail_login(fake).status_code, 401)
        self.assertIn("token", do_login(fake))

    def test_success_returns_urlsafe_token_of_expected_length(self) -> None:
        fake = FakeConn(make_account())
        data = do_login(fake)
        token = data["token"]
        self.assertRegex(token, r"^[A-Za-z0-9_-]+$")
        self.assertEqual(len(token), 43)  # token_urlsafe(32) -> 43 caracteres base64url
        self.assertEqual(len(base64.urlsafe_b64decode(token + "=")), 32)
        self.assertEqual(data["user"]["username"], "ana")
        self.assertNotIn("password_hash", data["user"])
        self.assertEqual(fake.inserted("Permitido"), 1)
        self.assertEqual(fake.sessions, [database.token_digest(token)])  # create_session usa la misma conexion
        self.assertNotEqual(token, do_login(fake)["token"])

    def test_invalid_usernames_are_not_stored_and_use_shared_key(self) -> None:
        fake = FakeConn(make_account())
        for raw in ("a b'; DROP TABLE x;--", "ñandú", "x" * 100, "<script>"):
            self.assertEqual(fail_login(fake, username=raw).status_code, 401)
        self.assertEqual(fake.attempts_for(INVALID), 4)
        self.assertEqual({a["username"] for a in fake.attempts}, {INVALID})
        self.assertEqual({e["username"] for e in fake.events}, {"desconocido"})
        self.assertEqual(set(fake.lock_keys), {"login:" + INVALID})
        self.assertEqual(fake.sessions, [])

    def test_invalid_username_bucket_locks_without_touching_real_users(self) -> None:
        fake = FakeConn(make_account())
        for i in range(MAX_FAILS):
            fail_login(fake, username=f"mal usuario {i}")
        self.assertEqual(fail_login(fake, username="otro invalido").status_code, 429)
        self.assertIn("token", do_login(fake))

    def test_empty_username_after_strip_returns_same_generic_401(self) -> None:
        fake = FakeConn(make_account())
        error = fail_login(fake, username="   ")
        reference = fail_login(FakeConn(make_account()), password="incorrecta")
        self.assertEqual(error.status_code, 401)
        self.assertEqual(error.detail, reference.detail)
        self.assertEqual(fake.sql_log, [])  # ni siquiera toca la base de datos
        self.assertEqual(fake.attempts, [])

    def test_username_is_normalized_before_use(self) -> None:
        fake = FakeConn(make_account())
        fail_login(fake, username="  ANA ")
        self.assertEqual(fake.attempts_for("ana"), 1)
        self.assertEqual(fake.events[0]["username"], "ana")

    def test_nonexistent_and_inactive_users_call_dummy_and_same_401(self) -> None:
        details = []
        for account in (None, make_account(active=False)):
            fake = FakeConn(account)
            with patch.object(api_main.database, "verify_password_dummy") as dummy, \
                    patch.object(api_main.database, "verify_password") as real:
                error = fail_login(fake, password=PASSWORD)
            dummy.assert_called_once_with(PASSWORD)
            real.assert_not_called()
            self.assertEqual(error.status_code, 401)
            self.assertEqual(fake.inserted("Denegado"), 1)
            details.append(error.detail)
        details.append(fail_login(FakeConn(make_account())).detail)
        self.assertEqual(len(set(details)), 1)

    def test_existing_active_user_does_not_call_dummy(self) -> None:
        fake = FakeConn(make_account())
        with patch.object(api_main.database, "verify_password_dummy") as dummy:
            do_login(fake)
        dummy.assert_not_called()

    def test_verify_password_dummy_runs_and_never_accepts(self) -> None:
        with patch.object(database, "verify_password", return_value=False) as vp:
            self.assertIsNone(database.verify_password_dummy("x"))
        vp.assert_called_once_with("x", database._DUMMY_PASSWORD_HASH)
        self.assertTrue(re.match(r"^pbkdf2_sha256\$\d+\$", database._DUMMY_PASSWORD_HASH))

    def test_401_keeps_recorded_failure_after_rollback_model(self) -> None:
        # Si el 401 se lanzara dentro del `with`, el rollback del fake borraria intento y evento.
        fake = FakeConn(make_account())
        self.assertEqual(fail_login(fake).status_code, 401)
        self.assertEqual(fake.attempts_for("ana"), 1)
        self.assertEqual(fake.inserted("Denegado"), 1)

    def test_fake_rolls_back_when_exception_escapes_the_with(self) -> None:
        # Regresion: detecta (meta-test) que el modelo descartaria un fallo si el 401 saliera del `with`.
        fake = FakeConn(make_account())
        with self.assertRaises(HTTPException):
            with fake.transaction() as conn:
                conn.execute("INSERT INTO login_attempts (username) VALUES (%s)", ("ana",))
                raise HTTPException(status_code=401)
        self.assertEqual(fake.attempts, [])

    def test_401_raised_inside_with_would_be_detected(self) -> None:
        fake = FakeConn(make_account())
        original = api_main.HTTPException

        def buggy_login(credentials):
            with api_main.database.connection() as conn:
                conn.execute("INSERT INTO login_attempts (username, attempted_at) VALUES (%s, clock_timestamp())", ("ana",))
                raise original(status_code=401)

        with patch.object(api_main.database, "connection", side_effect=fake.transaction):
            with self.assertRaises(HTTPException):
                buggy_login(None)
        self.assertEqual(fake.attempts_for("ana"), 0)  # el test real (arriba) exigiria 1 y fallaria

    def test_429_leaves_no_rows_or_events(self) -> None:
        fake = FakeConn(make_account())
        fail_until_locked(fake)
        attempts, events = list(fake.attempts), list(fake.events)
        self.assertEqual(fail_login(fake).status_code, 429)
        self.assertEqual((fake.attempts, fake.events, fake.sessions), (attempts, events, []))

    def test_busy_try_lock_returns_429_immediately_without_records(self) -> None:
        fake = FakeConn(make_account())
        fake.lock_busy = True
        with patch.object(api_main.database, "verify_password") as real, \
                patch.object(api_main.database, "verify_password_dummy") as dummy:
            error = fail_login(fake, password=PASSWORD)
        self.assertEqual(error.status_code, 429)
        self.assertEqual(error.headers["Retry-After"], str(api_main.LOGIN_LOCK_BUSY_RETRY_AFTER))
        real.assert_not_called()
        dummy.assert_not_called()
        self.assertEqual((fake.attempts, fake.events, fake.sessions), ([], [], []))

    def test_lock_uses_two_int_form_with_own_namespace(self) -> None:
        fake = FakeConn(make_account())
        do_login(fake)
        lock_sql = next(" ".join(q.split()) for q in fake.sql_log if "pg_try_advisory_xact_lock" in q)
        self.assertIn("pg_try_advisory_xact_lock(%s, hashtext(%s::text))", lock_sql)
        self.assertNotEqual(api_main.LOGIN_LOCK_CLASSID, 684257139)

    def test_purge_runs_in_its_own_transaction_before_the_lock(self) -> None:
        fake = FakeConn(make_account())
        do_login(fake)
        self.assertEqual([kind for _, kind in fake.ops], ["purge", "lock"])
        purge_tx, lock_tx = fake.ops[0][0], fake.ops[1][0]
        self.assertNotEqual(purge_tx, lock_tx)

    def test_purge_failure_does_not_block_login(self) -> None:
        fake = FakeConn(make_account())
        with patch.object(api_main, "_purge_old_login_attempts", side_effect=lambda: None):
            self.assertIn("token", do_login(fake))
        self.assertNotIn("purge", [kind for _, kind in fake.ops])

    def test_purge_is_throttled(self) -> None:
        fake = FakeConn(make_account())
        do_login(fake)
        with patch.object(api_main.database, "connection", side_effect=fake.transaction):
            fake.ops.clear()
            api_main._purge_old_login_attempts()  # justo despues de otra: no corre
        self.assertEqual(fake.ops, [])

    def test_legacy_user_outside_regex_can_log_in_and_is_not_stored(self) -> None:
        account = make_account()
        account["username"] = "ana@corp"
        fake = FakeConn(account)
        self.assertEqual(fail_login(fake, username="ana@corp", password="mala").status_code, 401)
        self.assertEqual({a["username"] for a in fake.attempts}, {INVALID})
        self.assertEqual({e["username"] for e in fake.events}, {"desconocido"})
        self.assertIn("token", do_login(fake, username="ana@corp"))
        self.assertEqual(fake.attempts_for(INVALID), 1)  # el cubo compartido no se vacia

    def test_overlong_username_skips_lookup(self) -> None:
        fake = FakeConn(make_account())
        with patch.object(api_main, "LOGIN_LEGACY_LOOKUP_MAX_LENGTH", 50):
            fail_login(fake, username="x" * 100)  # LoginRequest ya limita a 128; aqui se baja el umbral
        self.assertFalse(any("managed_users" in q for q in fake.sql_log))

    def test_unexpected_error_returns_503(self) -> None:
        connection = MagicMock()
        connection.__enter__.side_effect = RuntimeError("db caida")
        api_main._login_last_purge = time.monotonic()  # sin purga previa: probamos el with principal
        with patch.object(api_main.database, "connection", return_value=connection):
            with self.assertRaises(HTTPException) as ctx:
                api_main.login(api_main.LoginRequest(username="ana", password="x"))
        self.assertEqual(ctx.exception.status_code, 503)


class CreateSessionAndClearTests(unittest.TestCase):
    def test_create_session_with_conn_does_not_open_another_connection(self) -> None:
        fake = FakeConn()
        with patch.object(database, "connection") as opener:
            token = database.create_session("ana", fake)
        opener.assert_not_called()
        self.assertEqual(fake.sessions, [database.token_digest(token)])

    def test_create_session_without_conn_keeps_previous_behavior(self) -> None:
        fake = FakeConn()
        connection = MagicMock()
        connection.__enter__.return_value = fake
        with patch.object(database, "connection", return_value=connection):
            token = database.create_session("ana")
        self.assertEqual(fake.sessions, [database.token_digest(token)])

    def _clear(self, username):
        conn = MagicMock()
        conn.execute.return_value.rowcount = 3
        connection = MagicMock()
        connection.__enter__.return_value = conn
        with patch.object(database, "connection", return_value=connection):
            deleted = database.clear_login_attempts(username)
        return deleted, conn

    def test_clear_login_attempts_for_one_user_is_normalized_and_parametrized(self) -> None:
        deleted, conn = self._clear("  ANA ")
        self.assertEqual(deleted, 3)
        sql, params = conn.execute.call_args.args
        self.assertEqual(sql, "DELETE FROM login_attempts WHERE username = %s")
        self.assertEqual(params, ("ana",))

    def test_clear_login_attempts_all(self) -> None:
        deleted, conn = self._clear(None)
        self.assertEqual(deleted, 3)
        self.assertEqual(conn.execute.call_args.args, ("DELETE FROM login_attempts",))

    def test_clear_never_touches_access_events(self) -> None:
        _, conn = self._clear("ana")
        self.assertNotIn("access_events", str(conn.execute.call_args_list))


class EnvPositiveIntTests(unittest.TestCase):
    def test_valid_value(self) -> None:
        with patch.dict("os.environ", {"X_TEST": "7"}):
            self.assertEqual(api_main._env_positive_int("X_TEST", 5), 7)

    def test_invalid_zero_negative_empty_and_unset_use_default(self) -> None:
        for raw in ("abc", "0", "-3", "", "1.5", "  "):
            with patch.dict("os.environ", {"X_TEST": raw}):
                self.assertEqual(api_main._env_positive_int("X_TEST", 5), 5, raw)
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(api_main._env_positive_int("X_TEST", 5), 5)

    def test_whitespace_padded_number_is_accepted(self) -> None:
        with patch.dict("os.environ", {"X_TEST": " 9 "}):
            self.assertEqual(api_main._env_positive_int("X_TEST", 5), 9)

    def test_values_above_ceiling_are_clamped(self) -> None:
        with patch.dict("os.environ", {"X_TEST": "999999999"}):
            self.assertEqual(api_main._env_positive_int("X_TEST", 5, max_value=100), 100)
        with patch.dict("os.environ", {"X_TEST": "100"}):
            self.assertEqual(api_main._env_positive_int("X_TEST", 5, max_value=100), 100)
        with patch.dict("os.environ", {"X_TEST": "50"}):
            self.assertEqual(api_main._env_positive_int("X_TEST", 5, max_value=100), 50)

    LOGIN_ENV = (
        "LOGIN_MAX_FAILED_ATTEMPTS",
        "LOGIN_LOCKOUT_WINDOW_SECONDS",
        "LOGIN_LOCKOUT_MAX_SECONDS",
        "LOGIN_LOCKOUT_BASE_SECONDS",
    )

    def _settings(self, **env):
        clean = {k: v for k, v in os.environ.items() if k not in self.LOGIN_ENV}
        with patch.dict("os.environ", {**clean, **env}, clear=True):
            return api_main._load_login_settings()

    def test_settings_respect_ceilings(self) -> None:
        attempts, window, cap, base = self._settings(
            LOGIN_MAX_FAILED_ATTEMPTS="100000",
            LOGIN_LOCKOUT_WINDOW_SECONDS="99999999",
            LOGIN_LOCKOUT_MAX_SECONDS="99999999",
            LOGIN_LOCKOUT_BASE_SECONDS="99999999",
        )
        self.assertEqual((attempts, window, cap, base), (100, 86400, 86400, 3600))

    def test_defaults_independent_of_environment(self) -> None:
        self.assertEqual(self._settings(), (5, 900, 900, 30))

    def test_window_is_forced_to_be_at_least_the_cap(self) -> None:
        _, window, cap, _ = self._settings(LOGIN_LOCKOUT_WINDOW_SECONDS="60", LOGIN_LOCKOUT_MAX_SECONDS="600")
        self.assertEqual((window, cap), (600, 600))

    def test_base_is_capped_by_max_seconds(self) -> None:
        _, _, cap, base = self._settings(LOGIN_LOCKOUT_MAX_SECONDS="20", LOGIN_LOCKOUT_BASE_SECONDS="30")
        self.assertEqual((cap, base), (20, 20))

    def test_module_constants_are_coherent(self) -> None:
        self.assertGreaterEqual(WINDOW, CAP)
        self.assertLessEqual(BASE, CAP)


class SeedSupervisorTests(unittest.TestCase):
    def _seed(self, username: str):
        env = {"SEED_ADMIN_USERNAME": username, "SEED_ADMIN_PASSWORD": "una-clave-larga-123", "SEED_ADMIN_NAME": "Sup"}
        with patch.dict("os.environ", env), patch.object(database, "connection") as opener:
            database.seed_initial_supervisor()
        return opener

    def test_username_outside_login_regex_fails_explicitly_without_db(self) -> None:
        for bad in ("admin@corp", "con espacio", "ñandú", "x" * 65):
            with patch.dict("os.environ", {"SEED_ADMIN_USERNAME": bad, "SEED_ADMIN_PASSWORD": "una-clave-larga-123"}), \
                    patch.object(database, "connection") as opener:
                with self.assertRaises(ValueError) as ctx:
                    database.seed_initial_supervisor()
            self.assertIn("SEED_ADMIN_USERNAME", str(ctx.exception))
            opener.assert_not_called()

    def test_valid_username_passes_validation(self) -> None:
        opener = self._seed("Admin.Root-1")
        opener.assert_called()  # llega a la base (simulada)

    def test_seed_and_login_share_one_regex(self) -> None:
        self.assertIs(api_main.database.USERNAME_RE, database.USERNAME_RE)


class PasswordResetClearsAttemptsTests(unittest.TestCase):
    def test_supervisor_password_reset_deletes_login_attempts_in_same_transaction(self) -> None:
        conn = MagicMock()
        calls: list[str] = []

        def execute(sql, params=()):
            text = " ".join(sql.split())
            calls.append(text)
            result = MagicMock()
            if text.startswith("SELECT role, permissions"):
                result.fetchone.return_value = {"role": "Analista de Datos", "permissions": ["dashboard"]}
            elif text.startswith("UPDATE managed_users"):
                result.fetchone.return_value = {
                    "username": "ana", "display_name": "Ana", "role": "Analista de Datos",
                    "permissions": ["dashboard"], "active": True, "password_hash": "x",
                }
            return result

        conn.execute.side_effect = execute
        connection = MagicMock()
        connection.__enter__.return_value = conn
        supervisor = {"username": "sup", "role": "Supervisor de Cumplimiento"}
        with patch.object(api_main.database, "connection", return_value=connection) as opener:
            api_main.update_user("ana", api_main.UserUpdateRequest(password="otra-clave-larga-1"), supervisor)
        self.assertEqual(opener.call_count, 1)  # una sola transaccion
        self.assertIn("DELETE FROM login_attempts WHERE username = %s", calls)

    def test_update_without_password_keeps_attempts(self) -> None:
        conn = MagicMock()
        calls: list[str] = []

        def execute(sql, params=()):
            text = " ".join(sql.split())
            calls.append(text)
            result = MagicMock()
            if text.startswith("SELECT role, permissions"):
                result.fetchone.return_value = {"role": "Analista de Datos", "permissions": ["dashboard"]}
            elif text.startswith("UPDATE managed_users"):
                result.fetchone.return_value = {
                    "username": "ana", "display_name": "Nuevo", "role": "Analista de Datos",
                    "permissions": ["dashboard"], "active": True, "password_hash": "x",
                }
            return result

        conn.execute.side_effect = execute
        connection = MagicMock()
        connection.__enter__.return_value = conn
        with patch.object(api_main.database, "connection", return_value=connection):
            api_main.update_user("ana", api_main.UserUpdateRequest(name="Nuevo"), {"username": "sup", "role": "Supervisor de Cumplimiento"})
        self.assertNotIn("DELETE FROM login_attempts WHERE username = %s", calls)


if __name__ == "__main__":
    unittest.main()
