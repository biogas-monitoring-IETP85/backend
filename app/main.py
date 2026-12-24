"""FastAPI application entry point with local dashboard hosting and daily backup task."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from .api.routes import router as api_router
from .config import Settings, get_settings
from .database import create_backup, init_db


async def _daily_backup_loop(settings: Settings) -> None:
    last_backup_date: Optional[str] = None
    while True:
        try:
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if last_backup_date != today and settings.db_path.exists():
                create_backup(settings.db_path, settings.backup_dir, tag="daily")
                last_backup_date = today
        except Exception:
            pass
        await asyncio.sleep(3600)


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    cfg = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        init_db(cfg.db_path)
        task = None
        if cfg.daily_backup_enabled:
            task = asyncio.create_task(_daily_backup_loop(cfg))
        try:
            yield
        finally:
            if task is not None:
                task.cancel()

    app = FastAPI(
        title="AASTU Group 85 - Biogas Monitoring Server",
        version="1.1.0",
        lifespan=lifespan,
    )
    app.state.settings = cfg

    if cfg.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cfg.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    app.include_router(api_router)

    if cfg.frontend_dist_dir is not None and cfg.frontend_dist_dir.is_dir():
        app.mount(
            "/",
            StaticFiles(directory=str(cfg.frontend_dist_dir), html=True),
            name="frontend",
        )

    return app


app = create_app()
