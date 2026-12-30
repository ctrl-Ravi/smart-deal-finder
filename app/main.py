from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, RedirectResponse

from app.api.v1.routes import router as v1_router
from app.api.webhooks import router as webhooks_router
from app.core.config import Settings, get_settings
from app.core.metrics import metrics
from app.db.base import Base
from app.db.session import get_engine, get_session_factory
from app.services.admin_alerts import send_admin_alert
from app.services.affiliate import AffiliateConverter
from app.services.dedup import MemoryDedupCache
from app.services.forwarder import cleanup_old_records, sweep_pending_forward_logs
from app.services.notifier import cleanup_old_media, dispatch_pending_telegram_notifications

logger = logging.getLogger(__name__)


async def _outbox_sweeper_loop(settings: Settings, affiliate_converter: AffiliateConverter) -> None:
    """Periodically drain pending/retryable wishlist & channel outboxes, check health alerts, and prune old rows."""
    interval = max(10, settings.outbox_sweep_interval_seconds)
    sweep_count = 0
    while True:
        try:
            await asyncio.sleep(interval)
            sweep_count += 1
            if settings.wishlist_bot_token:
                def _run_sweep() -> dict[str, int]:
                    session_factory = get_session_factory()
                    with session_factory() as db:
                        return asyncio.run(
                            dispatch_pending_telegram_notifications(db, settings, min_age_seconds=25)
                        )

                stats = await asyncio.to_thread(_run_sweep)
                if stats.get("claimed"):
                    logger.info("Outbox sweeper drained: %s", stats)

            # Drain durable channel forward outbox + auto-retry transient drafts once
            if settings.listener_bot_token:
                def _run_fwd_sweep() -> dict[str, int]:
                    session_factory = get_session_factory()
                    with session_factory() as db:
                        return asyncio.run(sweep_pending_forward_logs(db, settings, affiliate_converter))

                fwd_stats = await asyncio.to_thread(_run_fwd_sweep)
                if any(fwd_stats.values()):
                    logger.info("Forward sweeper: %s", fwd_stats)

            # Admin Telegram alerts (cooldown-throttled) for open circuits / stale userbot
            if settings.admin_telegram_chat_id:
                snap = metrics.snapshot()
                for w in snap.get("workers", []):
                    if not w.get("online") and (w.get("seconds_ago") or 0) >= 300:
                        await send_admin_alert(
                            settings,
                            f"worker_stale:{w.get('worker')}",
                            f"Worker '{w.get('worker')}' has not sent a heartbeat for {w.get('seconds_ago')}s.",
                        )
                for pname, pstat in affiliate_converter.provider_status().items():
                    if pstat.get("circuit_open"):
                        await send_admin_alert(
                            settings,
                            f"aff_circuit:{pname}",
                            f"Affiliate provider '{pname}' circuit is OPEN (check API key / quota / active plan).",
                        )

            # Clean up any fallback local image files once every ~1 hour
            if sweep_count % max(1, 3600 // interval) == 0:
                removed = await asyncio.to_thread(cleanup_old_media, settings.media_dir, settings.media_cleanup_hours)
                if removed:
                    logger.info("Cleaned up %d expired temp media file(s).", removed)

            # Prune old forward_logs & expired/duplicate deals >60 days once every ~6 hours
            if sweep_count % max(1, 21600 // interval) == 0:
                def _run_retention() -> dict[str, int]:
                    session_factory = get_session_factory()
                    with session_factory() as db:
                        return cleanup_old_records(db, retention_days=60)

                pruned = await asyncio.to_thread(_run_retention)
                if any(pruned.values()):
                    logger.info("Retention cleanup: %s", pruned)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Outbox sweeper error: %s", exc)


async def _keep_alive_loop(settings: Settings) -> None:
    """Periodically ping /health on RENDER_EXTERNAL_URL to help prevent Render free-tier sleep."""
    base_url = settings.render_external_url.strip().rstrip("/")
    if not base_url:
        return
    health_url = f"{base_url}/health"
    interval = max(60, settings.keep_alive_interval_seconds)
    logger.info("Keep-alive enabled: pinging %s every %ss", health_url, interval)
    # Wait briefly after boot so Uvicorn is already listening on $PORT
    await asyncio.sleep(30)
    async with httpx.AsyncClient(timeout=10.0) as client:
        while True:
            try:
                resp = await client.get(health_url)
                logger.debug("Keep-alive ping %s -> HTTP %s", health_url, resp.status_code)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Keep-alive ping failed: %s", exc)
            await asyncio.sleep(interval)


async def _embedded_userbot_loop(settings: Settings) -> None:
    """
    Optionally run the MTProto Telethon userbot inside the same single free web container.
    Requires TG_API_ID, TG_API_HASH, TG_SESSION_STRING, and ENGINE_INGEST_API_KEY.
    Never crashes the FastAPI web server on configuration or transient Telegram errors.
    """
    api_id = os.getenv("TG_API_ID", "").strip()
    api_hash = os.getenv("TG_API_HASH", "").strip()
    session_str = os.getenv("TG_SESSION_STRING", "").strip()
    if not api_id or not api_hash or not session_str:
        logger.warning(
            "EMBED_USERBOT=true but TG_API_ID/TG_API_HASH/TG_SESSION_STRING missing — skipping embedded userbot."
        )
        return

    # Give Uvicorn a few seconds to bind $PORT before the userbot calls /api/v1/sources
    await asyncio.sleep(8)
    port = os.getenv("PORT", "8000").strip() or "8000"
    if not os.getenv("ENGINE_BASE_URL", "").strip():
        os.environ["ENGINE_BASE_URL"] = f"http://127.0.0.1:{port}"

    from bots.userbot_forwarder import _load_env_config, _run_forwarder

    while True:
        try:
            cfg = _load_env_config()
            logger.info("Starting embedded MTProto userbot targeting %s", cfg["engine_base_url"])
            await _run_forwarder(cfg)
            logger.warning("Embedded userbot disconnected; restarting in 15s...")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Embedded userbot error (restarting in 30s): %s", exc)
            await asyncio.sleep(30)
            continue
        await asyncio.sleep(15)


def create_app(settings_override: Settings | None = None) -> FastAPI:
    settings = settings_override or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Auto-create tables for quick local SQLite runs; Postgres uses Alembic migrations.
        if settings_override is None and settings.database_url.startswith("sqlite"):
            Base.metadata.create_all(bind=get_engine())
        bg_tasks: list[asyncio.Task[None]] = []
        if settings_override is None:
            if settings.enable_outbox_sweeper:
                bg_tasks.append(asyncio.create_task(_outbox_sweeper_loop(settings, app.state.affiliate_converter)))
            if settings.render_external_url.strip():
                bg_tasks.append(asyncio.create_task(_keep_alive_loop(settings)))
            if settings.embed_userbot:
                bg_tasks.append(asyncio.create_task(_embedded_userbot_loop(settings)))
        try:
            yield
        finally:
            for t in bg_tasks:
                t.cancel()
            for t in bg_tasks:
                try:
                    await t
                except asyncio.CancelledError:
                    pass

    is_prod = settings.environment.lower() == "production"
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None if is_prod else "/docs",
        redoc_url=None if is_prod else "/redoc",
        openapi_url=None if is_prod else "/openapi.json",
    )

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if request.url.path.startswith("/admin") or request.url.path == "/":
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: https:; connect-src 'self'; frame-ancestors 'none'; "
                "base-uri 'self'; form-action 'self'; object-src 'none'",
            )
        if is_prod:
            response.headers.setdefault(
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains",
            )
        return response

    app.state.affiliate_converter = AffiliateConverter(settings)
    app.state.memory_dedup_cache = MemoryDedupCache(max_size=settings.memory_dedup_cache_size)

    app.include_router(v1_router)
    app.include_router(webhooks_router)

    static_dir = Path(__file__).parent / "static"

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse(url="/admin")

    @app.get("/admin", include_in_schema=False)
    def admin_dashboard() -> FileResponse:
        return FileResponse(static_dir / "admin.html", headers={"Cache-Control": "no-store"})

    @app.get("/health", tags=["system"])
    def health() -> dict[str, object]:
        return {
            "status": "ok",
            "environment": settings.environment,
            "affiliates": app.state.affiliate_converter.provider_status(),
        }

    return app


app = create_app()
