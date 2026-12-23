"""CentienC — Main FastAPI application."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import ipaddress
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import asyncssh
import httpx
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .auth import (
    create_token,
    decode_token,
    get_jwt_secret,
    hash_password,
    set_jwt_secret,
    verify_password,
)
from .database import Database
from .monitors import MonitorEngine
from .notifications import send_notification, test_channel

logger = logging.getLogger("centient.app")

# ── GitHub Updates ─────────────────────────────────────────────────────────────
# Set GITHUB_TOKEN to a PAT with repo scope so /api/updates can fetch releases
# from a private repo.  Not required for public repos.
_GITHUB_TOKEN: str = os.getenv("GITHUB_TOKEN", "")


STATIC_DIR = Path(__file__).parent / "static"
TEMPLATE_DIR = Path(__file__).parent / "templates"

# ═══════════════════════════════════════════════════════════════════
#  Globals (set during lifespan)
# ═══════════════════════════════════════════════════════════════════
db: Database | None = None
engine: MonitorEngine | None = None

# WebSocket connection manager
_ws_clients: set[WebSocket] = set()
_ws_broadcast_task: asyncio.Task | None = None
_pro_task: Any = None


async def _build_overview_payload() -> dict[str, Any]:
    """Build the dashboard payload consistently for HTTP and WebSocket clients."""
    if engine is None or db is None:
        return {
            "servers": [],
            "services": [],
            "proxmox_nodes": [],
            "containers": [],
            "vms": [],
            "incidents": [],
            "settings": {
                "app_title": "CentienC",
                "theme": "dark",
                "auth_enabled": "false",
                "check_interval": "60",
            },
        }

    monitor_engine = engine
    database = db

    overview = monitor_engine.get_overview()
    settings = await database.get_all_settings()
    incidents = await database.get_recent_incidents(10)

    # Merge DB-sourced targets with cache so newly-added items appear immediately
    # (before the first monitoring cycle populates status_cache)
    for ttype, list_fn in [("server", database.list_servers),
                           ("service", database.list_services),
                           ("website", database.list_websites)]:
        key = ttype + "s" if ttype != "website" else "websites"
        cache_ids = {t["id"] for t in overview.get(key, [])}
        db_items = await list_fn()
        for item in db_items:
            if item["id"] not in cache_ids:
                cache = monitor_engine.status_cache.get(f"{ttype}:{item['id']}", {})
                item["status"] = cache.get("status", "unknown")
                item["response_time"] = cache.get("response_time")
                item["last_check"] = cache.get("last_check")
                item["host"] = item.get("ip_address") or item.get("hostname") or item.get("url", "")
                overview[key].append(item)

    db_pve_nodes = await database.list_proxmox_nodes()
    cache_ids = {n["id"] for n in overview.get("proxmox_nodes", [])}
    db_by_id = {node["id"]: node for node in db_pve_nodes}
    for cached in overview.get("proxmox_nodes", []):
        stored = db_by_id.get(cached["id"]) or {}
        cached.setdefault("host", stored.get("host"))
        cached.setdefault("port", stored.get("port"))
    for node in db_pve_nodes:
        if node["id"] not in cache_ids:
            cache = monitor_engine.status_cache.get(f"proxmox:{node['id']}", {})
            node["live_status"] = cache.get("status", "unknown")
            node["containers"] = cache.get("containers", [])
            node["vms"] = cache.get("vms", [])
            node["node_status"] = cache.get("node_status", {})
            node["last_update"] = cache.get("last_update")
            node["error"] = cache.get("error")
            # Raw rows hold the API token secret and SSH password; this
            # endpoint is public, so never return them.
            overview["proxmox_nodes"].append(_sanitize_proxmox_node(node))

    return {
        **overview,
        "settings": {
            "app_title": settings.get("app_title", "CentienC"),
            "theme": settings.get("theme", "dark"),
            "auth_enabled": settings.get("auth_enabled", "false"),
            "check_interval": settings.get("check_interval", "60"),
        },
        "incidents": incidents,
        "license": _pro_status(),
    }



def _pro_status() -> dict[str, Any]:
    """Public license/entitlement info embedded in overview + health."""
    try:
        import centienc_pro
        st = centienc_pro.license_status() if hasattr(centienc_pro, "license_status") else {}
        active = bool(st.get("active")) if st else centienc_pro.is_pro_active()
        return {"mode": "pro" if active else "free",
                "pro_features": active,
                "plan": st.get("plan"), "email": st.get("email"),
                "expires_at": st.get("expires_at")}
    except Exception:
        return {"mode": "free", "pro_features": False}


async def _ws_broadcast_loop() -> None:
    """Periodically push overview data to all connected WebSocket clients."""
    while True:
        try:
            await asyncio.sleep(5)
            if not _ws_clients or engine is None or db is None:
                continue
            overview = await _build_overview_payload()
            payload = json.dumps({
                "type": "overview",
                **overview,
            }, default=str)
            dead: set[WebSocket] = set()
            for ws in _ws_clients.copy():
                try:
                    await ws.send_text(payload)
                except Exception:
                    dead.add(ws)
            _ws_clients.difference_update(dead)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error("WS broadcast error: %s", e)


# ═══════════════════════════════════════════════════════════════════
#  Lifespan
# ═══════════════════════════════════════════════════════════════════
@asynccontextmanager
async def lifespan(application: FastAPI):
    global db, engine
    db = Database()
    await db.init()

    # Load or generate JWT secret from DB
    stored_secret = await db.get_setting("jwt_secret", "")
    if stored_secret:
        set_jwt_secret(stored_secret)
    else:
        secret = get_jwt_secret()
        await db.set_setting("jwt_secret", secret)

    # Ensure there is always at least one admin user (default: admin / changeme).
    # This runs on every startup so that headless installs and migrated databases
    # always have a usable login without going through the setup wizard.
    existing_users = await db.list_users()
    if not existing_users:
        default_hash = hash_password("changeme")
        await db.create_user("admin", default_hash, "admin")
        await db.update_settings({
            "auth_enabled": "true",
            "setup_complete": "true",
        })
        logger.info("Created default admin account (username: admin, password: changeme). Change this immediately.")

    engine = MonitorEngine(db)
    await engine.start()

    global _ws_broadcast_task, _pro_task
    _ws_broadcast_task = asyncio.create_task(_ws_broadcast_loop())
    _pro_task = await _try_register_pro(app, db, engine)

    logger.info("CentienC v%s started", __version__)
    yield
    if _ws_broadcast_task:
        _ws_broadcast_task.cancel()
    if _pro_task:
        try:
            from centienc_pro import shutdown as _pro_shutdown
            await _pro_shutdown()
        except Exception:
            pass
    await engine.stop()
    logger.info("CentienC shut down")


app = FastAPI(title="CentienC", version=__version__, lifespan=lifespan)

# Static files
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ═══════════════════════════════════════════════════════════════════
#  Helpers
# ═══════════════════════════════════════════════════════════════════

def _serve_template(name: str) -> HTMLResponse:
    """Serve an HTML template file."""
    path = TEMPLATE_DIR / name
    if not path.exists():
        raise HTTPException(404, f"Template not found: {name}")
    return HTMLResponse(path.read_text(encoding="utf-8"))


async def _require_auth(request: Request) -> dict[str, Any] | None:
    """Validate auth if enabled. Returns user payload or None for open access."""
    auth_enabled = await db.get_setting("auth_enabled", "false")
    if auth_enabled != "true":
        return {"sub": 0, "username": "admin", "role": "admin"}

    # Check cookie first, then Authorization header
    token = request.cookies.get("centient_token")
    if not token:
        auth_header = request.headers.get("authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]
    if not token:
        return None

    payload = decode_token(token)
    return payload


async def _require_auth_or_401(request: Request) -> dict[str, Any]:
    """Return user payload or raise 401."""
    user = await _require_auth(request)
    if user is None:
        raise HTTPException(401, "Authentication required")
    return user


async def _require_ws_auth(websocket: WebSocket) -> dict[str, Any] | None:
    """Validate auth for websocket routes when auth is enabled."""
    auth_enabled = await db.get_setting("auth_enabled", "false")
    if auth_enabled != "true":
        return {"sub": 0, "username": "admin", "role": "admin"}

    token = websocket.query_params.get("token")
    if not token:
        token = websocket.cookies.get("centient_token")
    if not token:
        return None
    return decode_token(token)


async def _fetch_vulnerability_summary(settings: dict[str, Any] | None = None) -> dict[str, int | str]:
    """Fetch vulnerability summary from a Jarvis API endpoint.

    This is best-effort and always returns a stable result shape.
    """
    settings = settings or {}
    base_candidates = [
        settings.get("jarvis_api_base_url", ""),
        os.getenv("JARVIS_API_BASE_URL", ""),
        "http://127.0.0.1:8787",
    ]

    default = {
        "total": 0,
        "active": 0,
        "critical": 0,
        "high": 0,
        "unreviewed": 0,
        "acknowledged": 0,
        "dismissed": 0,
        "fixed": 0,
        "source": "unavailable",
    }

    async with httpx.AsyncClient(timeout=3.0) as client:
        for base in base_candidates:
            if not base:
                continue
            url = f"{base.rstrip('/')}/api/deps/vulnerabilities"
            try:
                resp = await client.get(url)
                if resp.status_code != 200:
                    continue
                payload = resp.json()
                summary = payload.get("summary") or {}
                total = int(summary.get("total", 0) or 0)
                fixed = int(summary.get("fixed", 0) or 0)
                dismissed = int(summary.get("dismissed", 0) or 0)
                active = max(total - fixed - dismissed, 0)
                return {
                    "total": total,
                    "active": active,
                    "critical": int(summary.get("critical", 0) or 0),
                    "high": int(summary.get("high", 0) or 0),
                    "unreviewed": int(summary.get("unreviewed", 0) or 0),
                    "acknowledged": int(summary.get("acknowledged", 0) or 0),
                    "dismissed": dismissed,
                    "fixed": fixed,
                    "source": base,
                }
            except Exception:
                continue

    return default


# ═══════════════════════════════════════════════════════════════════
#  Page Routes
# ═══════════════════════════════════════════════════════════════════

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    setup_done = await db.get_setting("setup_complete", "false")
    if setup_done != "true":
        return RedirectResponse("/setup")
    auth_enabled = await db.get_setting("auth_enabled", "false")
    if auth_enabled == "true":
        user = await _require_auth(request)
        if user is None:
            return RedirectResponse("/login")
    return _serve_template("dashboard.html")


@app.get("/setup", response_class=HTMLResponse)
async def setup_page():
    setup_done = await db.get_setting("setup_complete", "false")
    if setup_done == "true":
        return RedirectResponse("/")
    return _serve_template("setup.html")


@app.get("/login", response_class=HTMLResponse)
async def login_page():
    auth_enabled = await db.get_setting("auth_enabled", "false")
    if auth_enabled != "true":
        return RedirectResponse("/")
    return _serve_template("login.html")


@app.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request):
    setup_done = await db.get_setting("setup_complete", "false")
    if setup_done != "true":
        return RedirectResponse("/setup")
    auth_enabled = await db.get_setting("auth_enabled", "false")
    if auth_enabled == "true":
        user = await _require_auth(request)
        if user is None:
            return RedirectResponse("/login")
    return _serve_template("admin.html")


@app.get("/map", response_class=HTMLResponse)
async def map_page(request: Request):
    setup_done = await db.get_setting("setup_complete", "false")
    if setup_done != "true":
        return RedirectResponse("/setup")
    auth_enabled = await db.get_setting("auth_enabled", "false")
    if auth_enabled == "true":
        user = await _require_auth(request)
        if user is None:
            return RedirectResponse("/login")
    return _serve_template("map.html")


@app.get("/tv", response_class=HTMLResponse)
async def tv_page(request: Request):
    setup_done = await db.get_setting("setup_complete", "false")
    if setup_done != "true":
        return RedirectResponse("/setup")
    auth_enabled = await db.get_setting("auth_enabled", "false")
    if auth_enabled == "true":
        user = await _require_auth(request)
        if user is None:
            return RedirectResponse("/login")
    return _serve_template("tv.html")


@app.get("/troubleshoot", response_class=HTMLResponse)
async def troubleshoot_page(request: Request):
    setup_done = await db.get_setting("setup_complete", "false")
    if setup_done != "true":
        return RedirectResponse("/setup")
    auth_enabled = await db.get_setting("auth_enabled", "false")
    if auth_enabled == "true":
        user = await _require_auth(request)
        if user is None:
            return RedirectResponse("/login")
    return _serve_template("troubleshoot.html")


@app.get("/updates", response_class=HTMLResponse)
async def updates_page(request: Request):
    setup_done = await db.get_setting("setup_complete", "false")
    if setup_done != "true":
        return RedirectResponse("/setup")
    auth_enabled = await db.get_setting("auth_enabled", "false")
    if auth_enabled == "true":
        user = await _require_auth(request)
        if user is None:
            return RedirectResponse("/login")
    return _serve_template("updates.html")



# ═══════════════════════════════════════════════════════════════════
#  WebSocket endpoint
# ═══════════════════════════════════════════════════════════════════

@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    _ws_clients.add(ws)
    try:
        # Send initial data immediately
        if engine and db:
            overview = await _build_overview_payload()
            await ws.send_text(json.dumps({
                "type": "overview",
                **overview,
            }, default=str))
        # Keep alive — client can send pings
        while True:
            msg = await ws.receive_text()
            if msg == "ping":
                await ws.send_text(json.dumps({"type": "pong"}))
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        _ws_clients.discard(ws)


# ═══════════════════════════════════════════════════════════════════
#  Setup API
# ═══════════════════════════════════════════════════════════════════

@app.post("/api/setup")
async def do_setup(request: Request):
    setup_done = await db.get_setting("setup_complete", "false")
    if setup_done == "true":
        raise HTTPException(400, "Setup already completed")

    body = await request.json()
    mode = body.get("mode", "open")  # "open" or "secured"

    if mode == "secured":
        username = body.get("username", "").strip()
        password = body.get("password", "")
        if not username or not password:
            raise HTTPException(400, "Username and password are required for secured mode")
        pw_hash = hash_password(password)
        await db.create_user(username, pw_hash, "admin")
        await db.set_setting("auth_enabled", "true")
    else:
        await db.set_setting("auth_enabled", "false")

    # Apply optional settings from wizard
    title = body.get("title", "CentienC")
    theme = body.get("theme", "dark")
    interval = str(body.get("check_interval", 60))

    await db.update_settings({
        "app_title": title,
        "theme": theme,
        "check_interval": interval,
        "setup_complete": "true",
    })

    result = {"ok": True, "message": "Setup complete", "mode": mode}

    if mode == "secured":
        user = await db.get_user(username)
        token = create_token(user["id"], user["username"], user["role"])
        response = JSONResponse(result)
        response.set_cookie("centient_token", token, httponly=True, samesite="lax", max_age=86400)
        return response

    return result


# ═══════════════════════════════════════════════════════════════════
#  Auth API
# ═══════════════════════════════════════════════════════════════════

@app.post("/api/auth/login")
async def login(request: Request):
    body = await request.json()
    username = body.get("username", "")
    password = body.get("password", "")

    user = await db.get_user(username)
    if not user or not verify_password(password, user["password_hash"]):
        raise HTTPException(401, "Invalid credentials")

    token = create_token(user["id"], user["username"], user["role"])
    response = JSONResponse({"ok": True, "token": token, "username": user["username"]})
    response.set_cookie("centient_token", token, httponly=True, samesite="lax", max_age=86400)
    return response


@app.post("/api/auth/logout")
async def logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie("centient_token")
    return response


@app.get("/api/auth/me")
async def auth_me(request: Request):
    user = await _require_auth_or_401(request)
    return {"ok": True, "user": {"id": user["sub"], "username": user["username"], "role": user.get("role", "admin")}}


# ═══════════════════════════════════════════════════════════════════
#  Overview / Dashboard API
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/overview")
async def api_overview(request: Request):
    await _require_auth_or_401(request)
    overview = await _build_overview_payload()
    return {
        "ok": True,
        **overview,
    }


# ═══════════════════════════════════════════════════════════════════
#  Server CRUD API
# ═══════════════════════════════════════════════════════════════════

def _sanitize_server(server: dict) -> dict:
    sanitized = dict(server)
    sanitized.pop("ssh_password", None)
    sanitized.pop("sudo_password", None)
    return sanitized


def _sanitize_proxmox_node(node: dict) -> dict:
    sanitized = dict(node)
    token_secret = sanitized.pop("token_secret", None)
    ssh_password = sanitized.pop("ssh_password", None)
    sanitized["has_token_secret"] = bool(token_secret)
    sanitized["has_ssh_password"] = bool(ssh_password)
    return sanitized

@app.get("/api/servers")
async def list_servers(request: Request):
    await _require_auth_or_401(request)
    servers = await db.list_servers()
    # Enrich with live status from cache
    for s in servers:
        cache = engine.status_cache.get(f"server:{s['id']}", {})
        s["live_status"] = cache.get("status", "unknown")
        s["response_time"] = cache.get("response_time")
    return {"ok": True, "servers": [_sanitize_server(s) for s in servers]}


@app.post("/api/servers")
async def add_server(request: Request):
    await _require_auth_or_401(request)
    body = await request.json()
    allowed = {"name", "hostname", "ip_address", "port", "type",
               "check_interval", "enabled",
               "ssh_user", "ssh_port", "ssh_key_path", "ssh_password",
               "sudo_password", "monitor_flags"}
    data = {k: v for k, v in body.items() if k in allowed}
    if not data.get("name") or not data.get("hostname"):
        raise HTTPException(400, "name and hostname are required")
    # Serialize monitor_flags dict to JSON string
    if "monitor_flags" in data and isinstance(data["monitor_flags"], dict):
        data["monitor_flags"] = json.dumps(data["monitor_flags"])
    sid = await db.add_server(data)

    # Auto-discover nginx sites if server has SSH credentials
    discovered_sites = []
    if data.get("ssh_user"):
        try:
            server = await db.get_server(sid)
            if server:
                sites = await engine.discover_nginx_sites(server)
                # Get existing website URLs to avoid duplicates
                existing = {w["url"].rstrip("/").lower() for w in await db.list_websites()}
                for site in sites:
                    if site["url"].rstrip("/").lower() not in existing:
                        wid = await db.add_website({
                            "name": site["name"],
                            "url": site["url"],
                            "server_id": sid,
                            "enabled": 1,
                        })
                        discovered_sites.append({"id": wid, **site})
        except Exception as e:
            logger.warning("Auto-discovery failed for server %d: %s", sid, e)

    # Populate live status + SSH metrics immediately so details show without
    # waiting for the next monitoring cycle.
    try:
        await engine.check_now("server", sid)
    except Exception as e:
        logger.warning("Immediate check failed for new server %d: %s", sid, e)

    return {"ok": True, "id": sid, "discovered_sites": discovered_sites}


@app.put("/api/servers/{server_id}")
async def update_server(server_id: int, request: Request):
    await _require_auth_or_401(request)
    body = await request.json()
    allowed = {"name", "hostname", "ip_address", "port", "type",
               "check_interval", "enabled",
               "ssh_user", "ssh_port", "ssh_key_path", "ssh_password",
               "sudo_password", "monitor_flags"}
    data = {k: v for k, v in body.items() if k in allowed}
    if "monitor_flags" in data and isinstance(data["monitor_flags"], dict):
        data["monitor_flags"] = json.dumps(data["monitor_flags"])
    ok = await db.update_server(server_id, data)
    if not ok:
        raise HTTPException(404, "Server not found")
    # Drop the cached SSH connection and stale metrics so new credentials
    # take effect on the next poll instead of reusing the old session.
    engine._ssh_conns.pop(server_id, None)
    engine.status_cache.pop(f"ssh:{server_id}", None)
    return {"ok": True}


@app.delete("/api/servers/{server_id}")
async def delete_server(server_id: int, request: Request):
    await _require_auth_or_401(request)
    ok = await db.delete_server(server_id)
    if not ok:
        raise HTTPException(404, "Server not found")
    # Clean cache
    engine.status_cache.pop(f"server:{server_id}", None)
    engine.status_cache.pop(f"ssh:{server_id}", None)
    engine._ssh_conns.pop(server_id, None)
    return {"ok": True}


@app.post("/api/servers/{server_id}/check")
async def check_server_now(server_id: int, request: Request):
    await _require_auth_or_401(request)
    result = await engine.check_now("server", server_id)
    return {"ok": True, **result}


@app.post("/api/servers/{server_id}/test-ssh")
async def test_ssh_connection(server_id: int, request: Request):
    """Test SSH connectivity to a server and return connection info or error."""
    await _require_auth_or_401(request)
    servers = await db.list_servers()
    server = next((s for s in servers if s["id"] == server_id), None)
    if not server:
        raise HTTPException(404, "Server not found")
    if not server.get("ssh_user"):
        return {"ok": False, "error": "No SSH credentials configured for this server."}
    try:
        conn = await engine._get_ssh_conn(server)
        result = await conn.run("echo ok && whoami && hostname", check=False)
        return {"ok": True, "output": result.stdout.strip()}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@app.post("/api/servers/generate-ssh-key")
async def generate_ssh_key(request: Request):
    """Generate an ed25519 SSH keypair for CentienC outgoing SSH connections.

    The keypair is created in the running user's ~/.ssh/ directory if it does
    not already exist.  Returns the public key so the admin can copy it into
    authorized_keys on monitored servers.
    """
    await _require_auth_or_401(request)
    import subprocess  # stdlib — already available

    home = Path.home()
    ssh_dir = home / ".ssh"
    key_path = ssh_dir / "id_ed25519"
    pub_path = ssh_dir / "id_ed25519.pub"

    if not key_path.exists():
        ssh_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        import socket
        comment = f"centienc@{socket.gethostname()}"
        proc = subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-f", str(key_path), "-N", "", "-C", comment],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            return {"ok": False, "error": proc.stderr.strip() or "ssh-keygen failed"}

    if not pub_path.exists():
        return {"ok": False, "error": "Key file not found after generation"}

    public_key = pub_path.read_text().strip()
    return {"ok": True, "public_key": public_key, "key_path": str(key_path)}


@app.get("/api/servers/{server_id}/history")
async def server_history(server_id: int, request: Request):
    await _require_auth_or_401(request)
    hours = int(request.query_params.get("hours", "24"))
    history = await db.get_history("server", server_id, hours=hours)
    uptime = await db.get_uptime("server", server_id, hours=hours)
    return {"ok": True, "history": history, "uptime_pct": round(uptime, 2)}


# ═══════════════════════════════════════════════════════════════════
#  Proxmox Nodes CRUD API
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/proxmox")
async def list_proxmox_nodes(request: Request):
    await _require_auth_or_401(request)
    nodes = await db.list_proxmox_nodes()
    # Enrich with live cache data
    for n in nodes:
        cache = engine.status_cache.get(f"proxmox:{n['id']}", {})
        n["live_status"] = cache.get("status", "unknown")
        n["containers"] = cache.get("containers", [])
        n["vms"] = cache.get("vms", [])
        n["node_status"] = cache.get("node_status", {})
        n["last_update"] = cache.get("last_update")
        n["error"] = cache.get("error")
    return {"ok": True, "nodes": [_sanitize_proxmox_node(n) for n in nodes]}


@app.post("/api/proxmox")
async def add_proxmox_node(request: Request):
    await _require_auth_or_401(request)
    body = await request.json()
    allowed = {"name", "host", "port", "node", "user", "token_id", "token_secret",
               "verify_ssl", "check_interval", "enabled",
               "ssh_port", "ssh_user", "ssh_password", "ssh_key_path"}
    data = {k: v for k, v in body.items() if k in allowed}

    # Smart-parse: if user field contains "!" and token_id is empty,
    # split "user!tokenname" into separate user and token_id fields.
    user_val = str(data.get("user", "")).strip()
    token_id_val = str(data.get("token_id", "")).strip()
    if "!" in user_val and not token_id_val:
        parts = user_val.split("!", 1)
        data["user"] = parts[0]
        data["token_id"] = parts[1]

    required = {"name", "host", "user", "token_id", "token_secret"}
    missing = required - set(data.keys())
    if missing:
        raise HTTPException(400, f"Required fields missing: {', '.join(missing)}")
    nid = await db.add_proxmox_node(data)
    return {"ok": True, "id": nid}


@app.put("/api/proxmox/{node_id}")
async def update_proxmox_node(node_id: int, request: Request):
    await _require_auth_or_401(request)
    body = await request.json()
    allowed = {"name", "host", "port", "node", "user", "token_id", "token_secret",
               "verify_ssl", "check_interval", "enabled",
               "ssh_port", "ssh_user", "ssh_password", "ssh_key_path"}
    data = {k: v for k, v in body.items() if k in allowed}
    if data.get("token_secret") in (None, ""):
        data.pop("token_secret", None)
    if data.get("token_id") in (None, ""):
        data.pop("token_id", None)
    if data.get("ssh_password") in (None, ""):
        data.pop("ssh_password", None)
    ok = await db.update_proxmox_node(node_id, data)
    if not ok:
        raise HTTPException(404, "Proxmox node not found")
    return {"ok": True}


@app.delete("/api/proxmox/{node_id}")
async def delete_proxmox_node(node_id: int, request: Request):
    await _require_auth_or_401(request)
    ok = await db.delete_proxmox_node(node_id)
    if not ok:
        raise HTTPException(404, "Proxmox node not found")
    engine.status_cache.pop(f"proxmox:{node_id}", None)
    return {"ok": True}


@app.post("/api/proxmox/{node_id}/refresh")
async def refresh_proxmox_node(node_id: int, request: Request):
    await _require_auth_or_401(request)
    node = await db.get_proxmox_node(node_id)
    if not node:
        raise HTTPException(404, "Proxmox node not found")
    await engine._poll_proxmox(node)
    cache = engine.status_cache.get(f"proxmox:{node_id}", {})
    return {"ok": True, **cache}


@app.websocket("/api/terminal/{node_id}/{vmid}")
async def terminal_websocket(websocket: WebSocket, node_id: int, vmid: int):
    """Interactive terminal websocket via SSH to Proxmox host and pct/qm shell."""
    user = await _require_ws_auth(websocket)
    if user is None:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    conn: asyncssh.SSHClientConnection | None = None
    process: asyncssh.SSHClientProcess | None = None

    try:
        node = await db.get_proxmox_node(node_id)
        if not node:
            await websocket.send_json({"type": "error", "message": "Proxmox node not found"})
            await websocket.close(code=1008)
            return

        ssh_host = node.get("host")
        ssh_port = int(node.get("ssh_port") or 22)
        ssh_user = node.get("ssh_user") or "root"
        ssh_password = node.get("ssh_password")
        ssh_key_path = node.get("ssh_key_path")

        connect_kwargs: dict[str, Any] = {
            "host": ssh_host,
            "port": ssh_port,
            "username": ssh_user,
            "known_hosts": None,
        }
        if ssh_key_path:
            connect_kwargs["client_keys"] = [ssh_key_path]
        if ssh_password:
            connect_kwargs["password"] = ssh_password

        conn = await asyncssh.connect(**connect_kwargs)

        vm_type = websocket.query_params.get("vm_type", "lxc").lower()
        if vm_type == "qemu":
            command = f"qm terminal {vmid}"
        else:
            command = f"pct enter {vmid}"

        process = await conn.create_process(command, term_type="xterm-256color", term_size=(24, 80))
        await websocket.send_json({"type": "connected", "node_id": node_id, "vmid": vmid, "vm_type": vm_type})

        async def stream_output(reader: asyncssh.SSHReader):
            while not reader.at_eof():
                chunk = await reader.read(4096)
                if not chunk:
                    break
                await websocket.send_json({"type": "output", "data": chunk})

        async def accept_input():
            while True:
                message = await websocket.receive_text()
                try:
                    payload = json.loads(message)
                except Exception:
                    continue
                if payload.get("type") == "input" and process:
                    process.stdin.write(payload.get("data", ""))

        tasks = [
            asyncio.create_task(stream_output(process.stdout)),
            asyncio.create_task(stream_output(process.stderr)),
            asyncio.create_task(accept_input()),
            asyncio.create_task(process.wait()),
        ]

        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()

        exit_status = None
        for task in done:
            try:
                result = task.result()
                if isinstance(result, int):
                    exit_status = result
            except Exception:
                pass

        await websocket.send_json({"type": "exit", "code": exit_status})
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.warning("Terminal websocket error for node=%s vmid=%s: %s", node_id, vmid, exc)
        try:
            await websocket.send_json({"type": "error", "message": str(exc)})
        except Exception:
            pass
    finally:
        try:
            if process:
                process.close()
        except Exception:
            pass
        try:
            if conn:
                conn.close()
                await conn.wait_closed()
        except Exception:
            pass


# ═══════════════════════════════════════════════════════════════════
#  Service CRUD API
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/services")
async def list_services(request: Request):
    await _require_auth_or_401(request)
    services = await db.list_services()
    for s in services:
        cache = engine.status_cache.get(f"service:{s['id']}", {})
        s["live_status"] = cache.get("status", "unknown")
        s["response_time"] = cache.get("response_time")
    return {"ok": True, "services": services}


@app.post("/api/services")
async def add_service(request: Request):
    await _require_auth_or_401(request)
    body = await request.json()
    allowed = {"name", "server_id", "type", "host", "port", "check_interval", "timeout", "enabled"}
    data = {k: v for k, v in body.items() if k in allowed}
    if not data.get("name") or not data.get("host") or not data.get("port"):
        raise HTTPException(400, "name, host and port are required")
    sid = await db.add_service(data)
    return {"ok": True, "id": sid}


@app.put("/api/services/{service_id}")
async def update_service(service_id: int, request: Request):
    await _require_auth_or_401(request)
    body = await request.json()
    allowed = {"name", "server_id", "type", "host", "port", "check_interval", "timeout", "enabled"}
    data = {k: v for k, v in body.items() if k in allowed}
    ok = await db.update_service(service_id, data)
    if not ok:
        raise HTTPException(404, "Service not found")
    return {"ok": True}


@app.delete("/api/services/{service_id}")
async def delete_service(service_id: int, request: Request):
    await _require_auth_or_401(request)
    ok = await db.delete_service(service_id)
    if not ok:
        raise HTTPException(404, "Service not found")
    engine.status_cache.pop(f"service:{service_id}", None)
    return {"ok": True}


@app.post("/api/services/{service_id}/check")
async def check_service_now(service_id: int, request: Request):
    await _require_auth_or_401(request)
    result = await engine.check_now("service", service_id)
    return {"ok": True, **result}


@app.get("/api/services/{service_id}/history")
async def service_history(service_id: int, request: Request):
    await _require_auth_or_401(request)
    hours = int(request.query_params.get("hours", "24"))
    history = await db.get_history("service", service_id, hours=hours)
    uptime = await db.get_uptime("service", service_id, hours=hours)
    return {"ok": True, "history": history, "uptime_pct": round(uptime, 2)}


# ═══════════════════════════════════════════════════════════════════
#  Website CRUD API
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/websites")
async def list_websites(request: Request):
    await _require_auth_or_401(request)
    websites = await db.list_websites()
    for w in websites:
        cache = engine.status_cache.get(f"website:{w['id']}", {})
        w["live_status"] = cache.get("status", "unknown")
        w["response_time"] = cache.get("response_time")
        w["status_code"] = cache.get("status_code")
    return {"ok": True, "websites": websites}


@app.post("/api/websites")
async def add_website(request: Request):
    await _require_auth_or_401(request)
    body = await request.json()
    allowed = {"name", "url", "method", "expected_status", "check_interval", "timeout", "follow_redirects", "verify_ssl", "enabled", "server_id", "log_path"}
    data = {k: v for k, v in body.items() if k in allowed}
    if not data.get("name") or not data.get("url"):
        raise HTTPException(400, "name and url are required")
    # Normalize: null server_id means basic monitor (no SSH)
    if data.get("server_id") in (None, "", 0, "null"):
        data["server_id"] = None
        data["log_path"] = None
    wid = await db.add_website(data)
    return {"ok": True, "id": wid}


@app.put("/api/websites/{website_id}")
async def update_website(website_id: int, request: Request):
    await _require_auth_or_401(request)
    body = await request.json()
    allowed = {"name", "url", "method", "expected_status", "check_interval", "timeout", "follow_redirects", "verify_ssl", "enabled", "server_id", "log_path"}
    data = {k: v for k, v in body.items() if k in allowed}
    if data.get("server_id") in (None, "", 0, "null"):
        data["server_id"] = None
        data["log_path"] = None
    ok = await db.update_website(website_id, data)
    if not ok:
        raise HTTPException(404, "Website not found")
    return {"ok": True}


@app.delete("/api/websites/{website_id}")
async def delete_website(website_id: int, request: Request):
    await _require_auth_or_401(request)
    ok = await db.delete_website(website_id)
    if not ok:
        raise HTTPException(404, "Website not found")
    engine.status_cache.pop(f"website:{website_id}", None)
    return {"ok": True}


@app.post("/api/websites/{website_id}/check")
async def check_website_now(website_id: int, request: Request):
    await _require_auth_or_401(request)
    result = await engine.check_now("website", website_id)
    return {"ok": True, **result}


@app.get("/api/websites/{website_id}/history")
async def website_history(website_id: int, request: Request):
    await _require_auth_or_401(request)
    hours = int(request.query_params.get("hours", "24"))
    history = await db.get_history("website", website_id, hours=hours)
    uptime = await db.get_uptime("website", website_id, hours=hours)
    return {"ok": True, "history": history, "uptime_pct": round(uptime, 2)}


@app.get("/api/websites/{website_id}/detail")
async def website_detail(website_id: int, request: Request):
    """Drill-down view for a website with SSH log access.

    Returns traffic stats, top pages, status codes, recent requests,
    and server system metrics — similar to the unified monitor drill-down.
    """
    await _require_auth_or_401(request)
    website = await db.get_website(website_id)
    if not website:
        raise HTTPException(404, "Website not found")

    minutes = int(request.query_params.get("minutes", "5"))
    result: dict[str, Any] = {
        "ok": True,
        "website": website,
        "has_logs": False,
        "drilldown_reason": None,
    }

    # Always include the latest website status + basic uptime trend.
    cache = engine.status_cache.get(f"website:{website_id}", {}) if engine else {}
    result["live"] = {
        "status": cache.get("status", "unknown"),
        "response_time": cache.get("response_time"),
        "status_code": cache.get("status_code"),
        "details": cache.get("details"),
        "last_check": cache.get("last_check"),
    }
    uptime_24h = await db.get_uptime("website", website_id, hours=24)
    recent_history = await db.get_history("website", website_id, hours=6)
    result["uptime_pct_24h"] = round(uptime_24h, 2)
    result["recent_checks"] = recent_history[-50:]

    # If website is linked to a server, fetch SSH log data
    server_id = website.get("server_id")
    if not server_id:
        result["drilldown_reason"] = "Website is not linked to a server."
        return result

    servers = await db.list_servers()
    server = next((s for s in servers if s["id"] == server_id), None)
    if not server or not server.get("ssh_user"):
        result["drilldown_reason"] = "Linked server is missing SSH credentials."
        return result

    try:
        from centienc_pro import engine_ext
    except ImportError:
        result["drilldown_reason"] = "Site analytics require a CentienC Pro license."
        return result
    try:
        detail = await engine_ext.get_site_detail(engine, server, website, minutes=minutes)
        result["has_logs"] = True
        result.update(detail)
    except Exception as exc:
        logger.warning("Site detail failed for website %d: %s", website_id, exc)
        result["drilldown_reason"] = str(exc)
        result["error"] = str(exc)

    return result


@app.post("/api/servers/{server_id}/detect-web-server")
async def detect_web_server(server_id: int, request: Request):
    """Auto-detect web server type and log paths on a server.

    Optional query param ``url`` — used to score the best log-path suggestion
    for a specific website URL (e.g. ``?url=https://joshuagoth.com``).
    """
    await _require_auth_or_401(request)
    url = request.query_params.get("url", "")
    url_host = url.replace("https://", "").replace("http://", "").split("/")[0].lower() if url else ""
    servers = await db.list_servers()
    server = next((s for s in servers if s["id"] == server_id), None)
    if not server:
        raise HTTPException(404, "Server not found")
    if not server.get("ssh_user"):
        raise HTTPException(400, "Server has no SSH credentials")

    try:
        result = await engine.detect_web_server(server, url_host=url_host)
        return {"ok": True, **result}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


# ═══════════════════════════════════════════════════════════════════
#  Settings API
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/settings")
async def get_settings(request: Request):
    await _require_auth_or_401(request)
    settings = await db.get_all_settings()
    # Remove sensitive keys
    settings.pop("jwt_secret", None)
    return {"ok": True, "settings": settings}


@app.put("/api/settings")
async def update_settings(request: Request):
    await _require_auth_or_401(request)
    body = await request.json()
    safe_keys = {"app_title", "theme", "check_interval", "retention_days",
                 "notifications_enabled", "auth_enabled"}
    data = {k: str(v) for k, v in body.items() if k in safe_keys}
    await db.update_settings(data)
    return {"ok": True}


# ═══════════════════════════════════════════════════════════════════
#  Users API
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/users")
async def list_users(request: Request):
    user = await _require_auth_or_401(request)
    users = await db.list_users()
    return {"ok": True, "users": users}


@app.post("/api/users")
async def add_user(request: Request):
    await _require_auth_or_401(request)
    body = await request.json()
    username = body.get("username", "").strip()
    password = body.get("password", "")
    role = body.get("role", "admin")
    if not username or not password:
        raise HTTPException(400, "username and password are required")
    existing = await db.get_user(username)
    if existing:
        raise HTTPException(409, "User already exists")
    pw_hash = hash_password(password)
    uid = await db.create_user(username, pw_hash, role)
    return {"ok": True, "id": uid}


@app.put("/api/users/{user_id}")
async def update_user(user_id: int, request: Request):
    await _require_auth_or_401(request)
    body = await request.json()
    fields = {}
    if "username" in body:
        fields["username"] = body["username"].strip()
    if "password" in body and body["password"]:
        fields["password_hash"] = hash_password(body["password"])
    if "role" in body:
        fields["role"] = body["role"]
    if not fields:
        raise HTTPException(400, "No fields to update")
    ok = await db.update_user(user_id, **fields)
    if not ok:
        raise HTTPException(404, "User not found")
    return {"ok": True}


@app.delete("/api/users/{user_id}")
async def delete_user(user_id: int, request: Request):
    cur = await _require_auth_or_401(request)
    if str(cur["sub"]) == str(user_id):
        raise HTTPException(400, "Cannot delete yourself")
    ok = await db.delete_user(user_id)
    if not ok:
        raise HTTPException(404, "User not found")
    return {"ok": True}


# ═══════════════════════════════════════════════════════════════════
#  Notification Channels API
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/notifications")
async def list_channels(request: Request):
    await _require_auth_or_401(request)
    channels = await db.list_channels()
    return {"ok": True, "channels": channels}


@app.post("/api/notifications")
async def add_channel(request: Request):
    await _require_auth_or_401(request)
    body = await request.json()
    allowed = {"type", "name", "config", "enabled"}
    data = {k: v for k, v in body.items() if k in allowed}
    if not data.get("type") or not data.get("name") or not data.get("config"):
        raise HTTPException(400, "type, name and config are required")
    cid = await db.add_channel(data)
    return {"ok": True, "id": cid}


@app.put("/api/notifications/{channel_id}")
async def update_channel(channel_id: int, request: Request):
    await _require_auth_or_401(request)
    body = await request.json()
    allowed = {"type", "name", "config", "enabled"}
    data = {k: v for k, v in body.items() if k in allowed}
    ok = await db.update_channel(channel_id, data)
    if not ok:
        raise HTTPException(404, "Channel not found")
    return {"ok": True}


@app.delete("/api/notifications/{channel_id}")
async def delete_channel(channel_id: int, request: Request):
    await _require_auth_or_401(request)
    ok = await db.delete_channel(channel_id)
    if not ok:
        raise HTTPException(404, "Channel not found")
    return {"ok": True}


@app.post("/api/notifications/{channel_id}/test")
async def test_notification(channel_id: int, request: Request):
    await _require_auth_or_401(request)
    channels = await db.list_channels()
    channel = next((c for c in channels if c["id"] == channel_id), None)
    if not channel:
        raise HTTPException(404, "Channel not found")
    result = await test_channel(channel)
    return result


# ═══════════════════════════════════════════════════════════════════
#  Incidents API
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/incidents")
async def list_incidents(request: Request):
    await _require_auth_or_401(request)
    limit = int(request.query_params.get("limit", "50"))
    incidents = await db.get_recent_incidents(limit)
    return {"ok": True, "incidents": incidents}


@app.patch("/api/incidents/{incident_id}/resolve")
async def resolve_incident_by_id(incident_id: int, request: Request):
    await _require_auth_or_401(request)
    resolved = await db.resolve_incident_by_id(incident_id)
    if not resolved:
        return JSONResponse({"ok": False, "error": "Incident not found or already resolved"}, status_code=404)
    return {"ok": True}


# ═══════════════════════════════════════════════════════════════════
#  Push Token Registration (Expo Push Notifications)
# ═══════════════════════════════════════════════════════════════════

@app.post("/api/push-tokens")
async def register_push_token(request: Request):
    """Register an Expo push token for this device."""
    await _require_auth_or_401(request)
    body = await request.json()
    token = body.get("token", "").strip()
    if not token or not token.startswith("ExponentPushToken["):
        raise HTTPException(400, "Valid Expo push token required")
    device_name = body.get("device_name", "")
    platform = body.get("platform", "ios")
    tid = await db.add_push_token(token, device_name, platform)
    return {"ok": True, "id": tid}


@app.delete("/api/push-tokens")
async def unregister_push_token(request: Request):
    """Remove an Expo push token (device unregister)."""
    await _require_auth_or_401(request)
    body = await request.json()
    token = body.get("token", "").strip()
    if not token:
        raise HTTPException(400, "token is required")
    ok = await db.remove_push_token(token)
    return {"ok": ok}


@app.get("/api/push-tokens")
async def list_push_tokens(request: Request):
    """List all registered push tokens."""
    await _require_auth_or_401(request)
    tokens = await db.list_push_tokens()
    return {"ok": True, "tokens": tokens}


@app.post("/api/push-tokens/test")
async def test_push(request: Request):
    """Send a test push to all registered devices."""
    await _require_auth_or_401(request)
    from .notifications import _send_expo_push
    await _send_expo_push(db, "test", "Test Notification", "up", "Push notifications are working!")
    return {"ok": True, "message": "Test push sent to all registered devices"}


# ═══════════════════════════════════════════════════════════════════
#  Updates / GitHub releases (no auth — public data)
# ═══════════════════════════════════════════════════════════════════

_updates_cache: dict[str, Any] = {"ts": 0.0, "data": None}
_UPDATES_TTL = 300  # cache for 5 minutes

@app.get("/api/updates")
async def api_updates():
    """Proxy GitHub releases for the /updates page (no auth required)."""
    import time
    now = time.monotonic()
    if _updates_cache["data"] and now - _updates_cache["ts"] < _UPDATES_TTL:
        return _updates_cache["data"]
    try:
        gh_headers: dict[str, str] = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if _GITHUB_TOKEN:
            gh_headers["Authorization"] = f"Bearer {_GITHUB_TOKEN}"
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                "https://api.github.com/repos/JoshuaMGoth/centienc/releases",
                headers=gh_headers,
            )
        if resp.status_code == 404:
            hint = " (repo is private — set GITHUB_TOKEN env var)" if not _GITHUB_TOKEN else ""
            return {"ok": False, "error": f"GitHub returned 404{hint}"}
        if resp.status_code != 200:
            return {"ok": False, "error": f"GitHub returned {resp.status_code}"}
        releases = resp.json()
        result: dict[str, Any] = {
            "ok": True,
            "releases": [
                {
                    "tag_name": r.get("tag_name"),
                    "name": r.get("name"),
                    "published_at": r.get("published_at"),
                    "body": r.get("body"),
                    "html_url": r.get("html_url"),
                    "prerelease": r.get("prerelease", False),
                }
                for r in releases
            ],
        }
        _updates_cache["ts"] = now
        _updates_cache["data"] = result
        return result
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


# ═══════════════════════════════════════════════════════════════════
#  Status Pages (public uptime pages + badges)
# ═══════════════════════════════════════════════════════════════════

_SP_TYPES = {"server", "service", "website"}


def _sp_slugify(title: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "status"
    return f"{base}-{secrets.token_hex(3)}"


async def _sp_resolve_targets(targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve stored target refs into public-safe status entries."""
    names: dict[str, dict[int, str]] = {}
    for ttype, listing in (("server", db.list_servers), ("service", db.list_services), ("website", db.list_websites)):
        try:
            names[ttype] = {r["id"]: r.get("name") or r.get("url") or str(r["id"]) for r in await listing()}
        except Exception:
            names[ttype] = {}
    out = []
    for t in targets or []:
        ttype = str(t.get("type", ""))
        try:
            tid = int(t.get("id"))
        except (TypeError, ValueError):
            continue
        if ttype not in _SP_TYPES:
            continue
        cache = (engine.status_cache.get(f"{ttype}:{tid}") or {}) if engine else {}
        status = cache.get("status", "unknown")
        entry = {
            "type": ttype,
            "id": tid,
            "key": f"{ttype}-{tid}",
            "name": names.get(ttype, {}).get(tid, f"{ttype} #{tid}"),
            "status": status,
            "response_time": cache.get("response_time"),
            "status_code": cache.get("status_code"),
            "last_check": cache.get("last_check"),
            "ssl_days": cache.get("ssl_days"),
        }
        try:
            entry["uptime_30d"] = round(await db.get_uptime(ttype, tid, hours=24 * 30), 2)
            entry["uptime_90d"] = round(await db.get_uptime(ttype, tid, hours=24 * 90), 2)
        except Exception:
            entry["uptime_30d"] = None
            entry["uptime_90d"] = None
        try:
            daily = await db.get_daily_summary(ttype, tid, days=90)
            entry["daily"] = [
                {"day": r["day"], "uptime": round(r["uptime_pct"], 1)} for r in daily
            ]
        except Exception:
            entry["daily"] = []
        out.append(entry)
    return out


@app.get("/api/status-pages")
async def sp_list_api(request: Request):
    await _require_auth_or_401(request)
    return {"ok": True, "pages": await db.sp_list()}


@app.post("/api/status-pages")
async def sp_create_api(request: Request):
    await _require_auth_or_401(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    title = str(body.get("title", "")).strip()[:120]
    targets = body.get("targets") or []
    if not title or not isinstance(targets, list):
        raise HTTPException(400, "title and targets are required")
    clean = [{"type": str(t.get("type")), "id": int(t.get("id"))}
             for t in targets if isinstance(t, dict) and str(t.get("type")) in _SP_TYPES]
    slug = _sp_slugify(title)
    pid = await db.sp_add(slug, title, clean)
    return {"ok": True, "id": pid, "slug": slug}


@app.put("/api/status-pages/{pid}")
async def sp_update_api(pid: int, request: Request):
    await _require_auth_or_401(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    data: dict[str, Any] = {}
    if "title" in body:
        data["title"] = str(body["title"])[:120]
    if "targets" in body and isinstance(body["targets"], list):
        data["targets"] = [{"type": str(t.get("type")), "id": int(t.get("id"))}
                           for t in body["targets"]
                           if isinstance(t, dict) and str(t.get("type")) in _SP_TYPES]
    if not data:
        raise HTTPException(400, "Nothing to update")
    await db.sp_update(pid, data)
    return {"ok": True}


@app.delete("/api/status-pages/{pid}")
async def sp_delete_api(pid: int, request: Request):
    await _require_auth_or_401(request)
    await db.sp_delete(pid)
    return {"ok": True}


@app.get("/status/{slug}", response_class=HTMLResponse)
async def status_page(slug: str, request: Request):
    page = await db.sp_get_by_slug(slug)
    if not page:
        raise HTTPException(404, "Status page not found")
    return _serve_template("status.html")


@app.get("/api/status/{slug}")
async def status_data(slug: str):
    """Public status feed — uptime only, no analytics."""
    page = await db.sp_get_by_slug(slug)
    if not page:
        raise HTTPException(404, "Status page not found")
    targets = await _sp_resolve_targets(page.get("targets") or [])
    states = {t["status"] for t in targets}
    if not targets:
        overall = "nodata"
    elif "down" in states:
        overall = "down"
    elif "warning" in states or "unknown" in states:
        overall = "degraded"
    else:
        overall = "operational"
    return {
        "ok": True,
        "title": page["title"],
        "overall": overall,
        "generated_at": int(time.time()),
        "targets": targets,
    }


def _badge_svg(left: str, right: str, color: str) -> str:
    """Shields.io-style flat badge."""
    lw = len(left) * 7 + 12
    rw = len(right) * 7 + 12
    w = lw + rw
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="20" '
        f'role="img" aria-label="{left}: {right}">'
        f'<linearGradient id="s" x2="0" y2="100%"><stop offset="0" stop-color="#bbb" stop-opacity=".1"/>'
        f'<stop offset="1" stop-opacity=".1"/></linearGradient>'
        f'<clipPath id="r"><rect width="{w}" height="20" rx="3" fill="#fff"/></clipPath>'
        f'<g clip-path="url(#r)"><rect width="{lw}" height="20" fill="#555"/>'
        f'<rect x="{lw}" width="{rw}" height="20" fill="{color}"/>'
        f'<rect width="{w}" height="20" fill="url(#s)"/></g>'
        f'<g fill="#fff" text-anchor="middle" font-family="Verdana,Geneva,sans-serif" font-size="11">'
        f'<text x="{lw/2:.0f}" y="15" fill="#fff">{left}</text>'
        f'<text x="{lw + rw/2:.0f}" y="15">{right}</text></g></svg>'
    )


_BADGE_COLORS = {"operational": "#4c1", "up": "#4c1", "degraded": "#dfb317",
                 "warning": "#dfb317", "down": "#e05d44", "unknown": "#9f9f9f",
                 "nodata": "#9f9f9f"}


@app.get("/badge/{slug}.svg")
async def badge_overall(slug: str):
    from fastapi.responses import Response
    page = await db.sp_get_by_slug(slug)
    if not page:
        raise HTTPException(404)
    targets = await _sp_resolve_targets(page.get("targets") or [])
    states = {t["status"] for t in targets}
    if not targets:
        overall = "nodata"
    elif "down" in states:
        overall = "down"
    elif "warning" in states or "unknown" in states:
        overall = "degraded"
    else:
        overall = "operational"
    label = {"operational": "up", "down": "down", "degraded": "degraded",
             "nodata": "no data"}[overall]
    svg = _badge_svg("status", label, _BADGE_COLORS.get(overall, "#9f9f9f"))
    return Response(svg, media_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=60"})


@app.get("/badge/{slug}/{target_key}.svg")
async def badge_target(slug: str, target_key: str):
    from fastapi.responses import Response
    page = await db.sp_get_by_slug(slug)
    if not page:
        raise HTTPException(404)
    targets = await _sp_resolve_targets(page.get("targets") or [])
    t = next((x for x in targets if x["key"] == target_key), None)
    if not t:
        raise HTTPException(404)
    st = t["status"] if t["status"] in ("up", "down", "warning") else "unknown"
    label = {"up": "up", "down": "down", "warning": "warn", "unknown": "unknown"}[st]
    name = t["name"][:18]
    svg = _badge_svg(name, label, _BADGE_COLORS.get(st, "#9f9f9f"))
    return Response(svg, media_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=60"})



# ═══════════════════════════════════════════════════════════════════
#  Pro License — key activation, wheel auto-install, status
# ═══════════════════════════════════════════════════════════════════

_LICENSE_SERVER = os.environ.get(
    "CENTIENT_LICENSE_URL", "https://centienc.joshuagoth.com/license"
).rstrip("/")


async def _try_register_pro(application, db_, engine_) -> bool:
    """Load the closed-source centienc-pro wheel if installed + licensed."""
    try:
        import centienc_pro
        return bool(await centienc_pro.register_pro(application, db=db_, engine=engine_))
    except ImportError:
        return False
    except Exception as exc:
        logger.warning("centienc_pro registration failed: %s", exc)
        return False


def _schedule_restart() -> None:
    """Restart the app via PM2/systemd/SIGHUP after a wheel install."""
    import subprocess
    import sys

    async def _do_restart():
        await asyncio.sleep(1)
        try:
            for name in ("centienc", "centient"):
                r = subprocess.run(["pm2", "reload", name, "--update-env"],
                                   capture_output=True, timeout=15)
                if r.returncode == 0:
                    return
        except Exception:
            pass
        try:
            for svc in ("centienc", "centient"):
                r = subprocess.run(["sudo", "systemctl", "restart", svc],
                                   capture_output=True, timeout=10)
                if r.returncode == 0:
                    return
        except Exception:
            pass
        import signal
        os.kill(os.getpid(), signal.SIGHUP)

    asyncio.create_task(_do_restart())


async def _install_pro_wheel(key: str) -> tuple[bool, str]:
    """Download the pro wheel from the license server and pip-install it."""
    import subprocess
    import sys
    import tempfile

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            r = await client.get(f"{_LICENSE_SERVER}/pro-wheel/{key}")
            if r.status_code != 200:
                return False, f"wheel download failed (HTTP {r.status_code})"
            wheel_bytes = r.content
            cd = r.headers.get("content-disposition", "")
            fname = ""
            if "filename=" in cd:
                fname = cd.split("filename=")[-1].strip().strip('"')
    except Exception as exc:
        return False, f"wheel download error: {exc}"

    if b"PK" not in wheel_bytes[:4]:
        return False, "license server returned an unexpected payload"
    if not fname.endswith(".whl") or fname.count("-") < 4:
        fname = "centienc_pro-0.0.0-py3-none-any.whl"
    wheel_path = os.path.join(tempfile.gettempdir(), fname)
    with open(wheel_path, "wb") as fh:
        fh.write(wheel_bytes)
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--no-cache-dir", wheel_path],
            capture_output=True, text=True, timeout=300,
        )
        if proc.returncode != 0:
            return False, (proc.stderr or "pip install failed")[-400:]
        return True, "installed"
    except subprocess.TimeoutExpired:
        return False, "pip install timed out"
    finally:
        try:
            os.unlink(wheel_path)
        except OSError:
            pass


@app.get("/api/license/status")
async def license_status_api(request: Request):
    await _require_auth_or_401(request)
    key = (await db.get_setting("pro_license_key", "") or "").strip()
    st = _pro_status()
    return {
        "configured": bool(key),
        "key_hint": (key[:9] + "…" + key[-4:]) if len(key) > 16 else ("•••" if key else ""),
        **st,
    }


@app.post("/api/license/activate")
async def license_activate(request: Request):
    """Validate a CentienC Pro key, install the wheel if needed, activate."""
    await _require_auth_or_401(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    key = (body.get("key") or "").strip()
    if not key:
        raise HTTPException(400, "License key is required")

    # 1. Validate against the license server
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(f"{_LICENSE_SERVER}/validate/{key}")
            data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    except Exception as exc:
        raise HTTPException(502, f"License server unreachable: {exc}")
    if r.status_code != 200 or not data.get("valid"):
        raise HTTPException(400, data.get("message") or "Invalid or expired license key")

    # 2. Persist the key
    await db.set_setting("pro_license_key", key)

    # 3. If the wheel is already importable, activate immediately (no restart)
    try:
        import centienc_pro
        ok = await centienc_pro.register_pro(app, db=db, engine=engine)
        if ok:
            return {"ok": True, "active": True, "restart_required": False,
                    "plan": data.get("plan") or data.get("tier")}
    except ImportError:
        pass
    except Exception as exc:
        logger.warning("pro register after key save failed: %s", exc)

    # 4. Wheel not installed — download + pip install, then restart
    installed, detail = await _install_pro_wheel(key)
    if not installed:
        # keep the key stored; user can retry install from Admin
        return {"ok": False, "error": f"License valid but install failed: {detail}",
                "key_saved": True}
    _schedule_restart()
    return {"ok": True, "active": False, "restart_required": True,
            "message": "CentienC Pro installed — restarting to activate features."}


@app.post("/api/license/install")
async def license_install(request: Request):
    """(Re)install the pro wheel for an already-saved key, then restart."""
    await _require_auth_or_401(request)
    key = (await db.get_setting("pro_license_key", "") or "").strip()
    if not key:
        raise HTTPException(400, "No license key configured")
    installed, detail = await _install_pro_wheel(key)
    if not installed:
        raise HTTPException(500, f"Install failed: {detail}")
    _schedule_restart()
    return {"ok": True, "restart_required": True,
            "message": "CentienC Pro installed — restarting."}


@app.post("/api/license/deactivate")
async def license_deactivate(request: Request):
    await _require_auth_or_401(request)
    await db.set_setting("pro_license_key", "")
    await db.set_setting("pro_last_validated", "")
    try:
        import centienc_pro
        await centienc_pro.deactivate()
    except Exception:
        pass
    return {"ok": True, "active": False}


@app.post("/api/license/trial")
async def license_trial(request: Request):
    """Request a 14-day Pro trial key — forwarded to the license server."""
    await _require_auth_or_401(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    email = (body.get("email") or "").strip()
    if not email or "@" not in email:
        raise HTTPException(400, "A valid email is required for the trial")
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post(f"{_LICENSE_SERVER}/trial-key", json={"email": email})
            data = r.json()
    except Exception as exc:
        raise HTTPException(502, f"License server unreachable: {exc}")
    if r.status_code != 200:
        raise HTTPException(r.status_code, data.get("detail") or "Trial request failed")
    return {"ok": True, "message": "Trial key sent — check your email and paste it below."}


# ═══════════════════════════════════════════════════════════════════
#  Health check (no auth)
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/health")
async def health():
    return {
        "ok": True,
        "version": __version__,
        "product": "CentienC",
        "license": _pro_status(),
    }


# ═══════════════════════════════════════════════════════════════════
#  Update Check — compares local version against latest GitHub release
# ═══════════════════════════════════════════════════════════════════

_update_cache: dict[str, Any] = {}

@app.get("/api/update-check")
async def update_check(request: Request = None):
    """Check GitHub for a newer release. Cached for 15 minutes."""
    import time
    from packaging.version import Version

    now = time.time()
    # Allow cache bust with ?fresh=1
    force = False
    if request and request.query_params.get("fresh"):
        force = True
    if not force and _update_cache.get("ts", 0) > now - 900:
        return _update_cache["data"]

    current = __version__
    result = {
        "ok": True,
        "current_version": current,
        "latest_version": current,
        "update_available": False,
        "release_url": "https://github.com/JoshuaMGoth/centienc/releases",
    }

    try:
        import httpx
        uc_headers: dict[str, str] = {"Accept": "application/vnd.github.v3+json"}
        if _GITHUB_TOKEN:
            uc_headers["Authorization"] = f"Bearer {_GITHUB_TOKEN}"
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                "https://api.github.com/repos/JoshuaMGoth/centienc/releases/latest",
                headers=uc_headers,
            )
            if r.status_code == 200:
                data = r.json()
                tag = data.get("tag_name", "").lstrip("v")
                if tag:
                    result["latest_version"] = tag
                    result["release_url"] = data.get("html_url", result["release_url"])
                    try:
                        if Version(tag) > Version(current):
                            result["update_available"] = True
                    except Exception:
                        # Fall back to string comparison
                        if tag != current:
                            result["update_available"] = True
    except Exception as exc:
        logger.debug("Update check failed: %s", exc)

    _update_cache["ts"] = now
    _update_cache["data"] = result
    return result


# ═══════════════════════════════════════════════════════════════════
#  One-Click Updater — upgrade CentienC from GitHub
# ═══════════════════════════════════════════════════════════════════

_update_lock = asyncio.Lock()
_update_progress: dict[str, Any] = {"status": "idle"}


@app.get("/api/update-progress")
async def update_progress():
    """Poll this to see how the update is progressing."""
    return {"ok": True, **_update_progress}


@app.post("/api/update-install")
async def update_install(request: Request):
    """Download & install the latest CentienC release, then restart.

    This runs pip install --upgrade in a subprocess, waits for it
    to finish, then signals the process to restart via systemd.
    """
    global _update_progress

    if _update_lock.locked():
        return {"ok": False, "error": "Update already in progress"}

    async with _update_lock:
        import subprocess
        import sys
        import time

        _update_progress = {"status": "checking", "step": "Checking for updates…"}

        # 1. Verify an update is actually available (force fresh check)
        _update_cache.clear()
        check = await update_check()
        if not check.get("update_available"):
            _update_progress = {"status": "idle"}
            return {"ok": False, "error": "Already running the latest version",
                    "current_version": check.get("current_version")}

        latest = check.get("latest_version", "unknown")
        _update_progress = {"status": "downloading", "step": f"Downloading CentienC v{latest}…",
                            "latest_version": latest}

        # 2. Uninstall then install from GitHub.
        #    pip treats an already-installed direct-URL requirement as
        #    "satisfied" and silently skips the upgrade, so we must
        #    uninstall first. Pin to the release tag when we have one.
        ref = f"@v{latest}" if re.fullmatch(r"\d+\.\d+\.\d+", str(latest)) else ""
        url = f"git+https://github.com/JoshuaMGoth/centienc.git{ref}"
        uninstall = [sys.executable, "-m", "pip", "uninstall", "-y", "centient"]
        install = [
            sys.executable, "-m", "pip", "install", "--no-cache-dir",
            f"centient @ {url}",
        ]
        logger.info("Update: running %s then %s", " ".join(uninstall), " ".join(install))

        try:
            subprocess.run(uninstall, capture_output=True, text=True, timeout=120)
            proc = subprocess.run(
                install, capture_output=True, text=True, timeout=300,
            )
            if proc.returncode != 0:
                logger.error("pip upgrade failed: %s", proc.stderr)
                _update_progress = {"status": "error", "step": "pip install failed",
                                    "detail": proc.stderr[-500:] if proc.stderr else ""}
                return {"ok": False, "error": "pip install failed",
                        "detail": proc.stderr[-500:] if proc.stderr else ""}
        except subprocess.TimeoutExpired:
            _update_progress = {"status": "error", "step": "pip install timed out"}
            return {"ok": False, "error": "pip install timed out after 5 minutes"}

        _update_progress = {"status": "restarting", "step": f"Installed v{latest} — restarting service…",
                            "latest_version": latest}

        # 3. Clear the update cache so the next check is fresh
        _update_cache.clear()

        # 4. Schedule a graceful restart
        #    Try PM2 first, then systemd, then SIGHUP self-restart
        async def _do_restart():
            await asyncio.sleep(1)  # give time for the response to be sent
            # Try PM2 reload (most common deployment method)
            try:
                for name in ("centienc", "centient"):
                    r = subprocess.run(
                        ["pm2", "reload", name, "--update-env"],
                        capture_output=True, timeout=15,
                    )
                    if r.returncode == 0:
                        return
            except FileNotFoundError:
                pass
            except Exception:
                pass
            # Try systemd
            try:
                for svc in ("centienc", "centient"):
                    r = subprocess.run(
                        ["sudo", "systemctl", "restart", svc],
                        capture_output=True, timeout=10,
                    )
                    if r.returncode == 0:
                        return
            except Exception:
                pass
            # Not running under PM2 or systemd — send SIGHUP to ourselves
            import signal
            os.kill(os.getpid(), signal.SIGHUP)

        asyncio.create_task(_do_restart())

        return {"ok": True, "message": f"Update to v{latest} installed. Restarting…",
                "new_version": latest}


# ═══════════════════════════════════════════════════════════════════
#  IP Geo-Lookup API
# ═══════════════════════════════════════════════════════════════════

@app.get("/api/ip-lookup")
async def ip_lookup_api(request: Request):
    """Return geo/org data for an IP via ipinfo.io."""
    import httpx
    ip = request.query_params.get("ip", "").strip()
    if not ip:
        raise HTTPException(400, "ip parameter required")
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(f"https://ipinfo.io/{ip}/json")
            data = r.json()
        return {
            "ok": True,
            "ip": data.get("ip", ip),
            "city": data.get("city", ""),
            "region": data.get("region", ""),
            "country": data.get("country", ""),
            "loc": data.get("loc", ""),        # "lat,lng"
            "org": data.get("org", ""),
            "hostname": data.get("hostname", ""),
            "timezone": data.get("timezone", ""),
        }
    except Exception as exc:
        logger.warning("IP lookup failed for %s: %s", ip, exc)
        return {"ok": False, "ip": ip, "error": str(exc)}


@app.get("/ip", response_class=HTMLResponse)
async def ip_lookup(request: Request):
    ip = request.query_params.get("ip", "")
    if ip:
        return RedirectResponse(f"https://ipinfo.io/{ip}")
    return HTMLResponse("<h1>IP lookup requires ?ip= parameter</h1>", status_code=400)
