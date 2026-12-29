import logging

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import ProgrammingError
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

from retcom.advisor_api.router import router as advisor_router
from retcom.advisor_chat.router import router as advisor_chat_router
from retcom.agents_api.router import router as agents_router
from retcom.api import health, instruments, quotes
from retcom.ask.router import router as ask_router
from retcom.auth.router import router as auth_router
from retcom.autopaper.router import router as auto_paper_router
from retcom.broker_api.router import router as broker_router
from retcom.config import get_settings
from retcom.market.router import router as market_ui_router
from retcom.news_api.router import router as news_router
from retcom.notifications.router import router as notifications_router
from retcom.paper_hub.router import router as paper_hub_router
from retcom.prefs.push import router as push_router
from retcom.prefs.router import router as prefs_router
from retcom.providers_api.router import router as providers_router
from retcom.request_id import RequestIdMiddleware
from retcom.research_api.router import router as research_router
from retcom.scanner_api.router import router as scanner_router
from retcom.strategies_api.router import router as strategies_router
from retcom.system.jobs_api import router as system_jobs_router
from retcom.system.router import router as system_router
from retcom.trading import market, ws
from retcom.trading.router import router as trading_router

log = logging.getLogger("retcom.api")
MAX_BODY = 64 * 1024

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}


class Hardening(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        length = request.headers.get("content-length")
        if length is not None and (not length.isdigit() or int(length) > MAX_BODY):
            return JSONResponse({"detail": "Request too large."}, status_code=413)
        response = await call_next(request)
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        return response


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Retcom API",
        version="0.2.0",
        docs_url=None if settings.app_env == "production" else "/docs",
        redoc_url=None,
        openapi_url=None if settings.app_env == "production" else "/openapi.json",
    )
    app.add_middleware(Hardening)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,  # explicit allowlist, never "*"
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Content-Type", "X-CSRF-Token", "X-Request-ID"],
        expose_headers=["X-Request-ID"],
    )
    app.add_middleware(RequestIdMiddleware)  # outermost: every response gets X-Request-ID

    @app.exception_handler(Exception)
    async def generic_error(request: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error on %s", request.url.path)  # details stay in server logs
        return JSONResponse({"detail": "Something went wrong."}, status_code=500)

    @app.exception_handler(ProgrammingError)
    async def schema_missing(request: Request, exc: ProgrammingError) -> JSONResponse:
        # Usually a schema (advisor/news/md) not migrated in this database yet.
        log.warning("database error on %s: %s", request.url.path, type(exc.orig).__name__)
        return JSONResponse({"detail": "This data is not set up yet."}, status_code=503)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Field locations + messages only; never echo the submitted values back.
        errs = [{"loc": list(e.get("loc", [])), "msg": e.get("msg", "")} for e in exc.errors()]
        return JSONResponse({"detail": errs}, status_code=422)

    api = APIRouter(prefix="/api")
    for module in (health, instruments, quotes):
        api.include_router(module.router)
    app.include_router(api)

    v1 = APIRouter(prefix="/api/v1")
    v1.include_router(auth_router)
    v1.include_router(trading_router)
    v1.include_router(market.router)
    v1.include_router(system_router)
    v1.include_router(providers_router)
    v1.include_router(scanner_router)
    v1.include_router(notifications_router)
    v1.include_router(system_jobs_router)
    v1.include_router(market_ui_router)
    v1.include_router(ask_router)
    v1.include_router(advisor_router)
    v1.include_router(advisor_chat_router)
    v1.include_router(strategies_router)
    v1.include_router(agents_router)
    v1.include_router(research_router)
    v1.include_router(news_router)
    v1.include_router(broker_router)
    v1.include_router(prefs_router)
    v1.include_router(push_router)
    v1.include_router(auto_paper_router)
    v1.include_router(paper_hub_router)
    v1.include_router(ws.router)
    app.include_router(v1)
    return app


app = create_app()
