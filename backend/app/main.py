"""FastAPI application entrypoint.

`app` is the FastAPI instance (used directly by the tests); `asgi_app` wraps
it with Socket.IO and is what uvicorn serves in production. Socket.IO
forwards lifespan events to FastAPI because no Socket.IO startup hooks are
registered.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import socketio
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings, validate_settings
from app.csrf import CSRF_HEADER, CSRFMiddleware
from app.db import close_pool, init_pool
from app.redis_client import close_redis, init_redis, verify_redis_transport
from app.routers import (
    admin_config,
    admin_users,
    appeals,
    auth,
    cases,
    classrooms,
    detections,
    internal,
    media,
    notifications,
    reports,
    schedule,
    sessions,
    camera,
    imports,
    device_camera,
)
from app.services.mqtt import mqtt_service
from app.services.media import ffmpeg_available
from app.services.retention import run_retention_loop
from app.services.storage import get_storage, storage_configured
from app.sockets import sio

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("proctorai")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    validate_settings(settings)
    await init_pool()
    init_redis()
    background_tasks: list[asyncio.Task[None]] = []
    try:
        await verify_redis_transport()
        await mqtt_service.start()
        if settings.room_vision_warmup or settings.room_vision_bundle_manifest_sha256 or settings.room_vision_assist_manifest_sha256:
            from app.services.device_camera import device_camera
            from app.services.vision_bundle import install_assist_model, install_classroom_bundle, warm_classroom

            await install_classroom_bundle(settings)
            try:
                await install_assist_model(settings)
            except Exception:
                # The fallback and bundle models still serve monitoring without it.
                logger.exception("calculator/book assist model could not be installed")
            if settings.room_vision_warmup:
                await warm_classroom(device_camera)
        if storage_configured():
            background_tasks.append(asyncio.create_task(run_retention_loop(get_storage()), name="evidence-retention"))
        else:
            logger.info("evidence storage and retention disabled (SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY not set)")
        if not ffmpeg_available():
            logger.warning("ffmpeg not found: evidence clip uploads will be rejected")
        yield
    finally:
        from app.services.camera import platform_camera
        await platform_camera.stop()
        for task in background_tasks:
            task.cancel()
        await asyncio.gather(*background_tasks, return_exceptions=True)
        await mqtt_service.stop()
        await close_pool()
        await close_redis()



app = FastAPI(
    title="ProctorAI Backend",
    lifespan=lifespan,
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None,
    openapi_url=None if settings.is_production else "/openapi.json",
)

def cors_options(origins: list[str]) -> dict[str, Any]:
    # The session is an httpOnly cookie, so credentials must be allowed; that
    # is only safe because origins are an exact allowlist (wildcards are
    # refused at startup) and unsafe methods also need the CSRF header.
    return {
        "allow_origins": origins,
        "allow_credentials": True,
        "allow_methods": ["GET", "POST", "PUT", "PATCH", "DELETE"],
        "allow_headers": ["Content-Type", "Accept", CSRF_HEADER],
        "max_age": 600,
    }


# Starlette runs the last-added middleware first: CORS answers preflights
# before the CSRF check sees the request.
app.add_middleware(CSRFMiddleware, allowed_origins=settings.cors_origins)
app.add_middleware(CORSMiddleware, **cors_options(settings.cors_origins))

app.include_router(auth.router)
app.include_router(admin_users.router)
app.include_router(admin_config.router)
app.include_router(classrooms.router)
app.include_router(sessions.router)
app.include_router(schedule.router)
app.include_router(detections.router)
app.include_router(cases.router)
app.include_router(appeals.router)
app.include_router(notifications.router)
app.include_router(reports.router)
app.include_router(internal.router)
app.include_router(media.internal_router)
app.include_router(media.router)
app.include_router(camera.router)
app.include_router(imports.router)
app.include_router(device_camera.router)


@app.middleware('http')
async def renew_session(request, call_next):
    response = await call_next(request)
    from app.security import renew_session_cookie
    renew_session_cookie(request, response)
    return response


@app.middleware('http')
async def publish_committed_changes(request,call_next):
    response = await call_next(request)
    if (request.method in {'POST','PUT','PATCH','DELETE'} and response.status_code < 400
        and request.url.path.startswith(('/api/','/internal/'))
        and not request.url.path.startswith('/api/device-camera/')
        and '/device-camera/' not in request.url.path):
        from app.sockets import emit_sync,revoke_user_connections
        if request.method in {'PATCH','DELETE'} and request.url.path.startswith('/api/admin/users/'):
            await revoke_user_connections(request.url.path.rsplit('/',1)[-1])
        await emit_sync()
    return response


@app.get("/healthz", include_in_schema=False)
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


asgi_app = socketio.ASGIApp(sio, other_asgi_app=app)
