from __future__ import annotations

import json
import hashlib
import logging
import math
import os
import re
import threading
import time
import unicodedata
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Any, Literal
from urllib.parse import quote

import anyio
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect
from pydantic import BaseModel, Field, ValidationError, field_validator
from psycopg.types.json import Jsonb

from api import access_policy, database, demand_model, risk_model


IMPORTS_PATH = Path(__file__).resolve().parents[1] / "public" / "imports"
COMPLAINTS_PATH = IMPORTS_PATH / "DenunciasSINADA20192025_2944631782350634676.csv"
CASES_PATH = IMPORTS_PATH / "Expedientesresueltos20212025_2944571782350726004.csv"
RESOLUTIONS_PATH = IMPORTS_PATH / "Resolucionesdirectorales20182025_2944601782350740761.csv"
FACILITIES_PATH = IMPORTS_PATH / "CDCLyOPDHconInstalacionesFijas.csv"
FUEL_SALES_PATH = IMPORTS_PATH / "MNHL7-VentasCombustibles.xlsx"
DATE_FORMATS = ("%m/%d/%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%Y-%m")
MAX_AI_EVIDENCE_BYTES = 10 * 1024 * 1024
MAX_AI_RISK_EVIDENCE_FILES = 5
AI_EVIDENCE_MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}
LAG_DAYS = 28
VALIDATION_DAYS = 14
MIN_DAILY_POINTS = 60
LAG_MONTHS = 3

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    initialize_postgresql()
    yield


def _env_positive_int(name: str, default: int, max_value: int | None = None) -> int:
    """Entero positivo desde el entorno; inválido/<=0 -> default; por encima de `max_value` se acota al techo."""
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return default
    if value <= 0:
        return default
    return min(value, max_value) if max_value is not None else value


def _format_size_limit(max_bytes: int) -> str:
    """Límite legible: bytes bajo 1 KiB, KB enteros bajo 1 MiB y MB (coma decimal) desde 1 MiB."""
    if max_bytes < 1024:
        return f"{max_bytes} bytes"
    if max_bytes < 1024 * 1024:
        return f"{max_bytes // 1024} KB"
    megabytes = round(max_bytes / (1024 * 1024), 1)
    return f"{megabytes:g}".replace(".", ",") + " MB"


# Los topes de reportes se definen aquí (antes del middleware de límites) porque los límites globales
# del cuerpo deben quedar por encima de ellos.
MAX_REPORT_BYTES = _env_positive_int("MAX_REPORT_BYTES", 50 * 1024 * 1024, max_value=500 * 1024 * 1024)
REPORT_UPLOAD_TIMEOUT_SECONDS = _env_positive_int("REPORT_UPLOAD_TIMEOUT_SECONDS", 120, max_value=3600)

# Límites del cuerpo de las peticiones /api/* con cuerpo (POST/PUT/PATCH), por tipo de ruta. Se aplican
# ANTES de autenticar y de que FastAPI/Starlette procese el multipart (que vuelca a disco las partes de
# más de 1 MB sin límite propio) o parsee JSON. Los límites precisos de cada endpoint (413/408 de
# reportes, 10 MB por evidencia) siguen vigentes: estos topes solo cortan lo desproporcionado.
MULTIPART_OVERHEAD_BYTES = 2 * 1024 * 1024  # delimitadores, cabeceras de parte y campo de texto (<= 1 MB)
_requested_request_body_bytes = _env_positive_int("MAX_REQUEST_BODY_BYTES", 60 * 1024 * 1024, max_value=1024 * 1024 * 1024)
# Cuerpo crudo (solo RAW_BODY_PATHS). Estrictamente por encima de MAX_REPORT_BYTES: si no, el 413
# genérico taparía el mensaje preciso de reportes y un reporte válido sería rechazado.
MAX_REQUEST_BODY_BYTES = max(_requested_request_body_bytes, MAX_REPORT_BYTES + MULTIPART_OVERHEAD_BYTES)
# Cualquier otra ruta es JSON de modelos Pydantic pequeños (FastAPI lo bufferiza y parsea antes de
# autenticar, con una amplificación de memoria de decenas de veces), por eso el tope es bajo.
MAX_JSON_BODY_BYTES = _env_positive_int("MAX_JSON_BODY_BYTES", 1024 * 1024, max_value=16 * 1024 * 1024)
JSON_BODY_TIMEOUT_SECONDS = _env_positive_int("JSON_BODY_TIMEOUT_SECONDS", 30, max_value=600)
# Único endpoint que lee un cuerpo crudo (`request.stream()`); el resto son JSON o formularios.
RAW_BODY_PATHS = frozenset({"/api/generated-reports"})
# Rutas que reciben formularios con archivos. La clasificación es solo por ruta (no por Content-Type):
# así una ruta JSON no obtiene el tope de formularios declarándose multipart/urlencoded. Una prueba
# comprueba que toda ruta con `UploadFile` aparece aquí.
SINGLE_FILE_FORM_PATH_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"^/api/audits/[^/]+/documents$",
        r"^/api/detected-risks/[^/]+/documents$",
        r"^/api/compliance/followups/[^/]+/[^/]+/documents$",
        r"^/api/ai-governance/controls/[^/]+/evidence$",
    )
)
# Formularios de un solo archivo: MAX_AI_EVIDENCE_BYTES (10 MB) + sobrecarga.
MAX_FORM_BODY_BYTES = _env_positive_int(
    "MAX_FORM_BODY_BYTES", MAX_AI_EVIDENCE_BYTES + MULTIPART_OVERHEAD_BYTES, max_value=1024 * 1024 * 1024,
)
# Único endpoint multiarchivo (hasta MAX_AI_RISK_EVIDENCE_FILES de 10 MB c/u): su tope se deriva para
# no rechazar una solicitud válida que la interfaz sí permite (5 x 10 MB = 50 MB).
MULTI_FILE_FORM_PATHS = frozenset({"/api/ai-governance/risks"})
MAX_MULTI_FILE_FORM_BODY_BYTES = max(
    MAX_FORM_BODY_BYTES, MAX_AI_RISK_EVIDENCE_FILES * MAX_AI_EVIDENCE_BYTES + MULTIPART_OVERHEAD_BYTES,
)
_requested_body_timeout = _env_positive_int("REQUEST_BODY_TIMEOUT_SECONDS", 150, max_value=3600)
# Debe superar el plazo de reportes para que su propio 408 (con su mensaje) llegue primero.
REQUEST_BODY_TIMEOUT_SECONDS = max(_requested_body_timeout, REPORT_UPLOAD_TIMEOUT_SECONDS + 30)
if MAX_REQUEST_BODY_BYTES != _requested_request_body_bytes:
    logger.warning(
        "MAX_REQUEST_BODY_BYTES (%s) debe superar MAX_REPORT_BYTES; se usa %s.",
        _requested_request_body_bytes, MAX_REQUEST_BODY_BYTES,
    )
if REQUEST_BODY_TIMEOUT_SECONDS != _requested_body_timeout:
    logger.warning(
        "REQUEST_BODY_TIMEOUT_SECONDS (%s) debe superar REPORT_UPLOAD_TIMEOUT_SECONDS; se usa %s.",
        _requested_body_timeout, REQUEST_BODY_TIMEOUT_SECONDS,
    )
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})


class _RequestBodyLimitError(Exception):
    """Cuerpo por encima del límite o fuera de plazo; lo convierte en 413/408 el middleware."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class RequestBodyLimitMiddleware:
    """Middleware ASGI puro que acota tamaño y duración del cuerpo de las peticiones /api/*.

    Es ASGI puro (no `BaseHTTPMiddleware`) para envolver `receive` sin almacenar el cuerpo en
    memoria. Si el límite se supera, el `receive` envuelto lanza `_RequestBodyLimitError`: la
    excepción atraviesa el lector del multipart de Starlette (que cierra sus archivos temporales)
    o el lector manual de reportes, deja de leer el cuerpo y aquí se responde 413/408. Si algún
    manejador intermedio capturase la excepción y respondiera otra cosa, se descarta esa respuesta
    y se envía la 413/408, para que el resultado no dependa de cada endpoint.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    @staticmethod
    def _limits_for(path: str, content_type: str = "") -> tuple[int, float]:
        """Devuelve (tope de bytes, plazo en segundos) según la ruta.

        El tope grande depende de la ruta, no de lo que declare el cliente: una ruta JSON nunca
        obtiene más que MAX_JSON_BODY_BYTES. En las rutas de formulario el tope grande solo aplica
        a `multipart/form-data` (lo que envía la interfaz, con los archivos en disco); cualquier otro
        tipo, urlencoded incluido (que Starlette guarda entero en memoria), recibe el tope JSON.
        La ruta de reportes rechaza con 415 los tipos no admitidos.
        """
        is_multipart = content_type.split(";", 1)[0].strip().lower() == "multipart/form-data"
        if path in MULTI_FILE_FORM_PATHS:
            if is_multipart:
                return MAX_MULTI_FILE_FORM_BODY_BYTES, REQUEST_BODY_TIMEOUT_SECONDS
        elif any(pattern.match(path) for pattern in SINGLE_FILE_FORM_PATH_PATTERNS):
            if is_multipart:
                return MAX_FORM_BODY_BYTES, REQUEST_BODY_TIMEOUT_SECONDS
        elif path in RAW_BODY_PATHS:
            return MAX_REQUEST_BODY_BYTES, REQUEST_BODY_TIMEOUT_SECONDS
        return MAX_JSON_BODY_BYTES, JSON_BODY_TIMEOUT_SECONDS

    @staticmethod
    def _too_large(limit: int) -> _RequestBodyLimitError:
        return _RequestBodyLimitError(
            413, f"El cuerpo de la petición supera el tamaño máximo de {_format_size_limit(limit)}.",
        )

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] not in _BODY_METHODS
            or not scope["path"].startswith("/api/")
        ):
            await self.app(scope, receive, send)
            return

        # Se leen como lista y se rechazan las repetidas: `dict()` se quedaría con la última y Starlette
        # usa la primera, así que el middleware y la app podrían interpretar la petición de forma distinta.
        raw_headers = scope["headers"]
        content_types = [value for name, value in raw_headers if name == b"content-type"]
        lengths = [value for name, value in raw_headers if name == b"content-length"]
        if len(content_types) > 1 or len(lengths) > 1:
            await self._respond(send, _RequestBodyLimitError(
                400, "La petición no puede repetir las cabeceras Content-Type o Content-Length.",
            ))
            return
        content_type = content_types[0].decode("latin-1") if content_types else ""
        limit, timeout = self._limits_for(scope["path"], content_type)
        declared = lengths[0] if lengths else b""
        if declared.isdigit() and int(declared) > limit:
            await self._respond(send, self._too_large(limit))
            return
        transfer_encoding = b",".join(value.lower() for name, value in raw_headers if name == b"transfer-encoding")
        declares_body = (declared.isdigit() and int(declared) > 0) or b"chunked" in transfer_encoding

        received = 0
        deadline: float | None = None
        body_complete = False
        response_started = False
        failure: _RequestBodyLimitError | None = None

        async def limited_receive() -> dict[str, Any]:
            nonlocal received, deadline, body_complete, failure
            # Terminado el cuerpo, los `receive` posteriores (p. ej. escuchar la desconexión durante una
            # descarga larga) no se limitan.
            if body_complete:
                return await receive()
            if failure is not None:
                raise failure
            now = anyio.current_time()
            if deadline is None:
                deadline = now + timeout
            with anyio.move_on_after(max(deadline - now, 0)) as scope_timeout:
                message = await receive()
            if scope_timeout.cancel_called:
                failure = _RequestBodyLimitError(
                    408, f"La lectura del cuerpo superó el tiempo máximo de {timeout:g} segundos.",
                )
                raise failure
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    failure = self._too_large(limit)
                    raise failure
                if not message.get("more_body", False):
                    body_complete = True
            return message

        async def guarded_send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if failure is not None and not response_started:
                return  # la respuesta del endpoint se descarta; responde el middleware
            if message["type"] == "http.response.start":
                response_started = True
                # Si la app responde sin haber leído todo el cuerpo declarado (p. ej. 401 antes de leerlo),
                # el cliente podría seguir enviando bytes sin fin por la misma conexión: se cierra.
                if declares_body and not body_complete:
                    response_headers = list(message.get("headers", []))
                    if not any(name.lower() == b"connection" and b"close" in value.lower() for name, value in response_headers):
                        response_headers.append((b"connection", b"close"))
                    message = {**message, "headers": response_headers}
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except _RequestBodyLimitError as error:
            if response_started:
                raise
            await self._respond(send, error)
            return
        except Exception:
            if failure is None or response_started:
                raise
        if failure is not None and not response_started:
            await self._respond(send, failure)

    @staticmethod
    async def _respond(send: Any, error: _RequestBodyLimitError) -> None:
        body = json.dumps({"detail": error.detail}, ensure_ascii=False).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": error.status_code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                # Parte del cuerpo queda sin leer: la conexión no puede reutilizarse.
                (b"connection", b"close"),
            ],
        })
        await send({"type": "http.response.body", "body": body})


# Límites de formularios multipart de FastAPI/Starlette: `max_part_size` solo acota los campos de texto
# (cada formulario tiene como mucho uno: `category` o `risk` con el JSON del riesgo, de pocos KB) y se
# guardan en memoria, así que 10 campos x 256 KB acotan ese uso a ~2,5 MB. Los archivos NO tienen tope
# propio: el límite real de bytes es el middleware. La interfaz envía como mucho 5 archivos.
app = FastAPI(
    title="Gobernanza de datos sectoriales",
    lifespan=lifespan,
    form_limits={"max_files": 10, "max_fields": 10, "max_part_size": 256 * 1024},
)
database_initialized = threading.Event()
authentication_initialized = threading.Event()
AUTHENTICATION_PATHS = {
    "/api/auth/login",
    "/api/auth/session",
    "/api/auth/logout",
    "/api/access-events",
}
HEALTH_PATHS = {"/api/health/database", "/api/health/ready", "/api/health/auth"}


@app.middleware("http")
async def require_initialized_database(request: Request, call_next: Any) -> Response:
    path = request.url.path
    if path.startswith("/api/") and path not in HEALTH_PATHS:
        if not authentication_initialized.is_set():
            return JSONResponse(
                status_code=503,
                content={"detail": "La autenticación todavía se está preparando. Intenta de nuevo en unos minutos."},
            )
        if path not in AUTHENTICATION_PATHS and not database_initialized.is_set():
            return JSONResponse(
                status_code=503,
                content={"detail": "Los datos iniciales todavía se están preparando. Intenta de nuevo en unos minutos."},
            )
    return await call_next(request)


# Se registra después del middleware anterior, así que es el más externo: el cuerpo se acota antes
# de que cualquier otra capa (incluida `BaseHTTPMiddleware`) o el multipart lo lean.
app.add_middleware(RequestBodyLimitMiddleware)


class DemandForecastRequest(BaseModel):
    horizon_months: int = Field(default=1, ge=1, le=demand_model.MAX_FORECAST_HORIZON)


class RoadImpactRequest(BaseModel):
    phenomenon_class: str = Field(min_length=1, max_length=100, alias="phenomenonClass")
    phenomenon: str = Field(min_length=1, max_length=120)
    event: str = Field(min_length=1, max_length=160)
    department: str = Field(min_length=1, max_length=100)
    province: str | None = Field(default=None, max_length=100)
    road_code: str | None = Field(default=None, max_length=40, alias="roadCode")
    road_section: str | None = Field(default=None, max_length=160, alias="roadSection")
    date: str | None = None


def _load_demand_model_sources() -> tuple[
    Any,
    dict[str, int],
    str,
    dict[str, Any],
    dict[str, str],
]:
    monthly, quality, target_checksum = demand_model.load_monthly_demand(FUEL_SALES_PATH)
    external_features, feature_checksums, feature_errors = demand_model.load_demand_price_features(IMPORTS_PATH)
    imports_inventory = [path.name for path in IMPORTS_PATH.iterdir() if path.is_file()]
    checksum = demand_model.combined_source_checksum(
        target_checksum,
        feature_checksums,
        imports_inventory,
    )
    return monthly, quality, checksum, external_features, feature_errors


def initialize_postgresql() -> None:
    database_initialized.clear()
    authentication_initialized.clear()
    if not os.environ.get("DATABASE_URL", "").strip():
        logger.warning("PostgreSQL no está configurado; endpoints de datos y operación responderán con HTTP 503.")
        return

    def initialize_in_background() -> None:
        try:
            database.initialize_database(on_authentication_ready=authentication_initialized.set)
        except Exception:
            logger.exception("No se pudo inicializar PostgreSQL ni importar las fuentes sectoriales.")
        else:
            database_initialized.set()

    threading.Thread(
        target=initialize_in_background,
        name="postgresql-initialization",
        daemon=True,
    ).start()


def get_current_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Autenticación requerida.")
    try:
        user = database.lookup_session(authorization.removeprefix("Bearer ").strip())
    except Exception as error:
        logger.exception("No se pudo validar la sesión de usuario.")
        raise HTTPException(status_code=503, detail="No se pudo consultar la sesión.") from error
    if not user:
        raise HTTPException(status_code=401, detail="La sesión expiró o fue revocada.")
    return user


def _require_action(user: dict[str, Any], action: str) -> dict[str, Any]:
    if not access_policy.is_allowed(user, action):
        raise HTTPException(status_code=403, detail=access_policy.ACTION_RULES[action].message)
    return user


def _require_permission(user: dict[str, Any], permission: str, detail: str) -> None:
    if not access_policy.has_permission(user, permission):
        raise HTTPException(status_code=403, detail=detail)


def _require_any_permission(user: dict[str, Any], permissions: frozenset[str], detail: str) -> None:
    if not access_policy.has_any_permission(user, permissions):
        raise HTTPException(status_code=403, detail=detail)


def get_supervisor(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    return _require_action(user, "supervise")


def get_audit_manager(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    return _require_action(user, "audit.manage")


def get_detected_risk_manager(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    _require_permission(user, "riesgos", "Se requiere permiso de Riesgos.")
    return user


def get_compliance_manager(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    return _require_action(user, "compliance.manage")


def _require_compliance_read_access(user: dict[str, Any]) -> None:
    _require_permission(user, "cumplimiento", "No tienes permiso para consultar cumplimiento.")


def get_demand_model_analyst(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    return _require_action(user, "demand_model.train")


def get_dashboard_reader(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    _require_permission(user, "dashboard", "No tienes permiso para consultar el dashboard.")
    return user


def get_source_reader(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    # Los archivos originales solo se entregan con el permiso de Fuentes; los reportes y el
    # dashboard usan los datos ya estructurados en PostgreSQL (p. ej. /api/datasets/hydrocarbons).
    _require_permission(user, "fuentes", "No tienes permiso para consultar las fuentes de datos.")
    return user


def _record_demand_model_operation(
    operation: str,
    succeeded: bool,
    started_at: float,
    username: str,
) -> None:
    try:
        database.record_model_operation(
            operation,
            succeeded,
            (time.perf_counter() - started_at) * 1000,
            username,
        )
    except Exception:
        logger.exception("No se pudo persistir la métrica de operación del modelo.")


def _persist_forecast_prediction(
    *,
    run: dict[str, Any],
    forecast_id: str,
    generated_at: str | None = None,
    period: str,
    value: float,
    explanation: dict[str, Any],
    username: str,
) -> None:
    generated_at = generated_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    traceability = {
        "runId": run["runId"],
        "forecastId": forecast_id,
        "modelVersion": run["modelVersion"],
        "targetPeriod": period,
        "source": run["source"],
        "sourcePeriod": run["coverage"]["to"],
        "generatedAt": generated_at,
        "requestedBy": username,
        "unit": run["unit"],
    }
    database.save_demand_prediction(
        prediction_id=str(uuid.uuid4()),
        run_id=run["runId"],
        forecast_id=forecast_id,
        period=period,
        value=value,
        unit=run["unit"],
        traceability=traceability,
        explanation=explanation,
    )


def _append_access_event(
    *,
    username: str,
    role: str,
    action: str,
    resource: str,
    result: str,
) -> None:
    with database.connection() as conn:
        conn.execute(
            """
            INSERT INTO access_events (username, role, action, resource, result)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (username, role, action, resource, result),
        )


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=1024)


class NewUserRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")
    name: str = Field(min_length=1, max_length=200)
    role: Literal[
        "Gerente de Operaciones",
        "Analista de Datos",
        "Supervisor de Cumplimiento",
        "Ingeniero de Campo",
    ]
    password: str = Field(min_length=12, max_length=1024)


class ProfileUpdateRequest(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    current_password: str | None = Field(default=None, max_length=1024)
    new_password: str | None = Field(default=None, min_length=12, max_length=1024)


class UserUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    role: Literal[
        "Gerente de Operaciones",
        "Analista de Datos",
        "Supervisor de Cumplimiento",
        "Ingeniero de Campo",
    ] | None = None
    permissions: list[str] | None = None
    active: bool | None = None
    password: str | None = Field(default=None, min_length=12, max_length=1024)


# Acciones que el navegador puede registrar por sí mismo. Las demás (inicio/cierre de sesión,
# generación de reportes, consultas de fuentes, cambios de perfil...) solo las escribe el servidor,
# para que un usuario no pueda fabricar entradas que parezcan del sistema en el log de solo anexión.
# Debe coincidir con CLIENT_ACCESS_ACTIONS en src/app/AuthContext.tsx (un test lo verifica).
CLIENT_ACCESS_ACTIONS = (
    "Acceso a módulo",
    "Intento de generación de reporte",
    "Intento de vista previa de reporte",
    "Vista previa web de reporte",
)
ClientAccessAction = Literal[CLIENT_ACCESS_ACTIONS]  # type: ignore[valid-type]


# Controles C0/C1 y caracteres invisibles que pueden alterar cómo se muestra el texto:
# ancho cero y marcas de dirección (U+200B-200F), separadores de línea/párrafo (U+2028-2029),
# incrustaciones y anulaciones bidi (U+202A-202E), aislamientos bidi (U+2066-2069) y BOM (U+FEFF).
_CONTROL_CHARS = re.compile(r"[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2066-\u2069\ufeff]")


class AccessEventRequest(BaseModel):
    action: ClientAccessAction
    resource: str = Field(min_length=1, max_length=500)
    result: Literal["Permitido", "Denegado"] = "Permitido"

    @field_validator("resource")
    @classmethod
    def _clean_resource(cls, value: str) -> str:
        # Sin caracteres de control (saltos de línea, tabuladores...) ni invisibles (bidi, ancho
        # cero) para que nadie pueda forjar líneas falsas o texto engañoso en el log. El separador " · " del frontend es legítimo y se conserva.
        if _CONTROL_CHARS.search(value):
            raise ValueError("El recurso no puede contener caracteres de control.")
        value = value.strip()
        if not value:
            raise ValueError("El recurso no puede estar vacío.")
        return value


class RiskSimulationRequest(BaseModel):
    scenario_name: str = Field(min_length=3, max_length=120)
    delay_hours: float = Field(default=0, ge=0, le=168)
    incident_count: int = Field(default=0, ge=0, le=100)
    environmental_alert: bool = False


class AIGovernanceControlUpdate(BaseModel):
    status: Literal["no_evaluado", "en_revision", "conforme", "brecha"]
    evidence: str = Field(default="", max_length=5000)


class AIGovernanceRiskCreate(BaseModel):
    model_name: str = Field(min_length=2, max_length=160)
    category: str = Field(min_length=2, max_length=120)
    description: str = Field(min_length=10, max_length=2000)
    data_basis: Literal["observado", "sintetico", "conceptual"]
    evidence: str = Field(default="", max_length=5000)
    likelihood: int = Field(ge=1, le=5)
    impact: int = Field(ge=1, le=5)
    owner: str = Field(min_length=2, max_length=160)
    treatment: str = Field(min_length=5, max_length=3000)
    source_alert_id: str | None = Field(default=None, max_length=200)


class AIGovernanceRiskUpdate(BaseModel):
    status: Literal["identificado", "en_tratamiento", "aceptado", "cerrado"]
    treatment: str = Field(min_length=5, max_length=3000)


class AuditWorkflowUpdate(BaseModel):
    status: Literal["Pendiente", "Completada", "En curso", "Observada"]
    phase: Literal["Planificación", "Recopilación de evidencias", "Análisis", "Hallazgos y recomendaciones", "Revisión y cierre"]
    responsible: str = Field(default="", max_length=160)
    notes: str = Field(default="", max_length=5000)


class AuditRegistrationRequest(BaseModel):
    audit_ids: list[str] = Field(min_length=1, max_length=100)


class DetectedRiskWorkflowUpdate(BaseModel):
    status: Literal["Activo", "En análisis", "Mitigado", "Cerrado"]
    risk_level: Literal["Crítico", "Alto", "Medio", "Bajo"]
    phase: Literal["Identificación", "Análisis", "Plan de tratamiento", "Implementación", "Monitoreo y cierre"]
    responsible: str = Field(min_length=2, max_length=160)
    notes: str = Field(min_length=1, max_length=5000)


class ComplianceFollowupUpdate(BaseModel):
    status: Literal["Pendiente", "En curso", "Conforme", "Brecha", "Mitigado", "Cerrado"]
    phase: Literal["Evaluación", "Plan de acción", "Implementación", "Verificación", "Cierre"]
    responsible: str = Field(min_length=2, max_length=160)
    notes: str = Field(min_length=1, max_length=5000)
    risk_level: Literal["Crítico", "Alto", "Medio", "Bajo"] | None = None


class DetectedRiskRegistrationRequest(BaseModel):
    risk_ids: list[str] = Field(min_length=1, max_length=100)


class ComplianceRegistrationRequest(BaseModel):
    item_ids: list[str] = Field(min_length=1, max_length=100)


def _public_report(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "codigo": f"RPT-{row['seq']:03d}",
        "nombre": row["name"],
        "tipo": row["report_type"],
        "generado": row["created_at"].isoformat(),
        "estado": "Generado",
        "sizeBytes": row["size_bytes"],
        "fileName": row["file_name"],
        "path": row["file_name"],
        "periodo": row["period"],
        "usuario": row["username"],
    }


def _parse_date(value: str) -> date | None:
    for date_format in DATE_FORMATS:
        try:
            return datetime.strptime(value.strip(), date_format).date()
        except ValueError:
            continue
    return None


def _load_daily_counts(rows: list[dict[str, Any]]) -> tuple[date, list[int]]:
    counts: dict[date, int] = {}
    if rows and "FECHA DE REGISTRO" not in rows[0]:
        raise HTTPException(status_code=422, detail="El dataset de denuncias debe incluir FECHA DE REGISTRO.")
    for row in rows:
        registered = _parse_date(row.get("FECHA DE REGISTRO", ""))
        if registered is not None:
            counts[registered] = counts.get(registered, 0) + 1

    if not counts:
        raise HTTPException(status_code=422, detail="El dataset de denuncias no contiene fechas de registro válidas.")

    first_day = min(counts)
    last_day = max(counts)
    daily_counts = [
        counts.get(first_day + timedelta(days=offset), 0)
        for offset in range((last_day - first_day).days + 1)
    ]
    return first_day, daily_counts


def _normalize_header(value: str) -> str:
    normalized = unicodedata.normalize("NFD", value)
    without_accents = "".join(char for char in normalized if unicodedata.category(char) != "Mn")
    return " ".join(without_accents.strip().upper().split())


def _load_monthly_counts(
    rows: list[dict[str, Any]],
    source_name: str,
    date_column: str,
    value_column: str | None = None,
) -> tuple[date, list[float], int]:
    counts: dict[tuple[int, int], float] = {}
    headers = rows[0].keys() if rows else ()
    header_by_normalized_name = {
        _normalize_header(name): name for name in headers
    }
    actual_date_column = header_by_normalized_name.get(_normalize_header(date_column))
    actual_value_column = header_by_normalized_name.get(_normalize_header(value_column)) if value_column else None
    if actual_date_column is None:
        raise HTTPException(
            status_code=422,
            detail=f"El dataset {source_name} debe incluir la columna {date_column}.",
        )
    if value_column and actual_value_column is None:
        raise HTTPException(
            status_code=422,
            detail=f"El dataset {source_name} debe incluir la columna {value_column}.",
        )

    for row in rows:
        registered = _parse_date(row.get(actual_date_column, "") or "")
        if registered is not None:
            month_key = (registered.year, registered.month)
            if actual_value_column:
                try:
                    value = float(str(row.get(actual_value_column, "0")).replace(",", "").strip() or 0)
                except ValueError:
                    value = 0
            else:
                value = 1
            counts[month_key] = counts.get(month_key, 0) + value

    if not counts:
        raise HTTPException(status_code=422, detail=f"El dataset {source_name} no contiene fechas válidas.")

    first_year, first_month = min(counts)
    last_year, last_month = max(counts)
    first_day = date(first_year, first_month, 1)
    month_count = (last_year - first_year) * 12 + last_month - first_month + 1
    monthly_counts = [
        counts.get(
            (
                first_year + (first_month - 1 + offset) // 12,
                (first_month - 1 + offset) % 12 + 1,
            ),
            0,
        )
        for offset in range(month_count)
    ]
    return first_day, monthly_counts, len(rows)


def _monthly_features(history: list[float], target_month: date) -> list[float]:
    return [
        history[-1],
        history[-2],
        history[-3],
        sum(history[-3:]) / 3,
        target_month.month,
        float(len(history)),
    ]


def _month_at_offset(start_month: date, offset: int) -> date:
    month_index = start_month.year * 12 + start_month.month - 1 + offset
    return date(month_index // 12, month_index % 12 + 1, 1)


def _month_forecast(
    *,
    key: str,
    label: str,
    path: Path,
    rows: list[dict[str, Any]],
    date_column: str,
    value_column: str | None = None,
    unit: str = "registros",
) -> dict[str, Any]:
    first_month, monthly_counts, row_count = _load_monthly_counts(rows, path.name, date_column, value_column)
    if len(monthly_counts) < 8:
        return {
            "unavailable": {
                "key": key,
                "label": label,
                "source": path.name,
                "status": "insufficient_data",
                "records": row_count,
                "reason": (
                    f"Se necesitan al menos 8 meses consecutivos para pronosticar {label}; "
                    f"la fuente solo cubre {len(monthly_counts)} meses."
                ),
            }
        }

    features = [
        _monthly_features(
            [float(value) for value in monthly_counts[:month_index]],
            _month_at_offset(first_month, month_index),
        )
        for month_index in range(LAG_MONTHS, len(monthly_counts))
    ]
    targets = [float(value) for value in monthly_counts[LAG_MONTHS:]]
    validation_months = min(3, max(1, len(features) // 4))
    split_index = len(features) - validation_months
    if split_index < 4:
        return {
            "unavailable": {
                "key": key,
                "label": label,
                "source": path.name,
                "status": "insufficient_data",
                "records": row_count,
                "reason": f"No hay suficientes meses para entrenar y validar el pronóstico de {label}.",
            }
        }

    model = _make_model()
    model.fit(features[:split_index], targets[:split_index])
    validation_start = LAG_MONTHS + split_index
    validation_history = [float(value) for value in monthly_counts[:validation_start]]
    absolute_errors = []
    for month_index in range(validation_start, len(monthly_counts)):
        target_month = _month_at_offset(first_month, month_index)
        prediction = _predict(model, _monthly_features(validation_history, target_month))
        absolute_errors.append(abs(prediction - monthly_counts[month_index]))
        validation_history.append(prediction)

    final_model = _make_model()
    final_model.fit(features, targets)
    last_observed_month = _month_at_offset(first_month, len(monthly_counts) - 1)
    forecast_month = _month_at_offset(first_month, len(monthly_counts))
    forecast = _predict(
        final_model,
        _monthly_features([float(value) for value in monthly_counts], forecast_month),
    )
    warnings = []
    if len(monthly_counts) < 24:
        warnings.append(
            f"El historial cubre {len(monthly_counts)} meses; el pronóstico es experimental "
            "y no permite validar estacionalidad anual."
        )
    if last_observed_month < date.today().replace(day=1) - timedelta(days=35):
        warnings.append(
            f"El último dato es de {_month_label(last_observed_month.year, last_observed_month.month)}; "
            f"el resultado corresponde a {_month_label(forecast_month.year, forecast_month.month)}, "
            "no al periodo actual."
        )

    return {
        "key": key,
        "label": label,
        "source": path.name,
        "unit": unit,
        "coverage": {
            "months": len(monthly_counts),
            "rows": row_count,
            "from": first_month.isoformat(),
            "to": last_observed_month.isoformat(),
        },
        "history": [
            {
                "period": _month_label(
                    first_month.year + (first_month.month - 1 + index) // 12,
                    (first_month.month - 1 + index) % 12 + 1,
                ),
                "count": count,
            }
            for index, count in enumerate(monthly_counts)
        ],
        "forecast": {"period": _month_label(forecast_month.year, forecast_month.month), "count": round(forecast)},
        "validation": {
            "horizonMonths": len(absolute_errors),
            "maePerMonth": round(sum(absolute_errors) / len(absolute_errors), 2),
        },
        "warnings": warnings,
    }


def _features(history: list[float], target_date: date) -> list[float]:
    return [
        history[-1],
        history[-7],
        history[-14],
        history[-28],
        sum(history[-7:]) / 7,
        sum(history[-28:]) / 28,
        target_date.weekday(),
        target_date.month,
        target_date.day,
    ]


def _make_model() -> XGBRegressor:
    from xgboost import XGBRegressor

    return XGBRegressor(
        objective="reg:squarederror",
        n_estimators=120,
        max_depth=2,
        learning_rate=0.04,
        min_child_weight=3,
        subsample=0.85,
        colsample_bytree=0.9,
        reg_lambda=4,
        random_state=42,
        n_jobs=2,
        verbosity=0,
    )


def _month_label(year: int, month: int) -> str:
    spanish_months = (
        "enero", "febrero", "marzo", "abril", "mayo", "junio",
        "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
    )
    return f"{spanish_months[month - 1].capitalize()} {year}"


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def _predict(model: XGBRegressor, features: list[float]) -> float:
    return max(0.0, float(model.predict([features])[0]))


def build_forecast(
    datasets: dict[str, list[dict[str, Any]]] | None = None,
    source_name: str | None = None,
) -> dict[str, Any]:
    if datasets is None:
        try:
            stored = database.load_datasets()
            datasets = {key: value["rows"] for key, value in stored.items()}
            complaint_sources = stored.get("complaints", {}).get("sourceFiles", [])
            if complaint_sources:
                source_name = " + ".join(complaint_sources)
        except Exception as error:
            logger.exception("No se pudieron cargar los datasets para el pronóstico.")
            raise HTTPException(status_code=503, detail="No se pudieron cargar los datos para el pronóstico.") from error
    first_day, daily_counts = _load_daily_counts(datasets.get("complaints", []))
    if len(daily_counts) < MIN_DAILY_POINTS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Se necesitan al menos {MIN_DAILY_POINTS} días consecutivos de datos; "
                f"el CSV solo cubre {len(daily_counts)} días."
            ),
        )

    features = [
        _features([float(value) for value in daily_counts[:day_index]], first_day + timedelta(days=day_index))
        for day_index in range(LAG_DAYS, len(daily_counts))
    ]
    targets = [float(value) for value in daily_counts[LAG_DAYS:]]
    split_index = len(features) - VALIDATION_DAYS
    if split_index < 20:
        raise HTTPException(
            status_code=422,
            detail="No hay suficientes días para entrenar y validar el prototipo. Aporta más historial.",
        )

    validation_model = _make_model()
    validation_model.fit(features[:split_index], targets[:split_index])
    validation_start = LAG_DAYS + split_index
    validation_history = [float(value) for value in daily_counts[:validation_start]]
    absolute_errors = []
    for day_index in range(validation_start, len(daily_counts)):
        target_date = first_day + timedelta(days=day_index)
        prediction = _predict(validation_model, _features(validation_history, target_date))
        absolute_errors.append(abs(prediction - daily_counts[day_index]))
        validation_history.append(prediction)

    model = _make_model()
    model.fit(features, targets)

    last_day = first_day + timedelta(days=len(daily_counts) - 1)
    forecast_year, forecast_month = _next_month(last_day.year, last_day.month)
    forecast_history = [float(value) for value in daily_counts]
    forecast_day = date(forecast_year, forecast_month, 1)
    forecast_total = 0.0
    while forecast_day.month == forecast_month:
        prediction = _predict(model, _features(forecast_history, forecast_day))
        forecast_total += prediction
        forecast_history.append(prediction)
        forecast_day += timedelta(days=1)

    monthly_totals: dict[tuple[int, int], int] = {}
    for day_offset, count in enumerate(daily_counts):
        current_day = first_day + timedelta(days=day_offset)
        month_key = (current_day.year, current_day.month)
        monthly_totals[month_key] = monthly_totals.get(month_key, 0) + count

    warnings = []
    if len(monthly_totals) < 24:
        warnings.append(
            f"El historial cubre solo {len(monthly_totals)} meses; el pronóstico es experimental "
            "y no captura estacionalidad anual."
        )
    if last_day < date.today() - timedelta(days=35):
        warnings.append(
            f"El CSV termina el {last_day.isoformat()}; el resultado corresponde a "
            f"{_month_label(forecast_year, forecast_month)}, no al mes actual."
        )
    warnings.append("El error de validación usa los últimos 14 días y no representa una garantía de precisión.")

    result = {
        "model": "XGBoost",
        "target": "Denuncias SINADA por mes",
        "source": source_name or COMPLAINTS_PATH.name,
        "coverage": {
            "months": len(monthly_totals),
            "dailyPoints": len(daily_counts),
            "from": first_day.isoformat(),
            "to": last_day.isoformat(),
        },
        "history": [
            {"period": _month_label(year, month), "count": count}
            for (year, month), count in sorted(monthly_totals.items())
        ],
        "forecast": {
            "period": _month_label(forecast_year, forecast_month),
            "count": round(forecast_total),
        },
        "validation": {
            "horizonDays": len(absolute_errors),
            "maePerDay": round(sum(absolute_errors) / len(absolute_errors), 2),
        },
        "warnings": warnings,
    }
    return result


def build_predictions() -> dict[str, Any]:
    try:
        stored = database.load_datasets()
        datasets = {key: value["rows"] for key, value in stored.items()}
    except Exception as error:
        logger.exception("No se pudieron cargar los datasets para los pronósticos.")
        raise HTTPException(status_code=503, detail="No se pudieron cargar los datos para los pronósticos.") from error
    complaint_sources = stored.get("complaints", {}).get("sourceFiles", [])
    complaints_source = " + ".join(complaint_sources) if complaint_sources else COMPLAINTS_PATH.name
    complaints = build_forecast(datasets, complaints_source)
    predictions = [
        {
            "key": "complaints",
            "label": "Denuncias SINADA",
            "source": complaints["source"],
            "unit": "registros",
            "coverage": {
                "months": complaints["coverage"]["months"],
                "rows": sum(item["count"] for item in complaints["history"]),
                "from": complaints["coverage"]["from"],
                "to": complaints["coverage"]["to"],
            },
            "history": complaints["history"],
            "forecast": complaints["forecast"],
            "validation": {
                "horizonMonths": 0,
                "maePerMonth": None,
                "horizonDays": complaints["validation"]["horizonDays"],
                "maePerDay": complaints["validation"]["maePerDay"],
            },
            "warnings": complaints["warnings"],
        },
    ]
    unavailable = []
    for key, label, path, date_column in (
        ("cases", "Expedientes resueltos", CASES_PATH, "FECHA DE RESOLUCIÓN"),
        ("resolutions", "Resoluciones directorales", RESOLUTIONS_PATH, "FECHA RD"),
    ):
        result = _month_forecast(
            key=key,
            label=label,
            path=path,
            rows=datasets.get(key, []),
            date_column=date_column,
        )
        if "unavailable" in result:
            unavailable.append(result["unavailable"])
        else:
            predictions.append(result)

    operational_data = datasets.get("operationalData", {})
    liquid_fuels = operational_data.get("liquidFuels", {}) if isinstance(operational_data, dict) else {}
    fuel_sales_totals: dict[str, float] = {}
    for row in liquid_fuels.get("fuelSales", []):
        period = row.get("period")
        if isinstance(period, str):
            fuel_sales_totals[period] = fuel_sales_totals.get(period, 0) + float(row.get("gallons", 0))
    fuel_sales_rows = [
        {"period": period, "gallons": gallons}
        for period, gallons in sorted(fuel_sales_totals.items())
    ]
    fuel_forecast = _month_forecast(
        key="fuel-sales",
        label="Ventas de combustibles",
        path=FUEL_SALES_PATH,
        rows=fuel_sales_rows,
        date_column="period",
        value_column="gallons",
        unit="galones",
    )
    if "unavailable" in fuel_forecast:
        unavailable.append(fuel_forecast["unavailable"])
    else:
        predictions.append(fuel_forecast)

    facility_rows = datasets.get("facilities", [])
    facility_header = next(
        (key for key in (facility_rows[0].keys() if facility_rows else ()) if _normalize_header(key) == "NO"),
        None,
    )
    if facility_header is None:
        raise HTTPException(status_code=422, detail="El dataset de instalaciones no contiene la cabecera No.")
    facility_row_count = sum(
        1 for row in facility_rows if row.get(facility_header, "").strip().isdigit()
    )

    return {
        "model": "XGBoost",
        "status": "experimental",
        "predictions": predictions,
        "unavailable": [
            {
                "key": "inventory",
                "label": "Inventario de combustibles",
                "source": FACILITIES_PATH.name,
                "status": "insufficient_data",
                "records": facility_row_count,
                "reason": (
                    "El archivo contiene instalaciones, tanques y capacidad registrada histórica, "
                    "pero no existencias medidas a lo largo del tiempo."
                ),
            },
            {
                "key": "transport",
                "label": "Rutas, envíos y condiciones ambientales",
                "source": None,
                "status": "no_dataset",
                "reason": "Hay series de volumen de gas y combustibles, pero no registros de envíos individualizados, trazados de rutas, tiempos de traslado ni mediciones ambientales.",
            },
            *unavailable,
        ],
        "warnings": [
            "Las predicciones corresponden a los periodos posteriores a la última fecha observada de cada fuente; no son necesariamente predicciones para la fecha actual.",
            "Los conjuntos disponibles son cortos o están desactualizados; no usar estos resultados para decisiones operativas.",
        ],
        "lastUpdated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


@app.get("/api/health/database")
def get_database_health() -> dict[str, str]:
    try:
        with database.connection() as conn:
            conn.execute("SELECT 1")
    except Exception as error:
        logger.exception("La comprobación de conexión PostgreSQL falló.")
        raise HTTPException(status_code=503, detail="El servicio de datos no está disponible.") from error
    return {"status": "ok", "database": "postgresql"}


@app.get("/api/health/ready")
def get_application_readiness() -> dict[str, str]:
    if not database_initialized.is_set():
        raise HTTPException(status_code=503, detail="Los datos iniciales todavía se están preparando.")
    return {"status": "ready"}


@app.get("/api/health/auth")
def get_authentication_readiness() -> dict[str, str]:
    if not authentication_initialized.is_set():
        raise HTTPException(status_code=503, detail="El esquema y el usuario inicial todavía se están preparando.")
    return {"status": "ready"}


# Únicos datasets que consume el frontend desde /api/datasets (SectorDataContext y reportGenerator).
# Los demás (hydrocarbonData, operationalData, registryData, environmentalData, priceObservations)
# tienen su propio endpoint: hydrocarbonData exige `dashboard`, los importados exigen `fuentes` y
# operationalData (/api/datasets/operations) solo exige sesión, por decisión explícita, porque lo usan
# Dashboard y Riesgos. Ninguno debe salir por esta ruta.
PUBLIC_DATASET_KEYS = ("facilities", "complaints", "fuelDictionary", "cases", "resolutions")


@app.get("/api/datasets")
def get_datasets(_: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    try:
        datasets = database.load_datasets()
    except Exception as error:
        logger.exception("No se pudieron consultar los datasets de PostgreSQL.")
        raise HTTPException(status_code=503, detail="No se pudieron consultar los datasets.") from error
    return {key: datasets[key]["rows"] for key in PUBLIC_DATASET_KEYS if key in datasets}


@app.get("/api/datasets/hydrocarbons")
def get_hydrocarbon_datasets(_: dict[str, Any] = Depends(get_dashboard_reader)) -> dict[str, Any]:
    """Determinaciones y supervisiones/PAS mensuales ya extraídas de los Excel al importar.

    Alimenta la pestaña Hidrocarburos y la sección del mismo nombre del Dashboard Ejecutivo,
    por lo que exige el permiso `dashboard` y no el de Fuentes.
    """
    try:
        datasets = database.load_datasets()
        hydrocarbon_data = datasets.get("hydrocarbonData")
        if not hydrocarbon_data:
            raise HTTPException(status_code=404, detail="No hay datos de hidrocarburos importados.")
        return hydrocarbon_data["rows"]
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("No se pudieron consultar los datos de hidrocarburos.")
        raise HTTPException(status_code=503, detail="No se pudieron consultar los datos de hidrocarburos.") from error


@app.get("/api/datasets/operations")
def get_operational_datasets(_: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    try:
        datasets = database.load_datasets()
        operational_data = datasets.get("operationalData")
        if not operational_data:
            raise HTTPException(status_code=404, detail="No hay datos operativos sectoriales importados.")
        return operational_data["rows"]
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("No se pudieron consultar los datos operativos sectoriales.")
        raise HTTPException(status_code=503, detail="No se pudieron consultar los datos operativos sectoriales.") from error


@app.get("/api/datasets/imported")
def get_imported_datasets(_: dict[str, Any] = Depends(get_source_reader)) -> dict[str, Any]:
    try:
        datasets = database.load_imported_data()
        return {
            "registries": datasets.get("registryData"),
            "environmental": datasets.get("environmentalData"),
            "prices": datasets.get("priceObservations"),
        }
    except Exception as error:
        logger.exception("No se pudieron consultar los nuevos conjuntos de datos importados.")
        raise HTTPException(status_code=503, detail="No se pudieron consultar los conjuntos de datos importados.") from error


@app.get("/api/source-files")
def get_source_files(_: dict[str, Any] = Depends(get_source_reader)) -> list[dict[str, Any]]:
    try:
        return database.list_source_files()
    except Exception as error:
        logger.exception("No se pudo consultar el catálogo de fuentes en PostgreSQL.")
        raise HTTPException(status_code=503, detail="No se pudo consultar el catálogo de fuentes.") from error


@app.get("/api/source-files/{file_name}")
def download_source_file(
    file_name: str,
    user: dict[str, Any] = Depends(get_source_reader),
) -> Response:
    try:
        source = database.get_source_file(file_name)
        if not source:
            raise HTTPException(status_code=404, detail="No se encontró el archivo fuente solicitado.")
        _append_access_event(
            username=user["username"],
            role=user["role"],
            action="Consulta de fuente",
            resource=file_name,
            result="Permitido",
        )
        disposition = "inline" if source["fileType"] == "pdf" else "attachment"
        headers = {
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(source['fileName'])}",
            "Content-Length": str(source["sizeBytes"]),
            "X-Content-Type-Options": "nosniff",
        }
        return Response(
            content=source["content"],
            media_type=source["mediaType"],
            headers=headers,
        )
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("No se pudo entregar el archivo fuente desde PostgreSQL.")
        raise HTTPException(status_code=503, detail="No se pudo consultar el archivo fuente.") from error


@app.get("/api/source-files/{file_name}/preview")
def preview_source_file(
    file_name: str,
    sheet: str | None = Query(default=None, max_length=128),
    user: dict[str, Any] = Depends(get_source_reader),
) -> dict[str, Any]:
    try:
        preview = database.preview_source_file(file_name, sheet)
        if preview is None:
            raise HTTPException(status_code=404, detail="No se encontró el archivo fuente solicitado.")
        _append_access_event(
            username=user["username"],
            role=user["role"],
            action="Vista previa de fuente",
            resource=file_name,
            result="Permitido",
        )
        return preview
    except HTTPException:
        raise
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except Exception as error:
        logger.exception("No se pudo generar la vista previa de la fuente.")
        raise HTTPException(status_code=503, detail="No se pudo consultar la vista previa de la fuente.") from error


# Bloqueo por usuario con retraso progresivo (no se limita por IP: access_events no la guarda).
# Tras LOGIN_MAX_FAILED_ATTEMPTS fallos dentro de la ventana, cada intento posterior que falle
# alarga la espera: BASE * 2^(fallos - N), con tope LOGIN_LOCKOUT_MAX_SECONDS. Los intentos
# rechazados con 429 NO se registran (no prolongan la espera); el login correcto borra los fallos.
#
# Coherencia ventana/tope: la espera se calcula con los fallos que quedan DENTRO de la ventana, así
# que la ventana debe ser >= tope (se fuerza al cargar). Aun así, con los valores por defecto
# (N=5, base=30 s, ventana=tope=900 s) la espera máxima efectiva es ~480 s y no 900 s: para
# pasar de 480 s hacen falta 9 fallos dentro de 900 s, pero reintentando justo al vencer cada
# espera (30+60+120+240+480 = 930 s) el fallo más antiguo ya salió de la ventana. Con los valores por defecto el tope de 900 s
# no se alcanza en la práctica; para una espera máxima real de X s, sube base/umbral en consecuencia.
LOGIN_PURGE_BATCH = 200
LOGIN_PURGE_INTERVAL_SECONDS = 30  # como mucho una purga cada 30 s por proceso
LOGIN_LOCK_CLASSID = 0x4C4F4749  # espacio propio del lock por usuario; el lock fijo 684257139 usa la forma de 1 argumento
LOGIN_LOCK_BUSY_RETRY_AFTER = 1
LOGIN_INVALID_USERNAME_KEY = "*invalid*"  # no coincide con la regex de usuarios válidos
LOGIN_LEGACY_LOOKUP_MAX_LENGTH = 128
LOGIN_FAILED_DETAIL = "Usuario o contraseña incorrectos."


def _load_login_settings() -> tuple[int, int, int, int]:
    """(max_fallos, ventana_s, tope_s, base_s) desde el entorno, coherentes entre sí (ventana >= tope, base <= tope)."""
    max_attempts = _env_positive_int("LOGIN_MAX_FAILED_ATTEMPTS", 5, max_value=100)
    max_seconds = _env_positive_int("LOGIN_LOCKOUT_MAX_SECONDS", 900, max_value=86400)
    window = max(_env_positive_int("LOGIN_LOCKOUT_WINDOW_SECONDS", 15 * 60, max_value=86400), max_seconds)
    base = min(_env_positive_int("LOGIN_LOCKOUT_BASE_SECONDS", 30, max_value=3600), max_seconds)
    return max_attempts, window, max_seconds, base


(
    LOGIN_MAX_FAILED_ATTEMPTS,
    LOGIN_LOCKOUT_WINDOW_SECONDS,
    LOGIN_LOCKOUT_MAX_SECONDS,
    LOGIN_LOCKOUT_BASE_SECONDS,
) = _load_login_settings()
_login_last_purge = 0.0


def _login_attempt_key(username: str) -> str:
    """Clave bajo la que se cuentan/guardan los fallos; '*invalid*' si el texto no es un usuario válido."""
    return username if database.USERNAME_RE.fullmatch(username) else LOGIN_INVALID_USERNAME_KEY


def _login_lockout_seconds(failures: int) -> int:
    """Espera total exigida tras `failures` fallos recientes (0 si aún no se alcanza el umbral)."""
    if failures < LOGIN_MAX_FAILED_ATTEMPTS:
        return 0
    exponent = min(failures - LOGIN_MAX_FAILED_ATTEMPTS, 20)
    return min(LOGIN_LOCKOUT_BASE_SECONDS * (2 ** exponent), LOGIN_LOCKOUT_MAX_SECONDS)


def _login_retry_after(conn: Any, key: str) -> int | None:
    """Segundos que faltan para poder reintentar, o None si el login está permitido."""
    row = conn.execute(
        """
        SELECT COUNT(*)::int AS failures,
               COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - MAX(attempted_at))), 0)::float8 AS since_last
        FROM login_attempts
        WHERE username = %s AND attempted_at > clock_timestamp() - make_interval(secs => %s::float8)
        """,
        (key, LOGIN_LOCKOUT_WINDOW_SECONDS),
    ).fetchone()
    remaining = _login_lockout_seconds(row["failures"]) - row["since_last"]
    return max(1, math.ceil(remaining)) if remaining > 0 else None


def _purge_old_login_attempts() -> None:
    """Purga por lotes en una transacción propia y corta, fuera del lock y del PBKDF2.

    Mejor esfuerzo: un fallo aquí no debe impedir el login. SKIP LOCKED evita esperar a (o
    bloquear) filas que otra transacción esté tocando; `now()` permite usar el índice por fecha.
    """
    global _login_last_purge
    current = time.monotonic()
    if current - _login_last_purge < LOGIN_PURGE_INTERVAL_SECONDS:
        return
    _login_last_purge = current
    try:
        with database.connection() as conn:
            conn.execute(
                """
                DELETE FROM login_attempts WHERE id IN (
                    SELECT id FROM login_attempts
                    WHERE attempted_at < now() - make_interval(secs => %s::float8)
                    LIMIT %s FOR UPDATE SKIP LOCKED
                )
                """,
                (LOGIN_LOCKOUT_WINDOW_SECONDS, LOGIN_PURGE_BATCH),
            )
    except Exception:
        logger.warning("No se pudo purgar login_attempts.", exc_info=True)


@app.post("/api/auth/login")
def login(credentials: LoginRequest) -> dict[str, Any]:
    username = credentials.username.strip().lower()
    if not username:
        database.verify_password_dummy(credentials.password)
        raise HTTPException(status_code=401, detail=LOGIN_FAILED_DETAIL)
    key = _login_attempt_key(username)
    # Solo se guarda/registra texto de usuario que cumple la regex de altas; el resto, anónimo.
    safe_username = username if key != LOGIN_INVALID_USERNAME_KEY else "desconocido"
    # Usuarios que no cumplen la regex solo pueden existir por datos heredados. Se consulta la
    # tabla (parametrizada) si son cortos, para no dejarlos fuera para siempre; sus fallos se
    # cuentan en la clave compartida '*invalid*' y nunca se guarda su texto.
    do_lookup = key != LOGIN_INVALID_USERNAME_KEY or len(username) <= LOGIN_LEGACY_LOOKUP_MAX_LENGTH
    _purge_old_login_attempts()
    try:
        login_failed = False
        with database.connection() as conn:
            # Serializa comprobar+insertar por usuario: impide que N peticiones paralelas adivinen
            # más de N contraseñas. El PBKDF2 corre DENTRO del lock, así que intentos simultáneos de
            # la MISMA clave (y los de '*invalid*', que la comparten) se rechazan en vez de encolarse:
            # try-lock no bloqueante -> 429 inmediato sin registrar. Otros usuarios usan otro lock.
            # El lock (xact) se libera al terminar la transacción.
            locked = conn.execute(
                "SELECT pg_try_advisory_xact_lock(%s, hashtext(%s::text)) AS locked",
                (LOGIN_LOCK_CLASSID, "login:" + key),
            ).fetchone()
            if not locked["locked"]:
                raise HTTPException(
                    status_code=429,
                    detail="Demasiados intentos simultáneos. Inténtalo de nuevo en un momento.",
                    headers={"Retry-After": str(LOGIN_LOCK_BUSY_RETRY_AFTER)},
                )
            retry_after = _login_retry_after(conn, key)
            if retry_after is not None:
                raise HTTPException(
                    status_code=429,
                    detail="Demasiados intentos fallidos. Inténtalo de nuevo más tarde.",
                    headers={"Retry-After": str(retry_after)},
                )
            account = None
            if do_lookup:
                account = conn.execute(
                    "SELECT * FROM managed_users WHERE username = %s",
                    (username,),
                ).fetchone()
            if not account or not account["active"]:
                database.verify_password_dummy(credentials.password)
                password_ok = False
            else:
                password_ok = database.verify_password(credentials.password, account["password_hash"])
            if not password_ok:
                conn.execute(
                    "INSERT INTO login_attempts (username, attempted_at) VALUES (%s, clock_timestamp())",
                    (key,),
                )
                conn.execute(
                    """
                    INSERT INTO access_events (username, role, action, resource, result)
                    VALUES (%s, %s, 'Inicio de sesión', 'Autenticación', 'Denegado')
                    """,
                    (safe_username, account["role"] if account else "No autenticado"),
                )
                login_failed = True
            else:
                if key != LOGIN_INVALID_USERNAME_KEY:  # la clave compartida no se vacía por un solo usuario
                    conn.execute("DELETE FROM login_attempts WHERE username = %s", (key,))
                token = database.create_session(username, conn)
                conn.execute(
                    """
                    INSERT INTO access_events (username, role, action, resource, result)
                    VALUES (%s, %s, 'Inicio de sesión', 'Autenticación', 'Permitido')
                    """,
                    (username, account["role"]),
                )
        # El 401 se lanza FUERA del `with`: dentro, la excepción haría rollback y se perdería el fallo.
        if login_failed:
            raise HTTPException(status_code=401, detail=LOGIN_FAILED_DETAIL)
        return {"token": token, "user": database.public_user(account)}
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("No se pudo completar el inicio de sesión.")
        raise HTTPException(status_code=503, detail="No se pudo completar el inicio de sesión.") from error


@app.get("/api/auth/session")
def get_session(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    return {"user": database.public_user(user)}


@app.patch("/api/auth/profile")
def update_profile(
    request: ProfileUpdateRequest,
    authorization: str | None = Header(default=None),
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    username = user["username"]
    token = authorization.removeprefix("Bearer ").strip() if authorization else ""
    name = request.name.strip() if request.name is not None else None
    if request.name is None and request.new_password is None:
        raise HTTPException(status_code=422, detail="No se enviaron campos para actualizar.")
    if name is not None and not name:
        raise HTTPException(status_code=422, detail="El nombre no puede estar vacío.")
    password_changed = request.new_password is not None
    if password_changed and not request.current_password:
        raise HTTPException(status_code=422, detail="Debes indicar tu contraseña actual.")
    try:
        with database.connection() as conn:
            account = conn.execute(
                "SELECT password_hash FROM managed_users WHERE username = %s FOR UPDATE",
                (username,),
            ).fetchone()
            if not account:
                raise HTTPException(status_code=404, detail="No se encontró el usuario.")
            if password_changed:
                if not database.verify_password(request.current_password or "", account["password_hash"]):
                    raise HTTPException(status_code=400, detail="La contraseña actual no es correcta.")
                conn.execute(
                    "UPDATE managed_users SET password_hash = %s WHERE username = %s",
                    (database.hash_password(request.new_password or ""), username),
                )
                conn.execute(
                    "DELETE FROM auth_sessions WHERE username = %s AND token_hash <> %s",
                    (username, database.token_digest(token)),
                )
            if name is not None:
                conn.execute("UPDATE managed_users SET display_name = %s WHERE username = %s", (name, username))
            row = conn.execute("SELECT * FROM managed_users WHERE username = %s", (username,)).fetchone()
            conn.execute(
                """
                INSERT INTO access_events (username, role, action, resource, result)
                VALUES (%s, %s, %s, 'Perfil de usuario', 'Permitido')
                """,
                (username, user["role"], "Cambio de contraseña" if password_changed else "Actualización de perfil"),
            )
        return database.public_user(row)
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("No se pudo actualizar el perfil del usuario.")
        raise HTTPException(status_code=503, detail="No se pudo actualizar el perfil.") from error


@app.post("/api/auth/logout")
def logout(
    authorization: str | None = Header(default=None),
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, bool]:
    token = authorization.removeprefix("Bearer ").strip() if authorization else ""
    try:
        with database.connection() as conn:
            conn.execute("DELETE FROM auth_sessions WHERE token_hash = %s", (database.token_digest(token),))
            conn.execute(
                """
                INSERT INTO access_events (username, role, action, resource, result)
                VALUES (%s, %s, 'Cierre de sesión', 'Autenticación', 'Permitido')
                """,
                (user["username"], user["role"]),
            )
    except Exception as error:
        logger.exception("No se pudo cerrar la sesión en PostgreSQL.")
        raise HTTPException(status_code=503, detail="No se pudo cerrar la sesión.") from error
    return {"ok": True}


@app.get("/api/users")
def get_users(_: dict[str, Any] = Depends(get_supervisor)) -> list[dict[str, Any]]:
    try:
        with database.connection() as conn:
            rows = conn.execute("SELECT * FROM managed_users ORDER BY username").fetchall()
        return [database.public_user(row) for row in rows]
    except Exception as error:
        logger.exception("No se pudieron consultar los usuarios.")
        raise HTTPException(status_code=503, detail="No se pudieron consultar los usuarios.") from error


@app.post("/api/users", status_code=201)
def create_user(
    request: NewUserRequest,
    current_user: dict[str, Any] = Depends(get_supervisor),
) -> dict[str, Any]:
    username = request.username.strip().lower()
    try:
        with database.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO managed_users (username, display_name, password_hash, role, permissions)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (username) DO NOTHING
                RETURNING *
                """,
                (
                    username,
                    request.name.strip(),
                    database.hash_password(request.password),
                    request.role,
                    Jsonb(access_policy.PERMISSIONS_BY_ROLE[request.role]),
                ),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=409, detail="El usuario ya existe.")
            conn.execute(
                """
                INSERT INTO access_events (username, role, action, resource, result)
                VALUES (%s, %s, 'Creación de usuario', %s, 'Permitido')
                """,
                (current_user["username"], current_user["role"], username),
            )
        return database.public_user(row)
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("No se pudo crear el usuario.")
        raise HTTPException(status_code=503, detail="No se pudo crear el usuario.") from error


@app.patch("/api/users/{username}")
def update_user(
    username: str,
    request: UserUpdateRequest,
    current_user: dict[str, Any] = Depends(get_supervisor),
) -> dict[str, Any]:
    updates = request.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(status_code=422, detail="No se enviaron campos para actualizar.")
    if "name" in updates:
        updates["display_name"] = updates.pop("name").strip()
        if not updates["display_name"]:
            raise HTTPException(status_code=422, detail="El nombre no puede estar vacío.")
    password_changed = "password" in updates
    if password_changed:
        updates["password_hash"] = database.hash_password(updates.pop("password"))
    if "role" in updates and "permissions" not in updates:
        updates["permissions"] = access_policy.PERMISSIONS_BY_ROLE[updates["role"]]
    if "permissions" in updates:
        if not set(updates["permissions"]).issubset(access_policy.ALL_PERMISSIONS):
            raise HTTPException(status_code=422, detail="La lista contiene permisos desconocidos.")
        updates["permissions"] = list(dict.fromkeys(updates["permissions"]))
    if updates.get("role") == "Supervisor de Cumplimiento":
        updates["permissions"] = list(dict.fromkeys([*updates.get("permissions", []), "supervision"]))

    column_names = {"display_name": "display_name", "role": "role", "permissions": "permissions", "active": "active", "password_hash": "password_hash"}
    try:
        with database.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(684257139)")
            current = conn.execute(
                "SELECT role, permissions FROM managed_users WHERE username = %s FOR UPDATE",
                (username,),
            ).fetchone()
            if not current:
                raise HTTPException(status_code=404, detail="No se encontró el usuario.")
            if updates.get("role", current["role"]) == "Supervisor de Cumplimiento":
                permissions = updates.get("permissions", current["permissions"])
                updates["permissions"] = list(dict.fromkeys([*permissions, "supervision"]))
            fields = [(column_names[key], value) for key, value in updates.items()]
            assignments = ", ".join(f"{column} = %s" for column, _ in fields)
            values = [Jsonb(value) if column == "permissions" else value for column, value in fields]
            row = conn.execute(
                f"UPDATE managed_users SET {assignments} WHERE username = %s RETURNING *",
                (*values, username),
            ).fetchone()
            if not row["active"] or row["role"] != "Supervisor de Cumplimiento":
                active_supervisor = conn.execute(
                    """
                    SELECT 1 FROM managed_users
                    WHERE active AND role = 'Supervisor de Cumplimiento'
                        AND permissions @> '["supervision"]'::jsonb
                    LIMIT 1
                    """
                ).fetchone()
                if not active_supervisor:
                    raise HTTPException(status_code=409, detail="Debe permanecer al menos un supervisor activo.")
            if not row["active"] or (password_changed and username != current_user["username"]):
                conn.execute("DELETE FROM auth_sessions WHERE username = %s", (username,))
            if password_changed:
                # Un reseteo por supervisor debe levantar también el bloqueo de login de esa cuenta.
                conn.execute("DELETE FROM login_attempts WHERE username = %s", (row["username"],))
            conn.execute(
                """
                INSERT INTO access_events (username, role, action, resource, result)
                VALUES (%s, %s, %s, %s, 'Permitido')
                """,
                (current_user["username"], current_user["role"], "Cambio de contraseña" if password_changed else "Actualización de usuario", username),
            )
        return database.public_user(row)
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("No se pudo actualizar el usuario.")
        raise HTTPException(status_code=503, detail="No se pudo actualizar el usuario.") from error


@app.delete("/api/users/{username}")
def delete_user(
    username: str,
    current_user: dict[str, Any] = Depends(get_supervisor),
) -> dict[str, bool]:
    if username == current_user["username"]:
        raise HTTPException(status_code=409, detail="No puedes eliminar tu propia cuenta.")
    try:
        with database.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(684257139)")
            deleted = conn.execute(
                "DELETE FROM managed_users WHERE username = %s RETURNING username",
                (username,),
            ).fetchone()
            if not deleted:
                raise HTTPException(status_code=404, detail="No se encontró el usuario.")
            active_supervisor = conn.execute(
                """
                SELECT 1 FROM managed_users
                WHERE active AND role = 'Supervisor de Cumplimiento'
                    AND permissions @> '["supervision"]'::jsonb
                LIMIT 1
                """
            ).fetchone()
            if not active_supervisor:
                raise HTTPException(status_code=409, detail="Debe permanecer al menos un supervisor activo.")
            conn.execute(
                """
                INSERT INTO access_events (username, role, action, resource, result)
                VALUES (%s, %s, 'Eliminación de usuario', %s, 'Permitido')
                """,
                (current_user["username"], current_user["role"], username),
            )
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("No se pudo eliminar el usuario.")
        raise HTTPException(status_code=503, detail="No se pudo eliminar el usuario.") from error


@app.get("/api/access-events")
def get_access_events(user: dict[str, Any] = Depends(get_current_user)) -> list[dict[str, Any]]:
    try:
        with database.connection() as conn:
            if access_policy.is_allowed(user, "supervise"):
                rows = conn.execute(
                    """
                    SELECT occurred_at, username, role, action, resource, result
                    FROM access_events ORDER BY occurred_at DESC, id DESC LIMIT 200
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT occurred_at, username, role, action, resource, result
                    FROM access_events WHERE username = %s
                    ORDER BY occurred_at DESC, id DESC LIMIT 200
                    """,
                    (user["username"],),
                ).fetchall()
        return [
            {
                "timestamp": row["occurred_at"].isoformat(),
                "username": row["username"],
                "role": row["role"],
                "action": row["action"],
                "resource": row["resource"],
                "result": row["result"],
            }
            for row in rows
        ]
    except Exception as error:
        logger.exception("No se pudieron consultar los eventos de acceso.")
        raise HTTPException(status_code=503, detail="No se pudieron consultar los eventos de acceso.") from error


@app.post("/api/access-events", status_code=201)
def create_access_event(
    request: AccessEventRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, bool]:
    try:
        _append_access_event(
            username=user["username"],
            role=user["role"],
            action=request.action,
            resource=request.resource,
            result=request.result,
        )
    except Exception as error:
        logger.exception("No se pudo guardar el evento de acceso.")
        raise HTTPException(status_code=503, detail="No se pudo guardar el evento de acceso.") from error
    return {"ok": True}


def _require_audit_read_access(user: dict[str, Any]) -> None:
    _require_permission(user, "auditoria", "No tienes permiso para consultar auditorías.")


@app.get("/api/audits/workflow")
def get_audit_workflow(user: dict[str, Any] = Depends(get_current_user)) -> list[dict[str, Any]]:
    _require_audit_read_access(user)
    try:
        return database.list_audit_workflow()
    except Exception as error:
        logger.exception("No se pudo consultar el flujo de auditorías.")
        raise HTTPException(status_code=503, detail="No se pudo consultar el flujo de auditorías.") from error


@app.post("/api/audits/registrations")
def register_audits(
    request: AuditRegistrationRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> list[dict[str, Any]]:
    _require_audit_read_access(user)
    audit_ids = list(dict.fromkeys(audit_id.strip() for audit_id in request.audit_ids if audit_id.strip()))
    if not audit_ids or any(len(audit_id) > 80 for audit_id in audit_ids):
        raise HTTPException(status_code=422, detail="Los identificadores de auditoría no son válidos.")
    try:
        return database.register_audits(audit_ids)
    except Exception as error:
        logger.exception("No se pudieron consultar las fechas de registro de auditorías.")
        raise HTTPException(status_code=503, detail="No se pudieron consultar las fechas de registro de auditorías.") from error


@app.patch("/api/audits/{audit_id}/workflow")
def update_audit_workflow(
    audit_id: str,
    request: AuditWorkflowUpdate,
    user: dict[str, Any] = Depends(get_audit_manager),
) -> dict[str, Any]:
    responsible = request.responsible.strip()
    notes = request.notes.strip()
    if request.status != "Pendiente" and not responsible:
        raise HTTPException(status_code=422, detail="Asigna un responsable antes de iniciar o actualizar la auditoría.")
    if request.status != "Pendiente" and not notes:
        raise HTTPException(status_code=422, detail="Agrega una nota de seguimiento antes de guardar.")
    try:
        audit = database.update_audit_workflow(
            audit_id,
            request.status,
            request.phase,
            responsible,
            notes,
            user["username"],
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except Exception as error:
        logger.exception("No se pudo actualizar el flujo de auditoría %s.", audit_id)
        raise HTTPException(status_code=503, detail="No se pudo actualizar el flujo de auditoría.") from error
    if not audit:
        raise HTTPException(status_code=404, detail="No se encontró la auditoría solicitada.")
    return audit


@app.get("/api/audits/events")
def get_audit_events(
    audit_id: str | None = Query(default=None, max_length=80),
    user: dict[str, Any] = Depends(get_current_user),
) -> list[dict[str, Any]]:
    _require_audit_read_access(user)
    try:
        return database.list_audit_workflow_events(audit_id)
    except Exception as error:
        logger.exception("No se pudo consultar la línea de tiempo de auditorías.")
        raise HTTPException(status_code=503, detail="No se pudo consultar la línea de tiempo de auditorías.") from error


@app.get("/api/audits/{audit_id}/documents")
def get_audit_documents(
    audit_id: str,
    user: dict[str, Any] = Depends(get_current_user),
) -> list[dict[str, Any]]:
    _require_audit_read_access(user)
    try:
        if not any(item["audit_id"] == audit_id for item in database.list_audit_workflow()):
            raise HTTPException(status_code=404, detail="No se encontró la auditoría solicitada.")
        return database.list_audit_documents(audit_id)
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("No se pudieron consultar los documentos de auditoría %s.", audit_id)
        raise HTTPException(status_code=503, detail="No se pudieron consultar los documentos de auditoría.") from error


@app.post("/api/audits/{audit_id}/documents", status_code=201)
async def upload_audit_document(
    audit_id: str,
    file: UploadFile = File(...),
    category: Literal["Resoluciones", "Expedientes", "Otro documento relacionado"] = Form(...),
    user: dict[str, Any] = Depends(get_audit_manager),
) -> dict[str, Any]:
    original_name = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    media_type = AI_EVIDENCE_MEDIA_TYPES.get(Path(original_name).suffix.lower())
    if not original_name or len(original_name) > 255 or not media_type:
        await file.close()
        raise HTTPException(status_code=415, detail="Formato no admitido. Usa PDF, Word, Excel, CSV, TXT, PNG o JPG.")
    content = await file.read(MAX_AI_EVIDENCE_BYTES + 1)
    await file.close()
    if not content:
        raise HTTPException(status_code=422, detail="El archivo está vacío.")
    if len(content) > MAX_AI_EVIDENCE_BYTES:
        raise HTTPException(status_code=413, detail="El tamaño máximo por documento es 10 MB.")
    try:
        document = database.save_audit_document(
            document_id=str(uuid.uuid4()),
            audit_id=audit_id,
            category=category,
            file_name=original_name,
            media_type=media_type,
            content=content,
            checksum=hashlib.sha256(content).hexdigest(),
            username=user["username"],
        )
    except Exception as error:
        logger.exception("No se pudo adjuntar un documento a la auditoría %s.", audit_id)
        raise HTTPException(status_code=503, detail="No se pudo guardar el documento de auditoría.") from error
    if not document:
        raise HTTPException(status_code=404, detail="No se encontró la auditoría solicitada.")
    return document


@app.get("/api/audits/documents/{document_id}/download")
def download_audit_document(
    document_id: str,
    user: dict[str, Any] = Depends(get_current_user),
) -> Response:
    _require_audit_read_access(user)
    try:
        document = database.get_audit_document(document_id)
    except Exception as error:
        logger.exception("No se pudo leer el documento de auditoría %s.", document_id)
        raise HTTPException(status_code=503, detail="No se pudo consultar el documento de auditoría.") from error
    if not document:
        raise HTTPException(status_code=404, detail="No se encontró el documento solicitado.")
    headers = {
        "Content-Disposition": f"attachment; filename=\"audit-document\"; filename*=UTF-8''{quote(document['file_name'])}",
        "Content-Length": str(document["size_bytes"]),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }
    return Response(content=document["content"], media_type=document["media_type"], headers=headers)


@app.delete("/api/audits/documents/{document_id}", status_code=204)
def delete_audit_document(
    document_id: str,
    user: dict[str, Any] = Depends(get_audit_manager),
) -> Response:
    try:
        document = database.delete_audit_document(document_id, user["username"])
    except Exception as error:
        logger.exception("No se pudo eliminar el documento de auditoría %s.", document_id)
        raise HTTPException(status_code=503, detail="No se pudo eliminar el documento de auditoría.") from error
    if not document:
        raise HTTPException(status_code=404, detail="No se encontró el documento solicitado.")
    return Response(status_code=204)


def _require_risk_read_access(user: dict[str, Any]) -> None:
    _require_permission(user, "riesgos", "No tienes permiso para consultar riesgos.")


@app.get("/api/detected-risks/workflow")
def get_detected_risk_workflow(user: dict[str, Any] = Depends(get_current_user)) -> list[dict[str, Any]]:
    _require_risk_read_access(user)
    try:
        return database.list_detected_risk_workflows()
    except Exception as error:
        logger.exception("No se pudo consultar el flujo de riesgos detectados.")
        raise HTTPException(status_code=503, detail="No se pudo consultar el seguimiento de riesgos.") from error


@app.post("/api/detected-risks/registrations")
def register_detected_risks(
    request: DetectedRiskRegistrationRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> list[dict[str, Any]]:
    _require_risk_read_access(user)
    risk_ids = list(dict.fromkeys(risk_id.strip() for risk_id in request.risk_ids if risk_id.strip()))
    if not risk_ids or any(len(risk_id) > 120 for risk_id in risk_ids):
        raise HTTPException(status_code=422, detail="Los identificadores de riesgos no son válidos.")
    try:
        return database.register_detected_risks(risk_ids)
    except Exception as error:
        logger.exception("No se pudieron registrar las fechas de carga de riesgos detectados.")
        raise HTTPException(status_code=503, detail="No se pudieron consultar las fechas de registro de riesgos.") from error


@app.patch("/api/detected-risks/{risk_id}/workflow")
def update_detected_risk_workflow(
    risk_id: str,
    request: DetectedRiskWorkflowUpdate,
    user: dict[str, Any] = Depends(get_detected_risk_manager),
) -> dict[str, Any]:
    responsible = request.responsible.strip()
    notes = request.notes.strip()
    if len(risk_id) > 120:
        raise HTTPException(status_code=422, detail="El identificador del riesgo no es válido.")
    if not responsible:
        raise HTTPException(status_code=422, detail="Asigna un responsable para guardar el seguimiento.")
    if not notes:
        raise HTTPException(status_code=422, detail="Agrega una nota antes de guardar el seguimiento.")
    try:
        return database.update_detected_risk_workflow(
            risk_id, request.status, request.risk_level, request.phase, responsible, notes, user["username"]
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except Exception as error:
        logger.exception("No se pudo actualizar el seguimiento del riesgo %s.", risk_id)
        raise HTTPException(status_code=503, detail="No se pudo actualizar el seguimiento del riesgo.") from error


@app.get("/api/detected-risks/assignees")
def get_detected_risk_assignees(user: dict[str, Any] = Depends(get_current_user)) -> list[dict[str, Any]]:
    _require_risk_read_access(user)
    try:
        return database.list_detected_risk_assignees()
    except Exception as error:
        logger.exception("No se pudo consultar los responsables de riesgos.")
        raise HTTPException(status_code=503, detail="No se pudo consultar los responsables de riesgos.") from error


ASSIGNABLE_PERMISSIONS = {"riesgos", "cumplimiento", "auditoria"}


@app.get("/api/assignees")
def get_assignees(permission: str, user: dict[str, Any] = Depends(get_current_user)) -> list[dict[str, Any]]:
    if permission not in ASSIGNABLE_PERMISSIONS:
        raise HTTPException(status_code=400, detail="Permiso de responsables no válido.")
    _require_permission(user, permission, "No tienes permiso para consultar estos responsables.")
    try:
        return database.list_assignees_with_permission(permission)
    except Exception as error:
        logger.exception("No se pudo consultar los responsables.")
        raise HTTPException(status_code=503, detail="No se pudo consultar los responsables.") from error


@app.get("/api/detected-risks/events")
def get_detected_risk_events(
    risk_id: str = Query(min_length=1, max_length=120),
    user: dict[str, Any] = Depends(get_current_user),
) -> list[dict[str, Any]]:
    _require_risk_read_access(user)
    try:
        return database.list_detected_risk_workflow_events(risk_id)
    except Exception as error:
        logger.exception("No se pudo consultar la línea de tiempo del riesgo %s.", risk_id)
        raise HTTPException(status_code=503, detail="No se pudo consultar la línea de tiempo del riesgo.") from error


@app.get("/api/detected-risks/{risk_id}/road-evaluation")
def get_detected_risk_road_evaluation(
    risk_id: str,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any] | None:
    _require_risk_read_access(user)
    if len(risk_id) > 120:
        raise HTTPException(status_code=422, detail="El identificador del riesgo no es válido.")
    try:
        return database.get_detected_risk_road_evaluation(risk_id)
    except Exception as error:
        logger.exception("No se pudo consultar la evaluación vial del riesgo %s.", risk_id)
        raise HTTPException(status_code=503, detail="No se pudo consultar la evaluación vial guardada.") from error


@app.get("/api/detected-risks/{risk_id}/road-evaluations")
def list_detected_risk_road_evaluations(
    risk_id: str,
    limit: int = Query(default=20, ge=1, le=100),
    user: dict[str, Any] = Depends(get_current_user),
) -> list[dict[str, Any]]:
    _require_risk_read_access(user)
    if len(risk_id) > 120:
        raise HTTPException(status_code=422, detail="El identificador del riesgo no es válido.")
    try:
        return database.list_detected_risk_road_evaluations(risk_id, limit)
    except Exception as error:
        logger.exception("No se pudo consultar el historial de evaluaciones viales del riesgo %s.", risk_id)
        raise HTTPException(status_code=503, detail="No se pudo consultar el historial de evaluaciones viales.") from error


class RoadEvaluationReviewRequest(BaseModel):
    decision: Literal["validada", "rechazada"]
    comment: str = Field(default="", max_length=2000)


@app.post("/api/detected-risks/road-evaluations/{evaluation_id}/review")
def review_detected_risk_road_evaluation(
    evaluation_id: int,
    request: RoadEvaluationReviewRequest,
    user: dict[str, Any] = Depends(get_supervisor),
) -> dict[str, Any]:
    comment = request.comment.strip()
    if request.decision == "rechazada" and not comment:
        raise HTTPException(status_code=422, detail="Indica el motivo del rechazo de la evaluación.")
    try:
        evaluation = database.review_detected_risk_road_evaluation(
            evaluation_id, request.decision, comment, user["username"],
        )
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except Exception as error:
        logger.exception("No se pudo registrar la revisión de la evaluación vial %s.", evaluation_id)
        raise HTTPException(status_code=503, detail="No se pudo registrar la revisión de la evaluación vial.") from error
    if not evaluation:
        raise HTTPException(status_code=404, detail="No se encontró la evaluación vial solicitada.")
    return evaluation


@app.post("/api/detected-risks/{risk_id}/road-evaluation")
def evaluate_detected_risk_road_impact(
    risk_id: str,
    request: RoadImpactRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    _require_risk_read_access(user)
    if len(risk_id) > 120:
        raise HTTPException(status_code=422, detail="El identificador del riesgo no es válido.")
    try:
        prediction = risk_model.predict_road_state(IMPORTS_PATH, request.model_dump(by_alias=True))
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail="No se encontró el CSV MTC requerido en imports.") from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except Exception as error:
        logger.exception("No se pudo evaluar el impacto vial con XGBoost.")
        raise HTTPException(status_code=503, detail="No se pudo evaluar el impacto vial con XGBoost.") from error

    try:
        return database.save_detected_risk_road_evaluation(
            risk_id,
            request.model_dump(by_alias=True, exclude_none=True),
            prediction,
            user["username"],
        )
    except Exception as error:
        logger.exception("No se pudo guardar la evaluación vial del riesgo %s.", risk_id)
        raise HTTPException(status_code=503, detail="La evaluación se calculó, pero no se pudo guardar.") from error


@app.get("/api/detected-risks/{risk_id}/documents")
def get_detected_risk_documents(
    risk_id: str,
    user: dict[str, Any] = Depends(get_current_user),
) -> list[dict[str, Any]]:
    _require_risk_read_access(user)
    try:
        return database.list_detected_risk_documents(risk_id)
    except Exception as error:
        logger.exception("No se pudieron consultar documentos del riesgo %s.", risk_id)
        raise HTTPException(status_code=503, detail="No se pudieron consultar los documentos del riesgo.") from error


@app.post("/api/detected-risks/{risk_id}/documents", status_code=201)
async def upload_detected_risk_document(
    risk_id: str,
    file: UploadFile = File(...),
    user: dict[str, Any] = Depends(get_detected_risk_manager),
) -> dict[str, Any]:
    original_name = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    media_type = AI_EVIDENCE_MEDIA_TYPES.get(Path(original_name).suffix.lower())
    if len(risk_id) > 120 or not original_name or len(original_name) > 255 or not media_type:
        await file.close()
        raise HTTPException(status_code=415, detail="Formato o identificador no admitido. Usa PDF, Word, Excel, CSV, TXT, PNG o JPG.")
    content = await file.read(MAX_AI_EVIDENCE_BYTES + 1)
    await file.close()
    if not content:
        raise HTTPException(status_code=422, detail="El archivo está vacío.")
    if len(content) > MAX_AI_EVIDENCE_BYTES:
        raise HTTPException(status_code=413, detail="El tamaño máximo por documento es 10 MB.")
    try:
        return database.save_detected_risk_document(
            document_id=str(uuid.uuid4()),
            risk_id=risk_id,
            file_name=original_name,
            media_type=media_type,
            content=content,
            checksum=hashlib.sha256(content).hexdigest(),
            username=user["username"],
        )
    except Exception as error:
        logger.exception("No se pudo adjuntar un documento al riesgo %s.", risk_id)
        raise HTTPException(status_code=503, detail="No se pudo guardar el documento del riesgo.") from error


@app.get("/api/detected-risks/documents/{document_id}/download")
def download_detected_risk_document(
    document_id: str,
    user: dict[str, Any] = Depends(get_current_user),
) -> Response:
    _require_risk_read_access(user)
    try:
        document = database.get_detected_risk_document(document_id)
    except Exception as error:
        logger.exception("No se pudo leer el documento de riesgo %s.", document_id)
        raise HTTPException(status_code=503, detail="No se pudo consultar el documento del riesgo.") from error
    if not document:
        raise HTTPException(status_code=404, detail="No se encontró el documento solicitado.")
    headers = {
        "Content-Disposition": f"attachment; filename=\"risk-document\"; filename*=UTF-8''{quote(document['file_name'])}",
        "Content-Length": str(document["size_bytes"]),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }
    return Response(content=document["content"], media_type=document["media_type"], headers=headers)


@app.delete("/api/detected-risks/documents/{document_id}", status_code=204)
def delete_detected_risk_document(
    document_id: str,
    user: dict[str, Any] = Depends(get_detected_risk_manager),
) -> Response:
    try:
        document = database.delete_detected_risk_document(document_id, user["username"])
    except Exception as error:
        logger.exception("No se pudo eliminar el documento del riesgo %s.", document_id)
        raise HTTPException(status_code=503, detail="No se pudo eliminar el documento del riesgo.") from error
    if not document:
        raise HTTPException(status_code=404, detail="No se encontró el documento solicitado.")
    return Response(status_code=204)


def _classify_route_simulation(request: RiskSimulationRequest) -> dict[str, Any]:
    delay_points = 35 if request.delay_hours > 8 else 25 if request.delay_hours > 4 else 15 if request.delay_hours > 2 else 5 if request.delay_hours > 0 else 0
    incident_points = min(request.incident_count * 15, 30)
    environmental_points = 35 if request.environmental_alert else 0
    score = min(delay_points + incident_points + environmental_points, 100)
    risk_level = "Crítico" if score >= 75 else "Alto" if score >= 50 else "Medio" if score >= 25 else "Bajo"
    factors = [
        {"name": "Retraso simulado", "observation": f"{request.delay_hours:g} horas", "points": delay_points},
        {"name": "Incidentes reportados", "observation": str(request.incident_count), "points": incident_points},
        {"name": "Alerta ambiental", "observation": "Sí" if request.environmental_alert else "No", "points": environmental_points},
    ]
    return {"score": score, "riskLevel": risk_level, "factors": factors}


@app.get("/api/ai-governance/controls")
def get_ai_governance_controls(
    scope: Literal["todos", "demanda", "vial"] = Query(default="todos"),
    user: dict[str, Any] = Depends(get_current_user),
) -> list[dict[str, Any]]:
    _require_any_permission(user, frozenset({"cumplimiento", "dashboard", "riesgos"}), "No tienes permiso para consultar los controles de gobernanza de IA.")
    try:
        return database.list_ai_governance_controls(scope)
    except Exception as error:
        logger.exception("No se pudieron consultar los controles de gobernanza de IA.")
        raise HTTPException(status_code=503, detail="No se pudieron consultar los controles.") from error


@app.patch("/api/ai-governance/controls/{control_id}")
def update_ai_governance_control(
    control_id: str,
    request: AIGovernanceControlUpdate,
    user: dict[str, Any] = Depends(get_supervisor),
) -> dict[str, Any]:
    evidence = request.evidence.strip()
    if request.status == "conforme" and not evidence:
        raise HTTPException(status_code=422, detail="Registra evidencia antes de marcar un control como conforme.")
    try:
        control = database.update_ai_governance_control(
            control_id, request.status, evidence, user["username"]
        )
    except Exception as error:
        logger.exception("No se pudo guardar la evaluación del control de gobernanza %s.", control_id)
        raise HTTPException(status_code=503, detail="No se pudo guardar la evaluación del control.") from error
    if not control:
        raise HTTPException(status_code=404, detail="No se encontró el control de gobernanza solicitado.")
    return control


def _validate_compliance_item(item_type: str, item_id: str) -> None:
    expected_prefix = "NORM-" if item_type == "normativa" else "RRG-"
    if len(item_id) > 120 or not item_id.startswith(expected_prefix):
        raise HTTPException(status_code=422, detail="El identificador del elemento de cumplimiento no es válido.")


@app.post("/api/compliance/registrations")
def register_compliance_items(
    request: ComplianceRegistrationRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> list[dict[str, Any]]:
    _require_compliance_read_access(user)
    item_ids = list(dict.fromkeys(item_id.strip() for item_id in request.item_ids if item_id.strip()))
    if not item_ids or any(len(item_id) > 120 or not item_id.startswith(("NORM-", "RRG-")) for item_id in item_ids):
        raise HTTPException(status_code=422, detail="Los identificadores de cumplimiento no son válidos.")
    try:
        return database.register_compliance_items(item_ids)
    except Exception as error:
        logger.exception("No se pudieron registrar las fechas de cumplimiento.")
        raise HTTPException(status_code=503, detail="No se pudieron consultar las fechas de registro de cumplimiento.") from error


@app.get("/api/compliance/followups")
def get_compliance_followups(user: dict[str, Any] = Depends(get_current_user)) -> list[dict[str, Any]]:
    _require_compliance_read_access(user)
    try:
        return database.list_compliance_followups()
    except Exception as error:
        logger.exception("No se pudieron consultar los seguimientos de cumplimiento.")
        raise HTTPException(status_code=503, detail="No se pudieron consultar los seguimientos de cumplimiento.") from error


@app.patch("/api/compliance/followups/{item_type}/{item_id}")
def update_compliance_followup(
    item_type: Literal["normativa", "riesgo"],
    item_id: str,
    request: ComplianceFollowupUpdate,
    user: dict[str, Any] = Depends(get_compliance_manager),
) -> dict[str, Any]:
    _validate_compliance_item(item_type, item_id)
    responsible = request.responsible.strip()
    notes = request.notes.strip()
    if not responsible:
        raise HTTPException(status_code=422, detail="Asigna un responsable antes de guardar el seguimiento.")
    if not notes:
        raise HTTPException(status_code=422, detail="Agrega una nota antes de guardar el seguimiento.")
    allowed_statuses = (
        {"Pendiente", "En curso", "Brecha", "Conforme"}
        if item_type == "normativa"
        else {"Pendiente", "En curso", "Mitigado", "Cerrado"}
    )
    if request.status not in allowed_statuses:
        raise HTTPException(status_code=422, detail=f"El estado {request.status} no aplica a este tipo de seguimiento.")
    if request.status == "Conforme" and request.phase not in {"Verificación", "Cierre"}:
        raise HTTPException(status_code=422, detail="Una normativa Conforme debe estar en fase Verificación o Cierre.")
    if request.status == "Cerrado" and request.phase != "Cierre":
        raise HTTPException(status_code=422, detail="Un riesgo Cerrado debe estar en fase Cierre.")
    if item_type == "normativa" and request.risk_level:
        raise HTTPException(status_code=422, detail="El nivel de riesgo solo aplica a riesgos regulatorios.")
    try:
        return database.update_compliance_followup(
            item_id, item_type, request.status, request.phase, responsible, notes, user["username"],
            request.risk_level,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except Exception as error:
        logger.exception("No se pudo actualizar el seguimiento de cumplimiento %s.", item_id)
        raise HTTPException(status_code=503, detail="No se pudo actualizar el seguimiento de cumplimiento.") from error


@app.get("/api/compliance/followups/{item_type}/{item_id}/events")
def get_compliance_followup_events(
    item_type: Literal["normativa", "riesgo"],
    item_id: str,
    user: dict[str, Any] = Depends(get_current_user),
) -> list[dict[str, Any]]:
    _require_compliance_read_access(user)
    _validate_compliance_item(item_type, item_id)
    try:
        return database.list_compliance_followup_events(item_id)
    except Exception as error:
        logger.exception("No se pudo consultar el historial de cumplimiento %s.", item_id)
        raise HTTPException(status_code=503, detail="No se pudo consultar el historial del seguimiento.") from error


@app.get("/api/compliance/followups/{item_type}/{item_id}/documents")
def get_compliance_followup_documents(
    item_type: Literal["normativa", "riesgo"],
    item_id: str,
    user: dict[str, Any] = Depends(get_current_user),
) -> list[dict[str, Any]]:
    _require_compliance_read_access(user)
    _validate_compliance_item(item_type, item_id)
    try:
        return database.list_compliance_followup_documents(item_id)
    except Exception as error:
        logger.exception("No se pudieron consultar documentos de cumplimiento %s.", item_id)
        raise HTTPException(status_code=503, detail="No se pudieron consultar los documentos del seguimiento.") from error


@app.post("/api/compliance/followups/{item_type}/{item_id}/documents", status_code=201)
async def upload_compliance_followup_document(
    item_type: Literal["normativa", "riesgo"],
    item_id: str,
    file: UploadFile = File(...),
    user: dict[str, Any] = Depends(get_compliance_manager),
) -> dict[str, Any]:
    _validate_compliance_item(item_type, item_id)
    original_name = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    media_type = AI_EVIDENCE_MEDIA_TYPES.get(Path(original_name).suffix.lower())
    if not original_name or len(original_name) > 255 or not media_type:
        await file.close()
        raise HTTPException(status_code=415, detail="Formato no admitido. Usa PDF, Word, Excel, CSV, TXT, PNG o JPG.")
    content = await file.read(MAX_AI_EVIDENCE_BYTES + 1)
    await file.close()
    if not content:
        raise HTTPException(status_code=422, detail="El archivo está vacío.")
    if len(content) > MAX_AI_EVIDENCE_BYTES:
        raise HTTPException(status_code=413, detail="El tamaño máximo por documento es 10 MB.")
    try:
        return database.save_compliance_followup_document(
            document_id=str(uuid.uuid4()),
            item_id=item_id,
            item_type=item_type,
            file_name=original_name,
            media_type=media_type,
            content=content,
            checksum=hashlib.sha256(content).hexdigest(),
            username=user["username"],
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except Exception as error:
        logger.exception("No se pudo adjuntar un documento al seguimiento %s.", item_id)
        raise HTTPException(status_code=503, detail="No se pudo guardar el documento del seguimiento.") from error


@app.get("/api/compliance/followups/documents/{document_id}/download")
def download_compliance_followup_document(
    document_id: str,
    user: dict[str, Any] = Depends(get_current_user),
) -> Response:
    _require_compliance_read_access(user)
    try:
        document = database.get_compliance_followup_document(document_id)
    except Exception as error:
        logger.exception("No se pudo consultar el documento de seguimiento %s.", document_id)
        raise HTTPException(status_code=503, detail="No se pudo consultar el documento del seguimiento.") from error
    if not document:
        raise HTTPException(status_code=404, detail="No se encontró el documento solicitado.")
    headers = {
        "Content-Disposition": f"attachment; filename=\"compliance-document\"; filename*=UTF-8''{quote(document['file_name'])}",
        "Content-Length": str(document["size_bytes"]),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }
    return Response(content=document["content"], media_type=document["media_type"], headers=headers)


@app.delete("/api/compliance/followups/documents/{document_id}", status_code=204)
def delete_compliance_followup_document(
    document_id: str,
    user: dict[str, Any] = Depends(get_compliance_manager),
) -> Response:
    try:
        document = database.delete_compliance_followup_document(document_id, user["username"])
    except Exception as error:
        logger.exception("No se pudo eliminar el documento de seguimiento %s.", document_id)
        raise HTTPException(status_code=503, detail="No se pudo eliminar el documento del seguimiento.") from error
    if not document:
        raise HTTPException(status_code=404, detail="No se encontró el documento solicitado.")
    return Response(status_code=204)


def _require_ai_evidence_read_access(user: dict[str, Any]) -> None:
    _require_any_permission(user, frozenset({"cumplimiento", "dashboard", "riesgos"}), "No tienes permiso para consultar las evidencias de gobernanza.")


async def _read_ai_evidence_upload(file: UploadFile) -> dict[str, Any]:
    original_name = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    extension = Path(original_name).suffix.lower()
    media_type = AI_EVIDENCE_MEDIA_TYPES.get(extension)
    if not original_name or len(original_name) > 255 or not media_type:
        await file.close()
        raise HTTPException(status_code=415, detail="Formato de evidencia no admitido. Usa PDF, Word, Excel, CSV, TXT, PNG o JPG.")
    content = await file.read(MAX_AI_EVIDENCE_BYTES + 1)
    await file.close()
    if not content:
        raise HTTPException(status_code=422, detail="El archivo está vacío.")
    if len(content) > MAX_AI_EVIDENCE_BYTES:
        raise HTTPException(status_code=413, detail="El tamaño máximo por archivo es 10 MB.")
    return {
        "id": str(uuid.uuid4()),
        "file_name": original_name,
        "media_type": media_type,
        "size_bytes": len(content),
        "checksum": hashlib.sha256(content).hexdigest(),
        "content": content,
    }


@app.get("/api/ai-governance/evidence")
def get_ai_governance_evidence(
    control_id: str | None = Query(default=None, max_length=120),
    user: dict[str, Any] = Depends(get_current_user),
) -> list[dict[str, Any]]:
    _require_ai_evidence_read_access(user)
    try:
        return database.list_ai_governance_evidence_files(control_id)
    except Exception as error:
        logger.exception("No se pudieron consultar los archivos de evidencia AI TRiSM.")
        raise HTTPException(status_code=503, detail="No se pudieron consultar los archivos de evidencia.") from error


@app.post("/api/ai-governance/controls/{control_id}/evidence", status_code=201)
async def upload_ai_governance_evidence(
    control_id: str,
    file: UploadFile = File(...),
    user: dict[str, Any] = Depends(get_supervisor),
) -> dict[str, Any]:
    upload = await _read_ai_evidence_upload(file)
    try:
        saved = database.save_ai_governance_evidence_file(
            evidence_id=str(uuid.uuid4()),
            control_id=control_id,
            file_name=upload["file_name"],
            media_type=upload["media_type"],
            content=upload["content"],
            checksum=upload["checksum"],
            username=user["username"],
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except Exception as error:
        logger.exception("No se pudo guardar el archivo de evidencia para el control %s.", control_id)
        raise HTTPException(status_code=503, detail="No se pudo guardar el archivo de evidencia.") from error
    if not saved:
        raise HTTPException(status_code=404, detail="No se encontró el control de gobernanza solicitado.")
    return saved


@app.get("/api/ai-governance/evidence/{evidence_id}/download")
def download_ai_governance_evidence(
    evidence_id: str,
    user: dict[str, Any] = Depends(get_current_user),
) -> Response:
    _require_ai_evidence_read_access(user)
    try:
        evidence = database.get_ai_governance_evidence_file(evidence_id)
    except Exception as error:
        logger.exception("No se pudo leer el archivo de evidencia %s.", evidence_id)
        raise HTTPException(status_code=503, detail="No se pudo consultar el archivo de evidencia.") from error
    if not evidence:
        raise HTTPException(status_code=404, detail="No se encontró el archivo de evidencia solicitado.")
    _append_access_event(
        username=user["username"],
        role=user["role"],
        action="Descarga de evidencia AI TRiSM",
        resource=f"{evidence['control_id']}/{evidence['file_name']}",
        result="Permitido",
    )
    headers = {
        "Content-Disposition": f"attachment; filename=\"evidence\"; filename*=UTF-8''{quote(evidence['file_name'])}",
        "Content-Length": str(evidence["size_bytes"]),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }
    return Response(content=evidence["content"], media_type=evidence["media_type"], headers=headers)


def _ai_governance_alerts() -> list[dict[str, Any]]:
    """Derive technical review alerts from persisted model evidence; never persist a risk automatically."""
    alerts: list[dict[str, Any]] = []
    demand_model_name = "XGBoost · Predicción de demanda de combustibles líquidos"
    latest = database.load_demand_model_run()
    if not latest:
        return [{
            "id": "demand-evaluation-pending",
            "modelName": demand_model_name,
            "category": "Evaluación pendiente",
            "description": "No hay una evaluación persistida del modelo de demanda para revisar su desempeño y controles.",
            "evidence": "No hay una evaluación disponible del modelo de demanda.",
            "likelihood": 3,
            "impact": 3,
            "treatment": "Entrenar y evaluar el modelo con la fuente vigente antes de utilizar pronósticos.",
        }]

    result = latest["result"]
    metrics = result.get("metrics") or {}
    xgboost_metrics = metrics.get("hybrid") or metrics.get("xgboost") or {}
    baseline_metrics = metrics.get("baseline") or {}
    forecast_strategy = result.get("forecastStrategy", "XGBoost")
    run_id = result.get("runId", latest["id"])
    evaluated_at = result.get("trainedAt", "fecha no disponible")
    evidence_prefix = f"Evaluación {run_id} · {evaluated_at}."

    try:
        _, _, current_checksum, _, _ = _load_demand_model_sources()
        if current_checksum != latest["source_checksum"]:
            alerts.append({
                "id": f"demand-source-changed-{run_id}",
                "modelName": demand_model_name,
                "category": "Cambio de fuente",
                "description": "La fuente actual cambió después de la evaluación guardada; las métricas y pronósticos requieren reentrenamiento.",
                "evidence": f"{evidence_prefix} Checksum de evaluación distinto al checksum actual de las fuentes.",
                "likelihood": 4,
                "impact": 4,
                "treatment": "Revisar cambios en las fuentes, entrenar de nuevo y comparar las métricas con el baseline.",
            })
    except (FileNotFoundError, ValueError) as error:
        alerts.append({
            "id": f"demand-source-verification-{run_id}",
            "modelName": demand_model_name,
            "category": "Verificación de fuente",
            "description": "No se pudo verificar si las fuentes usadas por el modelo siguen vigentes.",
            "evidence": f"{evidence_prefix} Error al verificar fuentes: {error}",
            "likelihood": 3,
            "impact": 3,
            "treatment": "Corregir la disponibilidad o formato de la fuente y repetir la evaluación.",
        })

    r2 = xgboost_metrics.get("r2")
    if isinstance(r2, (int, float)) and r2 < 0.6:
        alerts.append({
            "id": f"demand-r2-low-{run_id}",
            "modelName": demand_model_name,
            "category": "Desempeño predictivo",
            "description": f"El R² de {forecast_strategy} en la evaluación temporal es {r2:.3f}, por debajo de la referencia inicial de 0.60.",
            "evidence": f"{evidence_prefix} R² modelo={r2:.6f}; periodo de prueba={result.get('evaluationPeriod')}.",
            "likelihood": 4,
            "impact": 4,
            "treatment": "Revisar cobertura, variables, partición temporal y desempeño frente al baseline antes de usar el pronóstico.",
        })

    reduction = metrics.get("errorReductionPercent")
    if isinstance(reduction, (int, float)) and reduction <= 0:
        alerts.append({
            "id": f"demand-baseline-not-improved-{run_id}",
            "modelName": demand_model_name,
            "category": "Comparación con baseline",
            "description": f"{forecast_strategy} no redujo el MAE frente al baseline estacional en la evaluación temporal.",
            "evidence": f"{evidence_prefix} MAE modelo={xgboost_metrics.get('mae')}; MAE baseline={baseline_metrics.get('mae')}; reducción={reduction:.4f}%.",
            "likelihood": 4,
            "impact": 3,
            "treatment": "Revisar variables y configuración; conservar el baseline como referencia hasta demostrar una mejora reproducible.",
        })

    explanation = ((result.get("explainability") or {}).get("evaluation") or {})
    if explanation.get("status") != "available":
        alerts.append({
            "id": f"demand-explainability-{run_id}",
            "modelName": demand_model_name,
            "category": "Explicabilidad",
            "description": "La evaluación guardada no tiene una explicación SHAP disponible.",
            "evidence": f"{evidence_prefix} Estado de explicabilidad={explanation.get('status', 'no registrado')}; motivo={explanation.get('reason', 'no disponible')}.",
            "likelihood": 3,
            "impact": 3,
            "treatment": "Corregir el cálculo de explicabilidad y repetir la evaluación antes de presentar factores como explicaciones del modelo.",
        })
    return alerts


@app.get("/api/ai-governance/alerts")
def get_ai_governance_alerts(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    _require_permission(user, "riesgos", "No tienes permiso para consultar alertas de riesgos de IA.")
    try:
        alerts = _ai_governance_alerts()
        reviewed_alert_ids = database.list_reviewed_ai_governance_alert_ids()
        alerts = [alert for alert in alerts if alert["id"] not in reviewed_alert_ids]
        return {"alerts": alerts, "generatedAt": datetime.now(timezone.utc).isoformat()}
    except Exception as error:
        logger.exception("No se pudieron generar las alertas de gobernanza de IA.")
        raise HTTPException(status_code=503, detail="No se pudieron generar las alertas técnicas de los modelos.") from error


@app.get("/api/ai-governance/risks")
def get_ai_governance_risks(user: dict[str, Any] = Depends(get_current_user)) -> list[dict[str, Any]]:
    _require_permission(user, "riesgos", "No tienes permiso para consultar el registro de riesgos de IA.")
    try:
        return database.list_ai_governance_risks()
    except Exception as error:
        logger.exception("No se pudo consultar el registro de riesgos de gobernanza de IA.")
        raise HTTPException(status_code=503, detail="No se pudo consultar el registro.") from error


@app.post("/api/ai-governance/risks", status_code=201)
async def create_ai_governance_risk(
    risk_json: str = Form(..., alias="risk"),
    files: list[UploadFile] = File(default=[]),
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    _require_permission(user, "riesgos", "No tienes permiso para registrar riesgos de IA.")
    try:
        request = AIGovernanceRiskCreate.model_validate_json(risk_json)
    except ValidationError as error:
        raise HTTPException(status_code=422, detail=error.errors(include_url=False)) from error
    attachments = [item for item in files if (item.filename or "").strip()]
    if len(attachments) > MAX_AI_RISK_EVIDENCE_FILES:
        raise HTTPException(status_code=422, detail=f"Puedes adjuntar hasta {MAX_AI_RISK_EVIDENCE_FILES} archivos por riesgo.")
    uploads = [await _read_ai_evidence_upload(item) for item in attachments]
    if request.data_basis == "observado" and not request.evidence.strip() and not uploads:
        raise HTTPException(status_code=422, detail="Un riesgo con base observada requiere una fuente de evidencia: escribe una referencia o adjunta un archivo.")
    risk = {
        "id": str(uuid.uuid4()),
        "modelName": request.model_name.strip(),
        "category": request.category.strip(),
        "description": request.description.strip(),
        "dataBasis": request.data_basis,
        "evidence": request.evidence.strip(),
        "likelihood": request.likelihood,
        "impact": request.impact,
        "owner": request.owner.strip(),
        "treatment": request.treatment.strip(),
        "sourceAlertId": request.source_alert_id,
    }
    try:
        return database.create_ai_governance_risk(risk, user["username"], request.source_alert_id, uploads)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except Exception as error:
        logger.exception("No se pudo registrar el riesgo de gobernanza de IA.")
        raise HTTPException(status_code=503, detail="No se pudo registrar el riesgo.") from error


@app.get("/api/ai-governance/risk-evidence/{file_id}/download")
def download_ai_governance_risk_evidence(
    file_id: str,
    user: dict[str, Any] = Depends(get_current_user),
) -> Response:
    _require_ai_evidence_read_access(user)
    try:
        evidence = database.get_ai_governance_risk_evidence_file(file_id)
    except Exception as error:
        logger.exception("No se pudo leer el adjunto de riesgo %s.", file_id)
        raise HTTPException(status_code=503, detail="No se pudo consultar el adjunto del riesgo.") from error
    if not evidence:
        raise HTTPException(status_code=404, detail="No se encontró el adjunto solicitado.")
    _append_access_event(
        username=user["username"],
        role=user["role"],
        action="Descarga de evidencia de riesgo AI TRiSM",
        resource=f"{evidence['risk_id']}/{evidence['file_name']}",
        result="Permitido",
    )
    headers = {
        "Content-Disposition": f"attachment; filename=\"evidence\"; filename*=UTF-8''{quote(evidence['file_name'])}",
        "Content-Length": str(evidence["size_bytes"]),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }
    return Response(content=evidence["content"], media_type=evidence["media_type"], headers=headers)


@app.patch("/api/ai-governance/risks/{risk_id}")
def update_ai_governance_risk(
    risk_id: str,
    request: AIGovernanceRiskUpdate,
    user: dict[str, Any] = Depends(get_supervisor),
) -> dict[str, Any]:
    try:
        risk = database.update_ai_governance_risk(risk_id, request.status, request.treatment.strip(), user["username"])
    except Exception as error:
        logger.exception("No se pudo actualizar el riesgo de gobernanza %s.", risk_id)
        raise HTTPException(status_code=503, detail="No se pudo actualizar el riesgo.") from error
    if not risk:
        raise HTTPException(status_code=404, detail="No se encontró el riesgo solicitado.")
    return risk


@app.get("/api/risk-assessments")
def get_risk_assessments(user: dict[str, Any] = Depends(get_current_user)) -> list[dict[str, Any]]:
    _require_permission(user, "riesgos", "No tienes permiso para consultar evaluaciones de riesgo.")
    try:
        return database.list_risk_assessments()
    except Exception as error:
        logger.exception("No se pudieron consultar las evaluaciones de riesgo.")
        raise HTTPException(status_code=503, detail="No se pudieron consultar las evaluaciones de riesgo.") from error


@app.post("/api/risk-assessments/simulations", status_code=201)
def create_risk_simulation(
    request: RiskSimulationRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    _require_permission(user, "riesgos", "No tienes permiso para registrar evaluaciones de riesgo.")
    scenario_name = request.scenario_name.strip()
    if len(scenario_name) < 3:
        raise HTTPException(status_code=422, detail="El nombre del escenario debe tener al menos 3 caracteres.")
    result = _classify_route_simulation(request)
    assessment = {
        "id": str(uuid.uuid4()),
        "scenarioName": scenario_name,
        "inputs": {
            "delayHours": request.delay_hours,
            "incidentCount": request.incident_count,
            "environmentalAlert": request.environmental_alert,
        },
        **result,
        "createdBy": user["username"],
        "createdByRole": user["role"],
    }
    try:
        return database.save_risk_assessment(assessment)
    except Exception as error:
        logger.exception("No se pudo registrar la simulación de riesgo.")
        raise HTTPException(status_code=503, detail="No se pudo guardar la evaluación.") from error


@app.get("/api/risk-model/road-impact")
def get_road_impact_model(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    _require_permission(user, "riesgos", "No tienes permiso para consultar el modelo de riesgo.")
    return risk_model.model_status(IMPORTS_PATH)




# Tope global de subidas simultáneas de reportes. Un contador entero es seguro en un único bucle
# de eventos: entre la comprobación y el incremento no hay ningún `await`.
MAX_CONCURRENT_REPORT_UPLOADS = _env_positive_int("MAX_CONCURRENT_REPORT_UPLOADS", 4, max_value=1000)
_active_report_uploads = 0

# Tope por usuario y plazo total de lectura del cuerpo: sin ellos, un solo usuario con cuerpos
# lentos podría ocupar todas las plazas globales. Mismo razonamiento que el contador global:
# no hay `await` entre comprobar e incrementar.
MAX_REPORT_UPLOADS_PER_USER = _env_positive_int("MAX_REPORT_UPLOADS_PER_USER", 1, max_value=1000)
_active_report_uploads_by_user: dict[str, int] = {}


async def _stream_body_to_file(
    request: Request, max_bytes: int, destination: Path, timeout_seconds: float | None = None,
) -> int:
    """Guarda el cuerpo en `destination` por bloques y devuelve los bytes escritos.

    Corta con 413 en cuanto supera `max_bytes` y con `TimeoutError` si la lectura del cuerpo
    supera `timeout_seconds`. El plazo envuelve solo el bucle de lectura, dentro del
    `async with`, para que el archivo se cierre fuera del ámbito cancelado (si no, en Windows
    el `.part` quedaría abierto y no se podría borrar). La escritura va por anyio para no
    bloquear el bucle de eventos. El borrado del archivo parcial es responsabilidad de quien llama.
    """
    too_large = HTTPException(
        status_code=413,
        detail=f"El reporte supera el tamaño máximo de {_format_size_limit(max_bytes)}.",
    )
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > max_bytes:
        raise too_large
    received = 0
    async with await anyio.open_file(destination, "wb") as output:
        with anyio.fail_after(timeout_seconds):
            async for chunk in request.stream():
                received += len(chunk)
                if received > max_bytes:
                    raise too_large
                await output.write(chunk)
    return received


@app.get("/api/generated-reports")
def get_generated_reports(user: dict[str, Any] = Depends(get_current_user)) -> list[dict[str, Any]]:
    _require_permission(user, "reportes", "No tienes permiso para consultar reportes.")
    allowed_types = access_policy.accessible_report_types(user)
    include_unknown = access_policy.can_access_unknown_report_types(user)
    try:
        with database.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM generated_reports
                WHERE report_type = ANY(%s) OR (%s AND NOT report_type = ANY(%s))
                ORDER BY created_at DESC LIMIT 500
                """,
                (allowed_types, include_unknown, sorted(access_policy.KNOWN_REPORT_TYPES)),
            ).fetchall()
        return [_public_report(row) for row in rows]
    except Exception as error:
        logger.exception("No se pudo consultar el historial de reportes.")
        raise HTTPException(status_code=503, detail="No se pudo consultar el historial de reportes.") from error


@app.post("/api/generated-reports", status_code=201)
async def save_generated_report(
    request: Request,
    name: str = Query(min_length=1, max_length=200, alias="nombre"),
    report_type: str = Query(min_length=1, max_length=100, alias="tipo"),
    period: str = Query(min_length=1, max_length=100, alias="periodo"),
    sections: str = Query(default="[]", max_length=10000, alias="secciones"),
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    if report_type not in access_policy.REPORT_TYPES_BY_ROLE.get(user["role"], []):
        raise HTTPException(status_code=403, detail="No tienes permiso para generar este tipo de reporte.")
    _require_permission(user, "reportes", "No tienes permiso para generar reportes.")
    if not access_policy.can_access_report_type(user, report_type):
        raise HTTPException(status_code=403, detail="No tienes permiso sobre el módulo de este reporte.")
    try:
        section_list = json.loads(sections)
        if not isinstance(section_list, list) or not all(isinstance(section, str) for section in section_list):
            raise ValueError("Las secciones deben ser una lista de texto.")
    except (json.JSONDecodeError, ValueError) as error:
        raise HTTPException(status_code=422, detail="El formato de secciones es inválido.") from error

    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    extensions = {"application/pdf": ".pdf", "application/zip": ".zip", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx"}
    extension = extensions.get(content_type)
    if extension is None:
        raise HTTPException(status_code=415, detail="Formato de reporte no compatible.")
    global _active_report_uploads
    username = user["username"]
    # Se comprueban ambos topes antes de incrementar cualquiera, para no dejar contadores desfasados.
    if _active_report_uploads >= MAX_CONCURRENT_REPORT_UPLOADS:
        raise HTTPException(
            status_code=429,
            detail="Hay demasiadas subidas de reportes en curso. Inténtalo de nuevo en unos segundos.",
            headers={"Retry-After": "5"},
        )
    if _active_report_uploads_by_user.get(username, 0) >= MAX_REPORT_UPLOADS_PER_USER:
        raise HTTPException(
            status_code=429,
            detail="Ya tienes una subida de reporte en curso. Espera a que termine antes de iniciar otra.",
            headers={"Retry-After": "5"},
        )
    _active_report_uploads += 1
    _active_report_uploads_by_user[username] = _active_report_uploads_by_user.get(username, 0) + 1
    try:
        return await _store_generated_report(
            request, name, report_type, period, section_list, extension, user,
        )
    finally:
        _active_report_uploads -= 1
        remaining = _active_report_uploads_by_user.get(username, 1) - 1
        if remaining > 0:
            _active_report_uploads_by_user[username] = remaining
        else:
            _active_report_uploads_by_user.pop(username, None)


async def _store_generated_report(
    request: Request,
    name: str,
    report_type: str,
    period: str,
    section_list: list[str],
    extension: str,
    user: dict[str, Any],
) -> dict[str, Any]:
    report_id = str(uuid.uuid4())
    file_name = f"{report_id}{extension}"
    file_path = database.REPORTS_PATH / file_name
    temp_path = database.REPORTS_PATH / f".{report_id}.part"
    stored = False
    try:
        try:
            # Plazo total de lectura del cuerpo (anti slow-upload); el .part lo borra el `finally`.
            size = await _stream_body_to_file(
                request, MAX_REPORT_BYTES, temp_path, timeout_seconds=REPORT_UPLOAD_TIMEOUT_SECONDS,
            )
            if size == 0:
                raise HTTPException(status_code=422, detail="El archivo de reporte está vacío.")
            await anyio.to_thread.run_sync(os.replace, temp_path, file_path)
        except ClientDisconnect as error:
            raise HTTPException(status_code=400, detail="Se interrumpió la subida del reporte antes de terminar.") from error
        except TimeoutError as error:
            raise HTTPException(
                status_code=408,
                detail=f"La subida del reporte superó el tiempo máximo de {REPORT_UPLOAD_TIMEOUT_SECONDS} segundos.",
            ) from error
        with database.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO generated_reports
                    (id, file_name, name, report_type, period, username, role, sections, size_bytes)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    report_id, file_name, name, report_type, period, user["username"], user["role"],
                    Jsonb(section_list), size,
                ),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO access_events (username, role, action, resource, result)
                VALUES (%s, %s, 'Generación de reporte', %s, 'Permitido')
                """,
                (user["username"], user["role"], f"{report_type} · {period}"),
            )
        stored = True
        return _public_report(row)
    except (HTTPException, _RequestBodyLimitError):
        # El error del middleware (413/408 del cuerpo) no es un fallo de persistencia: lo resuelve el middleware.
        raise
    except Exception as error:
        logger.exception("No se pudo persistir el reporte generado.")
        raise HTTPException(status_code=503, detail="No se pudo guardar el reporte.") from error
    finally:
        # También ante cancelaciones (asyncio.CancelledError no es Exception): no deja archivos huérfanos.
        if not stored:
            temp_path.unlink(missing_ok=True)
            file_path.unlink(missing_ok=True)


def _log_report_access(user: dict[str, Any], action: str, resource: str, result: str) -> None:
    """Registra la consulta/descarga en el servidor; un fallo del log no debe romper la descarga."""
    try:
        _append_access_event(
            username=user["username"], role=user["role"], action=action, resource=resource, result=result,
        )
    except Exception:
        logger.exception("No se pudo registrar el evento de acceso al reporte.")


@app.get("/api/generated-reports/{report_id}")
def download_generated_report(
    report_id: str,
    download: bool = False,
    user: dict[str, Any] = Depends(get_current_user),
) -> FileResponse:
    _require_permission(user, "reportes", "No tienes permiso para consultar reportes.")
    try:
        with database.connection() as conn:
            report = conn.execute("SELECT * FROM generated_reports WHERE id = %s", (report_id,)).fetchone()
        # Mismo 404 que si no existiera: no se revela qué reportes de otros módulos hay.
        if not report:
            raise HTTPException(status_code=404, detail="No se encontró el reporte solicitado.")
        action = "Descarga de reporte" if download else "Consulta de reporte"
        resource = f"{report['report_type']} · RPT-{report['seq']:03d}"
        if not access_policy.can_access_report_type(user, report["report_type"]):
            _log_report_access(user, action, resource, "Denegado")
            raise HTTPException(status_code=404, detail="No se encontró el reporte solicitado.")
        file_path = database.REPORTS_PATH / report["file_name"]
        if not file_path.is_file():
            raise HTTPException(status_code=404, detail="El archivo del reporte ya no está disponible.")
        _log_report_access(user, action, resource, "Permitido")
        disposition = "attachment" if download else "inline"
        return FileResponse(file_path, filename=report["file_name"], content_disposition_type=disposition)
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("No se pudo consultar el archivo del reporte.")
        raise HTTPException(status_code=503, detail="No se pudo consultar el archivo del reporte.") from error


def _run_demand_model(user: dict[str, Any], operation: str) -> dict[str, Any]:
    started_at = time.perf_counter()
    succeeded = False
    try:
        monthly, quality, checksum, external_features, feature_errors = _load_demand_model_sources()
        trained = demand_model.train_and_evaluate(
            monthly,
            source_checksum=checksum,
            quality=quality,
            external_features=external_features,
            feature_errors=feature_errors,
            imports_path=IMPORTS_PATH,
        )
        result = trained.public_result
        database.save_demand_model_run(result, trained.model_artifact, user["username"])
        _persist_forecast_prediction(
            run=result,
            forecast_id=str(uuid.uuid4()),
            period=result["forecast"]["period"],
            value=result["forecast"]["value"],
            explanation=result["explainability"]["forecast"],
            username=user["username"],
        )
        succeeded = True
        return {**result, "approval": {"status": "pendiente", "reviewedBy": None, "reviewedAt": None, "comment": ""}}
    except FileNotFoundError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("No se pudo completar la operación del modelo de demanda.")
        raise HTTPException(status_code=503, detail="No se pudo completar la operación del modelo de demanda.") from error
    finally:
        _record_demand_model_operation(operation, succeeded, started_at, user["username"])


@app.get("/api/demand-model/status")
def get_demand_model_status(_: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    try:
        latest = database.load_demand_model_run()
        if latest:
            result = dict(latest["result"])
            result["approval"] = latest["approval"]
            if latest["approval"]["status"] == "pendiente":
                result["warnings"] = [
                    "Modelo pendiente de aprobación: un Supervisor de Cumplimiento debe revisarlo antes de usarlo para pronosticar.",
                    *(result.get("warnings") or []),
                ]
            try:
                _, _, source_checksum, _, _ = _load_demand_model_sources()
                result["sourceIsCurrent"] = source_checksum == latest["source_checksum"]
                if not result["sourceIsCurrent"]:
                    result["warnings"] = [
                        *(result.get("warnings") or []),
                        "La fuente cambió después de la evaluación; entrena de nuevo antes de generar predicciones.",
                    ]
            except (FileNotFoundError, ValueError) as error:
                result["sourceIsCurrent"] = False
                result["warnings"] = [
                    *(result.get("warnings") or []),
                    f"No se pudo validar la fuente actual: {error}",
                ]
            return result
        try:
            monthly, quality, _, _, feature_errors = _load_demand_model_sources()
            return {
                "status": "training_pending",
                "model": "XGBoost",
                "target": "Ventas mensuales observadas de combustibles líquidos",
                "source": demand_model.TARGET_SOURCE,
                "unit": demand_model.TARGET_UNIT,
                "coverage": {
                    "months": len(monthly),
                    "from": str(monthly.index[0]),
                    "to": str(monthly.index[-1]),
                },
                "dataQuality": quality,
                "dataSources": demand_model.assess_import_sources(
                    IMPORTS_PATH,
                    feature_errors=feature_errors,
                ),
                "metrics": None,
                "message": "Hay datos observados; falta ejecutar entrenamiento y evaluación.",
            }
        except (FileNotFoundError, ValueError) as error:
            return {
                "status": "data_unavailable",
                "model": "XGBoost",
                "target": "Ventas mensuales observadas de combustibles líquidos",
                "source": demand_model.TARGET_SOURCE,
                "unit": demand_model.TARGET_UNIT,
                "metrics": None,
                "message": str(error),
            }
    except Exception as error:
        logger.exception("No se pudo consultar el estado del modelo de demanda.")
        raise HTTPException(status_code=503, detail="No se pudo consultar el estado del modelo de demanda.") from error


@app.post("/api/demand-model/train")
def train_demand_model(user: dict[str, Any] = Depends(get_demand_model_analyst)) -> dict[str, Any]:
    return _run_demand_model(user, "train_and_evaluate")


@app.post("/api/demand-model/evaluate")
def evaluate_demand_model(user: dict[str, Any] = Depends(get_demand_model_analyst)) -> dict[str, Any]:
    return _run_demand_model(user, "evaluate")


@app.post("/api/demand-model/predict")
def predict_demand(
    request: DemandForecastRequest,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    started_at = time.perf_counter()
    succeeded = False
    try:
        saved_run = database.load_demand_model_run(approved_only=True)
        if not saved_run:
            if database.load_demand_model_run():
                raise HTTPException(
                    status_code=409,
                    detail="No hay un modelo aprobado: un Supervisor de Cumplimiento debe aprobar el modelo entrenado antes de generar predicciones.",
                )
            raise HTTPException(status_code=409, detail="Entrena y evalúa el modelo antes de generar predicciones.")
        monthly, _, checksum, external_features, _ = _load_demand_model_sources()
        if checksum != saved_run["source_checksum"]:
            raise HTTPException(
                status_code=409,
                detail="Las fuentes de demanda o los archivos importados cambiaron desde el entrenamiento; vuelve a entrenar antes de predecir.",
            )
        result = saved_run["result"]
        model = demand_model.load_model(saved_run["model_artifact"])
        selected_sources = result.get("selectedSources") or []
        if len(selected_sources) > 1:
            raise HTTPException(status_code=503, detail="El modelo guardado contiene una selección de fuentes no compatible.")
        selected_source = selected_sources[0] if selected_sources else None
        predictions = demand_model.predict_horizon(
            model,
            monthly,
            request.horizon_months,
            external_features=external_features,
            selected_source=selected_source,
        )
        forecast_id = str(uuid.uuid4())
        generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for prediction in predictions:
            _persist_forecast_prediction(
                run=result,
                forecast_id=forecast_id,
                generated_at=generated_at,
                period=prediction["period"],
                value=prediction["value"],
                explanation=prediction["explanation"],
                username=user["username"],
            )
        succeeded = True
        return {
            "runId": result["runId"],
            "forecastId": forecast_id,
            "modelVersion": result["modelVersion"],
            "source": result["source"],
            "sourcePeriod": result["coverage"]["to"],
            "predictions": predictions,
            "warnings": sorted({
                warning
                for prediction in predictions
                for warning in prediction.get("warnings", [])
            }),
        }
    except HTTPException:
        raise
    except (FileNotFoundError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except Exception as error:
        logger.exception("No se pudo generar el pronóstico de demanda.")
        raise HTTPException(status_code=503, detail="No se pudo generar el pronóstico de demanda.") from error
    finally:
        _record_demand_model_operation("predict", succeeded, started_at, user["username"])


class DemandModelReviewRequest(BaseModel):
    decision: Literal["aprobado", "rechazado"]
    comment: str = Field(default="", max_length=2000)


@app.post("/api/demand-model/runs/{run_id}/review")
def review_demand_model(
    run_id: str,
    request: DemandModelReviewRequest,
    user: dict[str, Any] = Depends(get_supervisor),
) -> dict[str, Any]:
    comment = request.comment.strip()
    if request.decision == "rechazado" and not comment:
        raise HTTPException(status_code=422, detail="Indica el motivo del rechazo del modelo.")
    try:
        approval = database.review_demand_model_run(run_id, request.decision, comment, user["username"])
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except Exception as error:
        logger.exception("No se pudo registrar la revisión del modelo %s.", run_id)
        raise HTTPException(status_code=503, detail="No se pudo registrar la revisión del modelo.") from error
    if not approval:
        raise HTTPException(status_code=404, detail="No se encontró la corrida del modelo solicitada.")
    return {"runId": run_id, "approval": approval["approval"]}


@app.get("/api/demand-model/history")
def get_demand_model_history(
    run_limit: int = Query(default=20, ge=1, le=100),
    prediction_limit: int = Query(default=100, ge=1, le=500),
    _: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    try:
        runs = [row["result"] for row in database.list_demand_model_runs(run_limit)]
        predictions = database.list_demand_model_predictions(prediction_limit)
        return {"runs": runs, "predictions": predictions}
    except Exception as error:
        logger.exception("No se pudo consultar el historial del modelo de demanda.")
        raise HTTPException(status_code=503, detail="No se pudo consultar el historial del modelo de demanda.") from error


@app.get("/api/demand-model/governance-metrics")
def get_demand_model_governance_metrics(_: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    try:
        latest = database.load_demand_model_run()
        governance_metrics = database.get_model_operation_metrics()
        predictive_metrics = latest["result"]["metrics"] if latest else None
        comparison_indicators = [
            {
                "metric": "MAE",
                "unit": latest["result"]["unit"] if latest else demand_model.TARGET_UNIT,
                "asIs": None,
                "toBe": (
                    (predictive_metrics.get("hybrid") or predictive_metrics["xgboost"])["mae"]
                    if predictive_metrics
                    else None
                ),
                "toBeStatus": "measured" if predictive_metrics else "pending",
            },
            {
                "metric": "Trazabilidad de predicciones",
                "unit": "%",
                "asIs": None,
                "toBe": governance_metrics["predictionTraceability"]["percent"],
                "toBeStatus": governance_metrics["predictionTraceability"]["status"],
            },
            {
                "metric": "Cumplimiento de controles",
                "unit": "%",
                "asIs": None,
                "toBe": governance_metrics["governanceControlsCompliance"]["percent"],
                "toBeStatus": governance_metrics["governanceControlsCompliance"]["status"],
            },
            {
                "metric": "Tiempo de detección de riesgos",
                "unit": "min",
                "asIs": None,
                "toBe": governance_metrics["riskDetectionTime"]["meanMinutes"],
                "toBeStatus": governance_metrics["riskDetectionTime"]["status"],
            },
            {
                "metric": "Cobertura de explicabilidad",
                "unit": "%",
                "asIs": None,
                "toBe": governance_metrics["explainabilityCoverage"]["percent"],
                "toBeStatus": governance_metrics["explainabilityCoverage"]["status"],
            },
        ]
        return {
            "predictiveMetrics": predictive_metrics,
            "evaluationPeriod": latest["result"]["evaluationPeriod"] if latest else None,
            "governanceAndSystem": governance_metrics,
            "comparison": {
                "status": "not_validated",
                "indicators": comparison_indicators,
                "reason": "No hay mediciones AS-IS verificables; los controles registrados son una autoevaluación y no acreditan certificación.",
            },
        }
    except Exception as error:
        logger.exception("No se pudieron consultar las métricas de gobernanza del modelo.")
        raise HTTPException(status_code=503, detail="No se pudieron consultar las métricas de gobernanza del modelo.") from error


@app.get("/api/forecasts")
def get_predictions(_: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    return build_predictions()


@app.get("/api/forecast")
def get_forecast(_: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    return build_forecast()


@app.get("/api/model-status")
def get_model_status(_: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    forecast = build_forecast()
    return {
        "model": forecast["model"],
        "status": "experimental",
        "target": forecast["target"],
        "source": forecast["source"],
        "coverage": forecast["coverage"],
        "forecast": forecast["forecast"],
        "validation": forecast["validation"],
        "warnings": forecast["warnings"],
        "lastUpdated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


# En Render, la misma API entrega el frontend ya compilado. En desarrollo local
# Vite continúa sirviendo la interfaz y esta ruta no se monta.
class SPAStaticFiles(StaticFiles):
    """Sirve el build de React y devuelve index.html para las rutas del cliente (/riesgos, /reportes...).

    No hay fallback para /api/* (una ruta inexistente debe seguir siendo un 404 JSON) ni para
    rutas con extensión (un asset que falta no debe recibir HTML con código 200).
    """

    async def get_response(self, path: str, scope: Any) -> Response:
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as error:
            normalized = path.strip("/")
            if (
                error.status_code != 404
                or scope.get("method") not in {"GET", "HEAD"}
                or normalized == "api"
                or normalized.startswith("api/")
                or Path(normalized).suffix
            ):
                raise
            return await super().get_response("index.html", scope)


frontend_dist = os.environ.get("FRONTEND_DIST", "").strip()
if frontend_dist:
    frontend_path = Path(frontend_dist)
    if frontend_path.is_dir():
        app.mount("/", SPAStaticFiles(directory=frontend_path, html=True), name="frontend")
    else:
        logger.warning("FRONTEND_DIST no existe; la API se iniciará sin archivos estáticos: %s", frontend_path)
