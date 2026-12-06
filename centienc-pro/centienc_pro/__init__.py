"""CentienC Pro — closed-source feature pack.

Loaded by centient at startup when a Pro license key is configured.
All Pro features (deep analytics, reports, visitor analytics, AI
insights) live only in this wheel; the open-source core contains no
Pro implementation code.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request

from . import license as _lic

logger = logging.getLogger("centienc_pro")

_db = None
_engine = None
_registered = False
_reval_task = None
_va_task = None


def _require_pro():
    """FastAPI dependency: 402 unless the license is currently valid."""
    if not _lic.is_active():
        raise HTTPException(
            status_code=402,
            detail={
                "error": "pro_required",
                "message": "This feature requires a CentienC Pro license.",
                "upgrade_url": "https://centienc.joshuagoth.com/#pricing",
            },
        )


def is_pro_active() -> bool:
    return _lic.is_active()


def license_status() -> dict:
    return _lic.status()


async def _revalidate_loop():
    while True:
        await asyncio.sleep(_lic.REVALIDATE_SECONDS)
        key = _lic.current_key()
        if key:
            try:
                await _lic.validate_key(key, force=True)
                logger.info("pro license revalidated: active=%s", _lic.is_active())
            except Exception as e:
                logger.warning("pro revalidation failed: %s", e)


async def _va_cleanup_loop():
    """Mirror of the core cleanup loop — kept here so core needs no VA code."""
    while True:
        try:
            await asyncio.sleep(3600)
            if _db is not None:
                await _db.va_cleanup()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning("va cleanup failed: %s", e)


async def register_pro(app: FastAPI, db: Any = None, engine: Any = None):
    """Entry point called by centient lifespan.

    Validates the configured license key, then mounts all Pro routers
    behind the _require_pro dependency. If no key is configured or the
    key is invalid, no Pro routes are registered.
    """
    global _db, _engine, _registered, _reval_task, _va_task
    _db, _engine = db, engine
    _lic._init(db)

    key = ""
    if db is not None:
        try:
            key = (await db.get_setting("pro_license_key") or "").strip()
        except Exception:
            key = ""
    if not key:
        logger.info("no pro_license_key configured — Pro features disabled")
        return False

    result = await _lic.validate_key(key, force=True)
    if not result.get("valid"):
        logger.warning("pro license invalid (%s) — Pro features disabled", result.get("error"))
        return False

    # init submodules with core handles
    from . import va, analytics, ai, engine_ext
    for mod in (va, analytics, ai):
        mod._init(db, engine)

    deps = [Depends(_require_pro)]
    app.include_router(va.app, dependencies=deps)
    app.include_router(analytics.app, dependencies=deps)
    app.include_router(ai.app, dependencies=deps)
    app.include_router(_pages_router(), dependencies=deps)

    _reval_task = asyncio.create_task(_revalidate_loop())
    _va_task = asyncio.create_task(_va_cleanup_loop())
    _registered = True
    logger.info("CentienC Pro activated (plan=%s)", _lic.status().get("plan"))
    return True


def _pages_router():
    from fastapi import APIRouter
    from fastapi.responses import FileResponse, RedirectResponse
    from pathlib import Path
    from centient.app import _require_auth

    r = APIRouter()
    tpl_dir = Path(__file__).parent / "templates"

    async def _guard(request: Request):
        if _db is not None:
            setup_done = await _db.get_setting("setup_complete", "false")
            if setup_done != "true":
                return RedirectResponse("/setup")
            auth_enabled = await _db.get_setting("auth_enabled", "false")
            if auth_enabled == "true":
                user = await _require_auth(request)
                if user is None:
                    return RedirectResponse("/login")
        return None

    @r.get("/reports")
    async def reports_page(request: Request):
        g = await _guard(request)
        if g is not None:
            return g
        return FileResponse(tpl_dir / "reports.html")

    @r.get("/visitors")
    async def visitors_page(request: Request):
        g = await _guard(request)
        if g is not None:
            return g
        return FileResponse(tpl_dir / "visitors.html")

    @r.get("/analytics")
    async def analytics_page(request: Request):
        g = await _guard(request)
        if g is not None:
            return g
        return FileResponse(tpl_dir / "analytics.html")

    return r


async def shutdown():
    for t in (_reval_task, _va_task):
        if t:
            t.cancel()
