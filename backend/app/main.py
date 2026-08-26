from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.api.router import api_router
from app.api.routes.audit_stream import router as audit_stream_router
from app.api.routes.discovery import router as discovery_router
from app.core.redis import close_redis


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    yield
    await close_redis()


def create_app() -> FastAPI:
    app = FastAPI(title="grabitAI", version="0.1.0", lifespan=lifespan)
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

    return app


app = create_app()
