from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from retcom.api import health, instruments, quotes
from retcom.config import get_settings


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="Retcom API", version="0.1.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    api = APIRouter(prefix="/api")
    for module in (health, instruments, quotes):
        api.include_router(module.router)
    app.include_router(api)
    return app


app = create_app()
