"""Desbloqueo de emergencia del login (uso por un supervisor con acceso al servidor).

Uso (hay que exportar DATABASE_URL antes, p. ej. en PowerShell: $env:DATABASE_URL="postgresql://...");
el script no lee .env:
    py scripts/unlock_login.py <usuario>      # borra los fallos de ese usuario
    py scripts/unlock_login.py '*invalid*'    # cubo compartido de usuarios que no cumplen la regex
    py scripts/unlock_login.py --all [--yes]  # todos; pide confirmación salvo con --yes

Registra la acción en access_events ('Desbloqueo de login (CLI)') con el usuario del sistema
operativo. No se expone como endpoint HTTP a propósito.
"""
from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg  # noqa: E402

from api import database  # noqa: E402

INVALID_KEY = "*invalid*"
ACTION = "Desbloqueo de login (CLI)"


def unlock(target: str | None) -> int:
    """Borra los fallos y deja constancia en access_events en la misma transacción."""
    with database.connection() as conn:
        if target is None:
            deleted = conn.execute("DELETE FROM login_attempts").rowcount
        else:
            deleted = conn.execute("DELETE FROM login_attempts WHERE username = %s", (target,)).rowcount
        conn.execute(
            """
            INSERT INTO access_events (username, role, action, resource, result)
            VALUES (%s, 'Operador del servidor', %s, %s, 'Permitido')
            """,
            (getpass.getuser(), ACTION, target if target is not None else "*todos*"),
        )
    return deleted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Borra los fallos de login registrados en login_attempts.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("username", nargs="?", help="usuario a desbloquear")
    group.add_argument("--all", action="store_true", help="desbloquear a todos")
    parser.add_argument("--yes", action="store_true", help="no pedir confirmación con --all")
    args = parser.parse_args(argv)

    target = None if args.all else args.username.strip().lower()
    if target is not None and target != INVALID_KEY and not database.USERNAME_RE.fullmatch(target):
        print(
            f"Aviso: '{target}' no cumple la regex de usuarios válidos; sus fallos se cuentan bajo "
            f"'{INVALID_KEY}'. Si quieres desbloquear ese cubo, ejecuta: unlock_login.py '{INVALID_KEY}'",
            file=sys.stderr,
        )
    if args.all and not args.yes:
        if input("Esto borrará los fallos de login de TODOS los usuarios. ¿Continuar? [s/N] ").strip().lower() not in ("s", "si", "sí", "y", "yes"):
            print("Cancelado.")
            return 1
    try:
        deleted = unlock(target)
    except (RuntimeError, psycopg.Error) as error:
        print(f"Error: no se pudo desbloquear ({error}). ¿Está DATABASE_URL exportada y la base accesible?", file=sys.stderr)
        return 1
    print(f"Fallos de login eliminados: {deleted}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
