from __future__ import annotations

from contextlib import asynccontextmanager
import logging
import socket

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse, Response

from backend.api.api_health import router as health_router
from backend.api.api_calendar_import import router as calendar_import_router
from backend.api.api_login import router as login_router
from backend.api.api_player_requests import router as player_requests_router
from backend.api.api_player_drafts import router as player_drafts_router
from backend.api.api_aifootballx import router as aifootballx_router
from backend.api.api_legacy_import import router as legacy_import_router
from backend.api.api_match_kpis import router as match_kpis_router
from backend.api.api_match_input import router as match_input_router
from backend.api.api_match_ratings import router as match_ratings_router
from backend.api.api_goalx import router as goalx_router
from backend.api.api_match_reports import router as match_reports_router
from backend.system.system_aifootballx import close_delivery_service
from backend.system.system_firestore import (
    BackendError,
    PROJECT_ROOT,
    configure_logging,
    firebase_is_configured,
    FirebaseUnavailableError,
    get_settings,
    ensure_firebase_app,
)

settings = get_settings()
configure_logging(settings.log_level)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    logger.info("Starting %s (%s)", settings.app_name, settings.app_env)
    if firebase_is_configured(settings):
        try:
            ensure_firebase_app(settings)
        except FirebaseUnavailableError:
            logger.warning("Firebase Admin initialization failed; health will report firebaseInitialized=false")
    yield
    close_delivery_service()
    logger.info("Stopping %s", settings.app_name)


app = FastAPI(
    title=settings.app_name,
    version="0.4.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Swagger-Key", "X-Did-Local-User"],
)


@app.exception_handler(BackendError)
async def backend_error_handler(request: Request, exc: BackendError) -> JSONResponse:
    logger.warning("Backend request rejected: method=%s path=%s code=%s message=%s",
                   request.method, request.url.path, exc.code, exc.message)
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message}},
    )


@app.exception_handler(RequestValidationError)
async def request_validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    # Live Draft writes used to surface only an HTTP 422 access-log line. Keep
    # the API response compact, but log the exact invalid field so a malformed
    # browser snapshot cannot silently stall both analysts' collaboration.
    # Pydantic validators put ValueError instances in ctx, which cannot be
    # serialized by JSONResponse. Retain field locations and messages only.
    # Validation inputs can contain raw passwords even when the schema uses
    # SecretStr. Never echo them to a response or persist them in server logs.
    errors = [{key: value for key, value in error.items() if key not in {'ctx', 'input'}} for error in exc.errors()]
    logger.warning("Request validation failed: %s %s errors=%s", request.method, request.url.path, errors)
    return JSONResponse(
        status_code=422,
        content={"error": {"code": "request_validation_failed", "message": "Request data is invalid", "details": errors}},
    )


@app.exception_handler(Exception)
async def unhandled_error_handler(_: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled backend error")
    return JSONResponse(
        status_code=500,
        content={"error": {"code": "internal_error", "message": "Internal server error"}},
    )


app.include_router(health_router)
app.include_router(calendar_import_router, prefix=settings.api_prefix)
app.include_router(login_router, prefix=settings.api_prefix)
app.include_router(player_requests_router, prefix=settings.api_prefix)
app.include_router(player_drafts_router, prefix=settings.api_prefix)
app.include_router(aifootballx_router, prefix=settings.api_prefix)
app.include_router(legacy_import_router, prefix=settings.api_prefix)
app.include_router(match_kpis_router, prefix=settings.api_prefix)
app.include_router(match_input_router, prefix=settings.api_prefix)
app.include_router(match_ratings_router, prefix=settings.api_prefix)
app.include_router(goalx_router, prefix=settings.api_prefix)
app.include_router(match_reports_router, prefix=settings.api_prefix)


@app.get("/", include_in_schema=False)
def root_status() -> dict[str, str | bool]:
    return {"status": "ok"}


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    return Response(status_code=204)


def custom_openapi() -> dict:
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(title=settings.app_name, version="0.4.0", routes=app.routes)
    # Preserve existing category order and keep Goalx directly below delivery.
    tags = list(dict.fromkeys(tag for path in schema["paths"].values()
                              for operation in path.values() if isinstance(operation, dict)
                              for tag in operation.get("tags", [])))
    if "Goalx" in tags and "aifootballx-delivery" in tags:
        tags.remove("Goalx")
        tags.insert(tags.index("aifootballx-delivery") + 1, "Goalx")
    schema["tags"] = [{"name": tag, **({"description": "GOALX 평가 리빌드와 승인 골 비동기 전송. GET /goalx/status에서 두 작업의 진행률·완료·실패를 각각 확인합니다."} if tag == "Goalx" else {})} for tag in tags]
    schema.setdefault("components", {}).setdefault("securitySchemes", {})["SwaggerKey"] = {
        "type": "apiKey",
        "in": "header",
        "name": "X-Swagger-Key",
    }
    app.openapi_schema = schema
    return schema


app.openapi = custom_openapi


def find_backend_port(host: str, first_port: int = 8000, last_port: int = 8099) -> int:
    """Return the first available local backend port, starting at 8000."""
    for port in range(first_port, last_port + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            try:
                listener.bind((host, port))
            except OSError:
                continue
            return port
    raise RuntimeError(f"No available backend port in {first_port}-{last_port}")


if __name__ == "__main__":
    import uvicorn

    port = find_backend_port(settings.backend_host, settings.backend_port)
    run_options = {
        "host": settings.backend_host,
        "port": port,
        "reload": settings.backend_reload,
        "access_log": False,
    }
    if settings.backend_reload:
        run_options.update(
            reload_dirs=[str(PROJECT_ROOT / "backend")],
            reload_excludes=[
                str(PROJECT_ROOT / "backend" / "check"),
                str(PROJECT_ROOT / "backend" / "data"),
                "**/__pycache__",
                "**/.pytest_cache",
            ],
        )
    uvicorn.run(
        "backend.app:app",
        **run_options,
    )
