import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.api.router import api_router
from app.api.routes.audit_stream import router as audit_stream_router
from app.api.routes.discovery import router as discovery_router
from app.core.redis import close_redis

logger = logging.getLogger("grabitai.main")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    yield
    await close_redis()


def create_app() -> FastAPI:
    app = FastAPI(title="grabitAI", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(api_router)

    @app.get("/")
    async def root() -> dict:
        return {"app": "grabitAI", "status": "running"}

    static_dir = Path(__file__).parent / "static"
    static_dir.mkdir(exist_ok=True)
    app.mount("/static", StaticFiles(directory=static_dir, html=True), name="static")

    @app.get("/console", include_in_schema=False)
    @app.get("/demo", include_in_schema=False)
    async def console():
        from fastapi.responses import FileResponse
        return FileResponse(static_dir / "index.html")

    app.include_router(audit_stream_router)
    app.include_router(discovery_router)

    # Phase 5a: foreign-agent read-only tools. Mounted here — existing routers
    # untouched. Degrades to no /mcp when the SDK is missing (service
    # functions in app.services.mcp_tools stay usable).
    try:
        from app.api.mcp import sse_app as _mcp_sse_app

        _mcp_app = _mcp_sse_app()
    except Exception as exc:  # noqa: BLE001 — wire is optional, REST is not
        logger.warning("mcp wire disabled: %s", exc)
        _mcp_app = None
    if _mcp_app is not None:
        app.mount("/mcp", _mcp_app)

    return app


app = create_app()
