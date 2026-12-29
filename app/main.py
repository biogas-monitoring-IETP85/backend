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
from .database import create_backup, daily_backup_exists_for_date, init_db
from .services.auth import bootstrap_initial_admin
from .services.esp32_poller import ESP32Poller


async def _daily_backup_loop(settings: Settings) -> None:
    last_backup_date: Optional[str] = None
    while True:
        try:
            today_compact = datetime.now(timezone.utc).strftime("%Y%m%d")
            already_backed_up = (
                last_backup_date == today_compact
                or daily_backup_exists_for_date(settings.backup_dir, today_compact)
            )
            if not already_backed_up and settings.db_path.exists():
                create_backup(
                    settings.db_path,
                    settings.backup_dir,
                    tag="daily",
                    max_backups=settings.max_backups,
                )
            last_backup_date = today_compact
        except Exception:
            pass
        await asyncio.sleep(3600)


def create_app(
    settings: Optional[Settings] = None,
    esp32_poller: Optional[ESP32Poller] = None,
) -> FastAPI:
    cfg = settings or get_settings()
    poller = esp32_poller or ESP32Poller(cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        init_db(cfg.db_path)
        bootstrap_initial_admin(cfg)
        poller.load_persisted_config()
        poller.start()
        task = None
        if cfg.daily_backup_enabled:
            task = asyncio.create_task(_daily_backup_loop(cfg))
        try:
            yield
        finally:
            await poller.stop()
            if task is not None:
                task.cancel()

    app = FastAPI(
        title="AASTU Group 85 - Biogas Monitoring Server",
        version="1.1.0",
        lifespan=lifespan,
        docs_url="/docs" if cfg.docs_enabled else None,
        redoc_url="/redoc" if cfg.docs_enabled else None,
        openapi_url="/openapi.json" if cfg.docs_enabled else None,
    )
    app.state.settings = cfg
    app.state.esp32_poller = poller

    # Cookie/session auth is not yet enabled; keep allow_credentials=False for now
    # and re-evaluate alongside explicit non-wildcard origins in the auth phase.
    if cfg.cors_origins or cfg.cors_origin_regex:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cfg.cors_origins,
            allow_origin_regex=cfg.cors_origin_regex,
            allow_credentials=False,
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
    else:
        @app.get("/")
        def root_health() -> dict[str, str]:
            return {
                "status": "ok",
                "service": "biogas-monitoring-backend",
                "version": "1.1.0",
                "health": "/api/v1/health",
            }

    return app


app = create_app()
