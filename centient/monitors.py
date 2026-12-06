"""CentienC — Background monitoring workers.

Agentless monitoring: ping/TCP, services (TCP port), websites (HTTP),
and Proxmox nodes (API).  Nothing is installed on monitored hosts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import platform
import re
import time
from typing import Any

import asyncssh
import httpx

from . import __version__
from .database import Database
from .notifications import send_notification

SEP = "---CENTIENT-SEP---"

logger = logging.getLogger("centient.monitors")


class MonitorEngine:
    """Runs background monitoring loops for all configured targets."""

    _MAIN_CONNECTION_PORTS: dict[int, str] = {
        20: "ftp",
        21: "ftp",
        22: "ssh",
        80: "http",
        443: "https",
        3306: "sql",
        5432: "sql",
        1433: "sql",
        1521: "sql",
    }

    def __init__(self, db: Database):
        self.db = db
        self._tasks: list[asyncio.Task[None]] = []
        self._running = False
        self.status_cache: dict[str, dict[str, Any]] = {}
        self._ssh_conns: dict[int, asyncssh.SSHClientConnection] = {}

    async def start(self) -> None:
        """Start all monitoring loops."""
        self._running = True
        self._tasks = [
            asyncio.create_task(self._server_loop()),
            asyncio.create_task(self._service_loop()),
            asyncio.create_task(self._website_loop()),
            asyncio.create_task(self._ssh_loop()),
            asyncio.create_task(self._proxmox_loop()),
            asyncio.create_task(self._cleanup_loop()),
            asyncio.create_task(self._digest_loop()),
        ]
        logger.info("Monitor engine started (%d workers)", len(self._tasks))

    async def stop(self) -> None:
        """Stop all monitoring loops."""
        self._running = False
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()
        # Close any open SSH connections
        for conn in self._ssh_conns.values():
            try:
                conn.close()
            except Exception:
                pass
        self._ssh_conns.clear()
        logger.info("Monitor engine stopped")

    # ══════════════════════════════════════════════════════════════
    #  Weekly digest + AI insights
    # ══════════════════════════════════════════════════════════════

    async def _digest_loop(self) -> None:
        """Hourly check: send weekly digest and refresh AI insight when due."""
        while self._running:
            try:
                await asyncio.sleep(3600)
                await self._maybe_send_digest()
                await self._maybe_generate_insight()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug("Digest/insight loop error: %s", e)

    async def _weekly_stats_text(self) -> str:
        """Compact plain-text summary of the last 7 days for digests/AI."""
        from datetime import datetime, timedelta, timezone
        overview = self.get_overview()
        lines = []
        total = up = down = warn = 0
        for group in ("servers", "services", "websites"):
            for t in overview.get(group, []):
                total += 1
                st = t.get("status")
                if st == "up":
                    up += 1
                elif st == "down":
                    down += 1
                else:
                    warn += 1
        lines.append(f"Targets: {total} total — {up} up, {down} down, {warn} warning/unknown")
        for group, label in (("websites", "Website"), ("servers", "Server"), ("services", "Service")):
            for t in overview.get(group, []):
                name = t.get("name") or t.get("url") or f"{label} #{t.get('id')}"
                rt = t.get("response_time")
                rt_s = f", {rt:.0f}ms" if isinstance(rt, (int, float)) else ""
                ssl = f", SSL {t['ssl_days']}d left" if t.get("ssl_days") is not None else ""
                lines.append(f"- {label}: {name} [{t.get('status','?')}]{rt_s}{ssl}")
        try:
            incidents = [i for i in await self.db.get_recent_incidents(100)
                         if i.get("started_at", "") >= (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")]
            if incidents:
                lines.append(f"Incidents (7d): {len(incidents)}")
                for i in incidents[:10]:
                    lines.append(f"  - {i.get('target_type')} #{i.get('target_id')}: {i.get('status')} since {i.get('started_at')}")
        except Exception:
            pass
        return "\n".join(lines)

    async def _maybe_send_digest(self) -> None:
        if await self.db.get_setting("digest_enabled", "false") != "true":
            return
        from datetime import datetime
        now = datetime.now()
        try:
            day = int(await self.db.get_setting("digest_day", "0"))
            hour = int(await self.db.get_setting("digest_hour", "8"))
        except ValueError:
            day, hour = 0, 8
        today = now.strftime("%Y-%m-%d")
        if now.weekday() != day or now.hour < hour:
            return
        if await self.db.get_setting("digest_last_sent", "") == today:
            return
        from .notifications import send_digest
        body = (
            f"CentienC weekly digest — {today}\n\n"
            + await self._weekly_stats_text()
            + "\n\n— Sent by CentienC"
        )
        sent = await send_digest(self.db, f"[CentienC] Weekly digest — {today}", body)
        if sent:
            await self.db.set_setting("digest_last_sent", today)
            logger.info("Weekly digest sent to %d channel(s)", sent)

    def _deepseek_key(self) -> str:
        import os
        return os.environ.get("CENTIENT_DEEPSEEK_API_KEY", "")

    async def _maybe_generate_insight(self) -> None:
        key = self._deepseek_key()
        if not key:
            return
        from datetime import datetime, timezone
        try:
            ts = float(await self.db.get_setting("ai_insight_ts", "0") or 0)
        except ValueError:
            ts = 0
        if time.time() - ts < 6 * 86400:
            return
        stats = await self._weekly_stats_text()
        prompt = (
            "You are a concise infrastructure analyst. Given this monitoring summary, "
            "write a 3-5 sentence plain-text insight for the site owner: highlight risks "
            "(downtime, SSL expiry, slow responses, anomalies) and one quick win. "
            "No markdown, no headers, under 700 characters.\n\n" + stats
        )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                r = await client.post(
                    "https://api.deepseek.com/chat/completions",
                    headers={"Authorization": f"Bearer {key}"},
                    json={
                        "model": "deepseek-chat",
                        "messages": [
                            {"role": "system", "content": "You write terse infra status insights."},
                            {"role": "user", "content": prompt},
                        ],
                        "max_tokens": 300,
                        "temperature": 0.4,
                    },
                )
                if r.status_code != 200:
                    logger.warning("DeepSeek insight failed: %s", r.status_code)
                    return
                text = r.json()["choices"][0]["message"]["content"].strip()[:1200]
            await self.db.set_setting("ai_insight", text)
            await self.db.set_setting("ai_insight_ts", str(time.time()))
            logger.info("AI insight refreshed")
        except Exception as exc:
            logger.debug("AI insight generation failed: %s", exc)

    # ══════════════════════════════════════════════════════════════
    #  Server monitoring (ICMP ping)
    # ══════════════════════════════════════════════════════════════

    async def _server_loop(self) -> None:
        while self._running:
            try:
                servers = await self.db.list_servers(enabled_only=True)
                tasks = [self._check_server(s) for s in servers]
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Server loop error: %s", e)
            interval = int(await self.db.get_setting("check_interval", "10"))
            await asyncio.sleep(max(interval, 5))

    async def _check_server(self, server: dict[str, Any]) -> None:
        hostname = server.get("ip_address") or server["hostname"]
        start = time.monotonic()
        try:
            status, rtt = await self._ping(hostname)
        except Exception:
            status, rtt = "down", None

        elapsed = round((time.monotonic() - start) * 1000, 2) if rtt is None else rtt
        cache_key = f"server:{server['id']}"

        prev = self.status_cache.get(cache_key, {}).get("status")
        if status == "down" and prev != "down":
            await self.db.open_incident("server", server["id"])
            await send_notification(self.db, "server", server["name"], "down", f"{hostname} is unreachable")
        elif status == "up" and prev == "down":
            await self.db.resolve_incident("server", server["id"])
            await send_notification(self.db, "server", server["name"], "up", "Server is back online")

        self.status_cache[cache_key] = {
            "status": status,
            "response_time": elapsed if status == "up" else None,
            "last_check": time.time(),
            "name": server["name"],
        }
        await self.db.record_check("server", server["id"], status, elapsed if status == "up" else None)

    async def _ping(self, host: str) -> tuple[str, float | None]:
        is_windows = platform.system().lower() == "windows"
        flag = "-n" if is_windows else "-c"
        timeout_flag = "-w" if is_windows else "-W"
        cmd = ["ping", flag, "1", timeout_flag, "3", host]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=5)
            if proc.returncode == 0:
                output = stdout.decode("utf-8", errors="ignore")
                rtt = self._parse_ping_rtt(output)
                return "up", rtt
            # ICMP may be blocked (unprivileged LXC container, Docker, restricted env).
            # Fall back to TCP port probing so servers are still detected.
            err_text = stderr.decode("utf-8", errors="ignore").lower()
            if any(kw in err_text for kw in ("permission denied", "operation not permitted", "socket")):
                logger.debug("ICMP blocked for %s, falling back to TCP probe", host)
                return await self._tcp_probe(host)
            return "down", None
        except FileNotFoundError:
            logger.debug("ping binary unavailable for %s, falling back to TCP probe", host)
            return await self._tcp_probe(host)
        except PermissionError:
            logger.debug("ICMP PermissionError for %s, falling back to TCP probe", host)
            return await self._tcp_probe(host)
        except asyncio.TimeoutError:
            return "down", None
        except OSError:
            logger.debug("ICMP probe failed to start for %s, falling back to TCP probe", host)
            return await self._tcp_probe(host)

    async def _tcp_probe(self, host: str, ports: tuple[int, ...] = (22, 80, 443, 3389, 8080)) -> tuple[str, float | None]:
        """TCP connectivity fallback used when ICMP ping is unavailable (e.g. unprivileged LXC)."""
        start = time.monotonic()
        for port in ports:
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(host, port), timeout=3.0,
                )
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
                rtt = round((time.monotonic() - start) * 1000, 2)
                return "up", rtt
            except (asyncio.TimeoutError, OSError, ConnectionRefusedError):
                continue
        return "down", None

    @staticmethod
    def _parse_ping_rtt(output: str) -> float | None:
        for pattern in [
            r"rtt min/avg/max/mdev = [\d.]+/([\d.]+)/",
            r"round-trip min/avg/max/stddev = [\d.]+/([\d.]+)/",
            r"Average = (\d+)ms",
            r"time[=<]([\d.]+)\s*ms",
        ]:
            m = re.search(pattern, output)
            if m:
                return float(m.group(1))
        return None

    @classmethod
    def _connection_type_from_port(cls, port: int) -> str | None:
        """Map a local port to a simplified protocol label."""
        return cls._MAIN_CONNECTION_PORTS.get(port)

    @classmethod
    def _summarize_connection_types(cls, raw_connections: str) -> dict[str, int]:
        """Count only supported high-level connection protocol types."""
        connection_types: dict[str, int] = {}
        if not raw_connections:
            return connection_types

        for line in raw_connections.strip().splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            local_addr = parts[3]
            port_str = local_addr.rsplit(":", 1)[-1] if ":" in local_addr else ""
            if not port_str.isdigit():
                continue
            proto = cls._connection_type_from_port(int(port_str))
            if proto is None:
                continue
            connection_types[proto] = connection_types.get(proto, 0) + 1

        return connection_types

    # ══════════════════════════════════════════════════════════════
    #  Service monitoring (TCP port check)
    # ══════════════════════════════════════════════════════════════

    async def _service_loop(self) -> None:
        while self._running:
            try:
                services = await self.db.list_services(enabled_only=True)
                tasks = [self._check_service(s) for s in services]
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Service loop error: %s", e)
            interval = int(await self.db.get_setting("check_interval", "10"))
            await asyncio.sleep(max(interval, 5))

    async def _check_service(self, service: dict[str, Any]) -> None:
        host = service["host"]
        port = service["port"]
        timeout = service.get("timeout", 10)
        start = time.monotonic()

        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=timeout,
            )
            writer.close()
            await writer.wait_closed()
            status = "up"
        except (asyncio.TimeoutError, OSError, ConnectionRefusedError):
            status = "down"

        elapsed = round((time.monotonic() - start) * 1000, 2)
        cache_key = f"service:{service['id']}"

        prev = self.status_cache.get(cache_key, {}).get("status")
        if status == "down" and prev != "down":
            await self.db.open_incident("service", service["id"])
            await send_notification(self.db, "service", service["name"], "down", f"{host}:{port} is unreachable")
        elif status == "up" and prev == "down":
            await self.db.resolve_incident("service", service["id"])
            await send_notification(self.db, "service", service["name"], "up", f"{host}:{port} is back online")

        self.status_cache[cache_key] = {
            "status": status,
            "response_time": elapsed if status == "up" else None,
            "last_check": time.time(),
            "name": service["name"],
            "type": service["type"],
            "host": host,
            "port": port,
        }
        await self.db.record_check("service", service["id"], status, elapsed if status == "up" else None)

    # ══════════════════════════════════════════════════════════════
    #  Website monitoring (HTTP check)
    # ══════════════════════════════════════════════════════════════

    async def _website_loop(self) -> None:
        while self._running:
            try:
                websites = await self.db.list_websites(enabled_only=True)
                if websites:
                    # Stagger checks to avoid 429s — run up to 2 concurrently
                    sem = asyncio.Semaphore(2)

                    async def _throttled(w: dict) -> None:
                        async with sem:
                            await self._check_website(w)
                            await asyncio.sleep(1.5)   # pause between each check

                    await asyncio.gather(
                        *[_throttled(w) for w in websites],
                        return_exceptions=True,
                    )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Website loop error: %s", e)
            interval = int(await self.db.get_setting("check_interval", "10"))
            await asyncio.sleep(max(interval, 5))

    async def _check_website(self, website: dict[str, Any]) -> None:
        url = website["url"]
        method = website.get("method", "GET").upper()
        timeout = website.get("timeout", 15)
        expected = website.get("expected_status", 200)
        follow = bool(website.get("follow_redirects", 1))
        verify_ssl = bool(website.get("verify_ssl", 1))
        start = time.monotonic()

        status = "down"
        status_code = None
        details = None
        try:
            async with httpx.AsyncClient(
                timeout=timeout, follow_redirects=follow, verify=verify_ssl,
                headers={"User-Agent": f"CentienC-Monitor/{__version__}"},
            ) as client:
                resp = await client.request(method, url)
                status_code = resp.status_code
                if expected and status_code == expected:
                    status = "up"
                elif not expected and 200 <= status_code < 400:
                    status = "up"
                else:
                    status = "warning"
                    details = f"Expected {expected}, got {status_code}"
        except httpx.TimeoutException:
            details = "Connection timed out"
        except httpx.ConnectError as e:
            details = f"Connection error: {e}"
        except Exception as e:
            details = str(e)

        elapsed = round((time.monotonic() - start) * 1000, 2)
        cache_key = f"website:{website['id']}"
        prev_cache = self.status_cache.get(cache_key, {})

        # SSL certificate expiry — checked at most every 6 hours per site
        ssl_days = prev_cache.get("ssl_days")
        ssl_checked = prev_cache.get("ssl_checked", 0)
        ssl_alerted = prev_cache.get("ssl_alerted", False)
        if url.lower().startswith("https://") and time.time() - ssl_checked > 6 * 3600:
            ssl_days = await self._ssl_days_remaining(url)
            ssl_checked = time.time()
            if ssl_days is not None and ssl_days <= 14 and not ssl_alerted:
                await send_notification(
                    self.db, "website", website["name"], "warning",
                    f"SSL certificate for {url} expires in {ssl_days} days",
                )
                ssl_alerted = True
            elif ssl_days is not None and ssl_days > 14:
                ssl_alerted = False

        # Response-time anomaly: current check vs trailing daily baseline
        rt_anomaly = prev_cache.get("rt_anomaly", False)
        if status == "up" and elapsed:
            try:
                daily = await self.db.get_daily_summary("website", website["id"], days=8)
                vals = [r["avg_response"] for r in daily[:-1] if r.get("avg_response")]
                baseline = sum(vals) / len(vals) if vals else 0
                if baseline and elapsed > baseline * 3 and elapsed - baseline > 200 and not rt_anomaly:
                    await send_notification(
                        self.db, "website", website["name"], "warning",
                        f"Response time spiked to {elapsed:.0f}ms (baseline ~{baseline:.0f}ms)",
                    )
                    rt_anomaly = True
                elif baseline and elapsed < baseline * 2:
                    rt_anomaly = False
            except Exception:
                pass

        prev = prev_cache.get("status")
        if status in ("down", "warning") and prev not in ("down", "warning"):
            await self.db.open_incident("website", website["id"])
            await send_notification(
                self.db, "website", website["name"], status,
                details or f"{url} returned HTTP {status_code}" if status_code else details,
            )
        elif status == "up" and prev in ("down", "warning"):
            await self.db.resolve_incident("website", website["id"])
            await send_notification(self.db, "website", website["name"], "up", f"{url} is back online")

        self.status_cache[cache_key] = {
            "status": status,
            "response_time": elapsed,
            "status_code": status_code,
            "last_check": time.time(),
            "name": website["name"],
            "url": url,
            "details": details,
            # Preserve website linkage metadata so dashboard cards can enable drill-down.
            "server_id": website.get("server_id"),
            "log_path": website.get("log_path"),
            "ssl_days": ssl_days,
            "ssl_checked": ssl_checked,
            "ssl_alerted": ssl_alerted if url.lower().startswith("https://") else False,
            "rt_anomaly": rt_anomaly,
        }
        await self.db.record_check(
            "website", website["id"], status, elapsed, status_code, details
        )

    async def _ssl_days_remaining(self, url: str, timeout: int = 8) -> int | None:
        """Return days until the TLS certificate expires, or None on failure."""
        import ssl as ssl_mod
        from datetime import datetime, timezone
        from urllib.parse import urlparse
        try:
            p = urlparse(url)
            host = p.hostname
            if not host:
                return None
            port = p.port or 443
            ctx = ssl_mod.create_default_context()
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port, ssl=ctx, server_hostname=host),
                timeout=timeout,
            )
            try:
                ssl_obj = writer.get_extra_info("ssl_object")
                cert = ssl_obj.getpeercert() if ssl_obj else None
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
            if not cert or "notAfter" not in cert:
                return None
            expiry = datetime.strptime(cert["notAfter"], "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
            return max(0, (expiry - datetime.now(timezone.utc)).days)
        except Exception:
            return None

    # ══════════════════════════════════════════════════════════════
    #  SSH-based remote metrics collection (agentless)
    # ══════════════════════════════════════════════════════════════

    async def _ssh_loop(self) -> None:
        """Poll each server with SSH credentials for rich metrics."""
        while self._running:
            try:
                servers = await self.db.list_servers(enabled_only=True)
                tasks = [
                    self._poll_ssh(s) for s in servers
                    if s.get("ssh_user")
                ]
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("SSH loop error: %s", e)
            interval = int(await self.db.get_setting("check_interval", "10"))
            await asyncio.sleep(max(interval, 5))

    async def _get_ssh_conn(self, server: dict[str, Any]) -> asyncssh.SSHClientConnection:
        """Get or create a persistent SSH connection."""
        sid = server["id"]
        conn = self._ssh_conns.get(sid)
        if conn is not None:
            try:
                result = await asyncio.wait_for(conn.run("echo ok", check=False), timeout=3)
                if result.stdout and result.stdout.strip() == "ok":
                    return conn
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
            self._ssh_conns.pop(sid, None)

        host = server.get("ip_address") or server["hostname"]
        port = server.get("ssh_port") or server.get("port") or 22
        user = server.get("ssh_user", "root")
        key_path = server.get("ssh_key_path")
        password = server.get("ssh_password")

        connect_kwargs: dict[str, Any] = {
            "host": host,
            "port": int(port),
            "username": user,
            "known_hosts": None,
            "connect_timeout": 8,
        }

        if key_path:
            # Key-based auth: use only the specified key, no SSH agent fallback
            connect_kwargs["client_keys"] = [key_path]
            connect_kwargs["preferred_auth"] = "publickey"
        elif password:
            # Password auth: disable SSH agent/default key discovery to avoid
            # exhausting the server's MaxAuthTries before the password is tried
            connect_kwargs["password"] = password
            connect_kwargs["client_keys"] = []
            connect_kwargs["preferred_auth"] = "password,keyboard-interactive"
        else:
            # Fall back to the service user's default SSH key
            import pathlib
            default_key = pathlib.Path.home() / ".ssh" / "id_ed25519"
            if not default_key.exists():
                default_key = pathlib.Path("/var/lib/centienc/.ssh/id_ed25519")
            if default_key.exists():
                connect_kwargs["client_keys"] = [str(default_key)]
            connect_kwargs["preferred_auth"] = "publickey"

        conn = await asyncssh.connect(**connect_kwargs)
        self._ssh_conns[sid] = conn
        return conn

    async def _ssh_cmd(self, conn: asyncssh.SSHClientConnection, cmd: str, timeout: int = 12) -> str:
        """Run a command over SSH and return stdout."""
        result = await asyncio.wait_for(conn.run(cmd, check=False), timeout=timeout)
        return result.stdout or ""

    async def _ssh_sudo_cmd(self, conn: asyncssh.SSHClientConnection, cmd: str,
                            sudo_pass: str | None = None, timeout: int = 15) -> str:
        """Run a sudo command over SSH.

        Wraps the command in ``bash -c`` so complex shell constructs
        (sub-shells, pipes, ``||``) survive the sudo wrapper.
        """
        import shlex
        if sudo_pass:
            remote = f'echo {shlex.quote(sudo_pass)} | sudo -S bash -c {shlex.quote(cmd)} 2>/dev/null'
        else:
            remote = f'sudo bash -c {shlex.quote(cmd)} 2>/dev/null'
        return await self._ssh_cmd(conn, remote, timeout)

    async def discover_nginx_sites(self, server: dict[str, Any]) -> list[dict[str, str]]:
        """SSH into a server, read nginx AND apache configs, and return discovered site domains.

        Returns a list of dicts: [{"name": "example.com", "url": "https://example.com"}]
        """
        if not server.get("ssh_user"):
            return []

        discovered: list[dict[str, str]] = []
        seen_domains: set[str] = set()

        try:
            conn = await self._get_ssh_conn(server)
            sudo_pass = server.get("sudo_password")

            # Read nginx site configs
            nginx_cmd = (
                "cat /etc/nginx/sites-enabled/* 2>/dev/null; "
                "cat /etc/nginx/conf.d/*.conf 2>/dev/null; "
                "cat /etc/nginx/vhosts.d/*.conf 2>/dev/null"
            )
            # Read apache site configs
            apache_cmd = (
                "cat /etc/apache2/sites-enabled/*.conf 2>/dev/null; "
                "cat /etc/httpd/conf.d/*.conf 2>/dev/null; "
                "cat /etc/apache2/vhosts.d/*.conf 2>/dev/null; "
                "cat /etc/httpd/vhosts.d/*.conf 2>/dev/null"
            )
            combined_cmd = f"{{ {nginx_cmd}; {apache_cmd}; }}"

            if sudo_pass:
                raw = await self._ssh_sudo_cmd(conn, combined_cmd, sudo_pass)
            else:
                raw = await self._ssh_cmd(conn, combined_cmd, timeout=15)

            if not raw.strip():
                return []

            import re

            # Detect SSL presence broadly
            has_ssl = 'ssl' in raw.lower()

            # Extract nginx server_name directives
            for match in re.finditer(r'server_name\s+([^;]+);', raw):
                names = match.group(1).split()
                for name in names:
                    name = name.strip().lower()
                    if not name or name in ('_', 'localhost', '""', "''", 'default_server'):
                        continue
                    if name.startswith('*') or name.startswith('.') or name.replace('.', '').isdigit():
                        continue
                    if name not in seen_domains:
                        seen_domains.add(name)
                        proto = 'https' if has_ssl else 'http'
                        discovered.append({"name": name, "url": f"{proto}://{name}"})

            # Extract Apache ServerName and ServerAlias directives
            for match in re.finditer(r'(?:ServerName|ServerAlias)\s+(.+)', raw):
                names = match.group(1).split()
                for name in names:
                    name = name.strip().lower()
                    if not name or name in ('localhost', 'localhost.localdomain'):
                        continue
                    if name.startswith('*') or name.startswith('.') or name.replace('.', '').isdigit():
                        continue
                    if name not in seen_domains:
                        seen_domains.add(name)
                        proto = 'https' if has_ssl else 'http'
                        discovered.append({"name": name, "url": f"{proto}://{name}"})

        except Exception as e:
            logger.warning("Site discovery failed for server %s: %s",
                           server.get("name", server.get("id")), e)

        return discovered

    async def _poll_ssh(self, server: dict[str, Any]) -> None:
        """Fetch metrics from a server via SSH."""
        sid = server["id"]
        cache_key = f"ssh:{sid}"

        raw_flags = server.get("monitor_flags") or "{}"
        try:
            flags = json.loads(raw_flags) if isinstance(raw_flags, str) else raw_flags
        except (json.JSONDecodeError, TypeError):
            flags = {}

        results: dict[str, Any] = {
            "server_id": sid,
            "last_update": time.time(),
            "error": None,
        }

        try:
            conn = await self._get_ssh_conn(server)
            sudo_pass = server.get("sudo_password")
            is_macos = str(server.get("type", "")).lower() == "macos"

            if flags.get("system", flags.get("system_metrics", True)):
                if is_macos:
                    results["metrics"] = await self._ssh_system_metrics_macos(conn)
                else:
                    metrics = await self._ssh_system_metrics(conn)
                    # Auto-fallback to macOS collection if Linux /proc failed
                    if metrics.get("error") and "Incomplete" in str(metrics["error"]):
                        metrics = await self._ssh_system_metrics_macos(conn)
                    results["metrics"] = metrics

            if flags.get("pm2", False):
                results["pm2"] = await self._ssh_pm2(conn)

            if flags.get("services", flags.get("systemd", flags.get("systemd_services", False))):
                results["services"] = await self._ssh_services(conn)

            if flags.get("nginx", flags.get("web_server", False)):
                results["nginx"] = await self._ssh_nginx(conn, sudo_pass)

            if flags.get("apache", False):
                results["apache"] = await self._ssh_apache(conn, sudo_pass)

            if flags.get("fail2ban", False):
                results["fail2ban"] = await self._ssh_fail2ban(conn, sudo_pass)

        except Exception as exc:
            results["error"] = str(exc)
            logger.warning("SSH poll failed for server %d: %s", sid, exc)
            self._ssh_conns.pop(sid, None)

        self.status_cache[cache_key] = results

    async def _ssh_system_metrics(self, conn: asyncssh.SSHClientConnection) -> dict[str, Any]:
        """Collect CPU, memory, disk, connections via a single batched SSH command."""
        batch_cmd = (
            f"cat /proc/loadavg && echo '{SEP}' && "
            f"nproc && echo '{SEP}' && "
            f"cat /proc/meminfo && echo '{SEP}' && "
            f"df -BG / | tail -1 && echo '{SEP}' && "
            f"cat /proc/uptime && echo '{SEP}' && "
            f"ss -tn state established 2>/dev/null | tail -n +2 && echo '{SEP}' && "
            f"cat /proc/net/dev"
        )
        raw = await self._ssh_cmd(conn, batch_cmd)
        parts = raw.split(SEP)
        if len(parts) < 7:
            return {"error": "Incomplete system metrics response"}

        result: dict[str, Any] = {}

        # CPU load
        try:
            load_parts = parts[0].strip().split()
            cores = int(parts[1].strip())
            load1 = float(load_parts[0])
            result["cpu_pct"] = round(load1 / cores * 100, 1)
            result["load_1m"] = load1
            result["cores"] = cores
        except (ValueError, IndexError):
            result["cpu_pct"] = 0
            result["cores"] = 1

        # Memory
        try:
            mem_text = parts[2].strip()
            mem = {}
            for line in mem_text.split("\n"):
                if ":" in line:
                    k, v = line.split(":", 1)
                    mem[k.strip()] = int(v.strip().split()[0])
            total = mem.get("MemTotal", 1)
            avail = mem.get("MemAvailable", total)
            used = total - avail
            result["memory"] = {
                "total_mb": round(total / 1024),
                "used_mb": round(used / 1024),
                "used_pct": round(used / total * 100, 1),
            }
        except (ValueError, IndexError):
            result["memory"] = {"total_mb": 0, "used_mb": 0, "used_pct": 0}

        # Disk
        try:
            disk_line = parts[3].strip().split()
            total_g = int(disk_line[1].rstrip("G"))
            used_g = int(disk_line[2].rstrip("G"))
            result["disk"] = {
                "total_gb": total_g,
                "used_gb": used_g,
                "used_pct": round(used_g / total_g * 100, 1) if total_g > 0 else 0,
            }
        except (ValueError, IndexError):
            result["disk"] = {"total_gb": 0, "used_gb": 0, "used_pct": 0}

        # Uptime
        try:
            uptime_secs = float(parts[4].strip().split()[0])
            result["uptime"] = int(uptime_secs)
        except (ValueError, IndexError):
            result["uptime"] = 0

        # Connections
        try:
            conn_lines = [l for l in parts[5].strip().split("\n") if l.strip()]
            result["connections"] = len(conn_lines)
            result["raw_connections"] = parts[5].strip()
        except Exception:
            result["connections"] = 0
            result["raw_connections"] = ""

        # Network I/O
        try:
            net_lines = parts[6].strip().split("\n")
            for line in net_lines:
                if "lo:" in line or "Inter-" in line or "face" in line:
                    continue
                cols = line.split()
                if len(cols) >= 10:
                    result["net_rx_bytes"] = int(cols[1])
                    result["net_tx_bytes"] = int(cols[9])
                    break
        except Exception:
            pass

        return result

    async def _ssh_system_metrics_macos(self, conn: asyncssh.SSHClientConnection) -> dict[str, Any]:
        """Collect CPU, memory, disk, connections for macOS via SSH."""
        batch_cmd = (
            f"sysctl -n hw.ncpu && echo '{SEP}' && "
            f"sysctl -n vm.loadavg && echo '{SEP}' && "
            f"vm_stat && echo '{SEP}' && "
            f"sysctl -n hw.memsize && echo '{SEP}' && "
            f"df -g / | tail -1 && echo '{SEP}' && "
            f"sysctl -n kern.boottime && echo '{SEP}' && "
            f"netstat -an 2>/dev/null | grep -c ESTABLISHED"
        )
        raw = await self._ssh_cmd(conn, batch_cmd)
        parts = raw.split(SEP)
        if len(parts) < 7:
            return {"error": "Incomplete macOS system metrics response"}

        result: dict[str, Any] = {}

        # CPU cores + load
        try:
            cores = int(parts[0].strip())
            # vm.loadavg format: "{ 1.23 4.56 7.89 }"
            load_str = parts[1].strip().strip("{}").strip()
            load1 = float(load_str.split()[0])
            result["cpu_pct"] = round(load1 / cores * 100, 1)
            result["load_1m"] = load1
            result["cores"] = cores
        except (ValueError, IndexError):
            result["cpu_pct"] = 0
            result["cores"] = 1

        # Memory from vm_stat + hw.memsize
        try:
            page_size = 16384  # Apple Silicon default
            vm_text = parts[2].strip()
            # Try to extract page size from vm_stat header
            for line in vm_text.split("\n"):
                if "page size of" in line:
                    ps_match = re.search(r"page size of (\d+)", line)
                    if ps_match:
                        page_size = int(ps_match.group(1))
                    break
            vm = {}
            for line in vm_text.split("\n"):
                if ":" in line:
                    k, v = line.split(":", 1)
                    v_clean = v.strip().rstrip(".")
                    if v_clean.isdigit():
                        vm[k.strip()] = int(v_clean)
            total_bytes = int(parts[3].strip())
            total_mb = round(total_bytes / 1048576)
            free_pages = vm.get("Pages free", 0) + vm.get("Pages speculative", 0)
            inactive_pages = vm.get("Pages inactive", 0)
            purgeable_pages = vm.get("Pages purgeable", 0)
            avail_mb = round((free_pages + inactive_pages + purgeable_pages) * page_size / 1048576)
            used_mb = total_mb - avail_mb
            result["memory"] = {
                "total_mb": total_mb,
                "used_mb": max(0, used_mb),
                "used_pct": round(max(0, used_mb) / total_mb * 100, 1) if total_mb > 0 else 0,
            }
        except (ValueError, IndexError):
            result["memory"] = {"total_mb": 0, "used_mb": 0, "used_pct": 0}

        # Disk
        try:
            disk_cols = parts[4].strip().split()
            # df -g on macOS: Filesystem Gblocks Used Available Capacity ...
            total_g = int(disk_cols[1])
            used_g = int(disk_cols[2])
            result["disk"] = {
                "total_gb": total_g,
                "used_gb": used_g,
                "used_pct": round(used_g / total_g * 100, 1) if total_g > 0 else 0,
            }
        except (ValueError, IndexError):
            result["disk"] = {"total_gb": 0, "used_gb": 0, "used_pct": 0}

        # Uptime from kern.boottime
        try:
            bt_str = parts[5].strip()
            sec_match = re.search(r"sec\s*=\s*(\d+)", bt_str)
            if sec_match:
                boot_epoch = int(sec_match.group(1))
                result["uptime"] = int(time.time()) - boot_epoch
            else:
                result["uptime"] = 0
        except (ValueError, IndexError):
            result["uptime"] = 0

        # Connections
        try:
            result["connections"] = int(parts[6].strip())
        except (ValueError, IndexError):
            result["connections"] = 0

        return result

    async def _ssh_pm2(self, conn: asyncssh.SSHClientConnection) -> list[dict[str, Any]]:
        """Get PM2 process list via SSH."""
        raw = await self._ssh_cmd(conn, "pm2 jlist 2>/dev/null || echo '[]'")
        try:
            match = re.search(r'\[.*\]', raw, re.DOTALL)
            data = json.loads(match.group(0)) if match else []
        except (json.JSONDecodeError, AttributeError):
            return []

        procs = []
        for p in data:
            env = p.get("pm2_env", {})
            monit = p.get("monit", {})
            procs.append({
                "name": p.get("name", "?"),
                "status": env.get("status", "unknown"),
                "cpu": monit.get("cpu", 0),
                "memory_mb": round(monit.get("memory", 0) / 1048576, 1),
                "restarts": env.get("restart_time", 0),
                "uptime": env.get("pm_uptime", 0),
            })
        return procs

    async def _ssh_services(self, conn: asyncssh.SSHClientConnection) -> list[dict[str, Any]]:
        """Get systemd services via SSH — notable services only."""
        raw = await self._ssh_cmd(conn,
            "systemctl list-units --type=service --all --plain --no-legend 2>/dev/null"
        )
        services = []
        for line in raw.strip().split("\n"):
            if not line.strip():
                continue
            parts = line.split(None, 4)
            if len(parts) < 4:
                continue
            name = parts[0].replace(".service", "")
            active = parts[2]
            sub = parts[3]
            ok = active == "active"
            services.append({"name": name, "active": active, "sub": sub, "ok": ok})
        return services

    async def _ssh_nginx(self, conn: asyncssh.SSHClientConnection, sudo_pass: str | None = None) -> dict[str, Any]:
        """Parse recent nginx access logs via SSH."""
        cmd = "tail -n 5000 /var/log/nginx/*access*.log 2>/dev/null || tail -n 5000 /var/log/nginx/*.log 2>/dev/null || echo ''"
        if sudo_pass:
            raw = await self._ssh_sudo_cmd(conn, cmd, sudo_pass)
        else:
            raw = await self._ssh_cmd(conn, cmd)

        window = 300
        cutoff = time.time() - window
        sites: dict[str, dict[str, Any]] = {}
        recent_requests: list[dict[str, Any]] = []
        total_requests = 0

        # Support two formats:
        #   1) vhost-prefixed: "joshuagoth.com 1.2.3.4 - - [ts] ..."
        #   2) standard combined: "1.2.3.4 - - [ts] ..."
        log_re = re.compile(
            r'(?:(?P<vhost>[a-zA-Z0-9._-]+)\s+)?'
            r'(?P<ip>[\d.]+)\s+\S+\s+\S+\s+'
            r'\[(?P<ts>[^\]]+)\]\s+'
            r'"(?P<method>\S+)\s+(?P<path>\S+)\s+\S+"\s+'
            r'(?P<status>\d+)\s+(?P<bytes>\d+)\s+'
            r'"(?P<ref>[^"]*)"\s+"(?P<ua>[^"]*)"'
        )
        # When tail reads multiple files it emits "==> /path/to/file <=="
        # headers. Extract a site name from the filename to use as fallback.
        file_header_re = re.compile(r'^==> .*/(?P<fname>[^/]+?)(?:\.access)?\.log <==$')
        # Generic filenames that should NOT be used as site names
        _GENERIC_LOG_NAMES = {"access", "error", "default", "nginx", "combined", "main"}
        current_file_site: str | None = None

        from datetime import datetime
        for line in raw.strip().split("\n"):
            fh = file_header_re.match(line.strip())
            if fh:
                fname = fh.group("fname")
                # Don't use generic log names like 'access' as site names
                current_file_site = None if fname in _GENERIC_LOG_NAMES else fname
                continue
            m = log_re.search(line)
            if not m:
                continue
            try:
                ts_str = m.group("ts")
                dt = datetime.strptime(ts_str, "%d/%b/%Y:%H:%M:%S %z")
                ts = dt.timestamp()
            except (ValueError, TypeError):
                continue
            if ts < cutoff:
                continue

            total_requests += 1
            status_code = int(m.group("status"))
            ip = m.group("ip")
            method = m.group("method")
            path = m.group("path")
            ua = m.group("ua")

            site_name = m.group("vhost") or current_file_site or "default"
            site = sites.setdefault(site_name, {
                "total_requests": 0,
                "status_codes": {},
                "unique_ips": set(),
                "rpm": 0,
            })
            site["total_requests"] += 1
            code_bucket = str(status_code)
            site["status_codes"][code_bucket] = site["status_codes"].get(code_bucket, 0) + 1
            # Only count real visitors (exclude monitoring/bot user agents)
            if not self._BOT_PATTERNS.search(ua):
                site["unique_ips"].add(ip)

            if len(recent_requests) < 50:
                recent_requests.append({
                    "ts": ts,
                    "method": method,
                    "path": path,
                    "status": status_code,
                    "ip": ip,
                    "site": site_name,
                    "ua": m.group("ua"),
                })

        rpm = total_requests / (window / 60) if total_requests > 0 else 0

        serialized_sites: dict[str, Any] = {}
        for name, data in sites.items():
            serialized_sites[name] = {
                "total_requests": data["total_requests"],
                "status_codes": data["status_codes"],
                "unique_visitors": len(data["unique_ips"]),
                "rpm": round(data["total_requests"] / (window / 60), 1),
                "period_minutes": window // 60,
            }

        recent_requests.sort(key=lambda r: r.get("ts", 0), reverse=True)

        return {
            "sites": serialized_sites,
            "totals": {"rpm": round(rpm, 1), "total_requests": total_requests},
            "recent_requests": recent_requests[:50],
        }

    # ══════════════════════════════════════════════════════════════
    #  Web server detection & per-site log parsing
    # ══════════════════════════════════════════════════════════════

    # Common log paths per web server type
    _LOG_PATHS = {
        "nginx": [
            "/var/log/nginx/*access*.log",
            "/var/log/nginx/*.log",
        ],
        "apache": [
            "/var/log/apache2/*access*.log",
            "/var/log/apache2/*.log",
            "/var/log/httpd/*access_log*",
            "/var/log/httpd/*.log",
        ],
    }

    async def detect_web_server(self, server: dict[str, Any], url_host: str = "") -> dict[str, Any]:
        """Auto-detect web server type, per-vhost log paths, and available log files.

        Args:
            server:   Server dict with SSH credentials.
            url_host: Optional bare hostname (e.g. ``joshuagoth.com``) used to
                      score the best log-path suggestion for a specific site.
        """
        conn = await self._get_ssh_conn(server)
        sudo_pass = server.get("sudo_password")

        # ── 1. Detect installed web servers ───────────────────────
        detect_cmd = (
            "which nginx 2>/dev/null && echo '---NGINX---'; "
            "which apache2 2>/dev/null && echo '---APACHE2---'; "
            "which httpd 2>/dev/null && echo '---HTTPD---'; "
            "echo '---DONE---'"
        )
        raw = await self._ssh_cmd(conn, detect_cmd)

        web_servers = []
        if "---NGINX---" in raw:
            web_servers.append("nginx")
        if "---APACHE2---" in raw or "---HTTPD---" in raw:
            web_servers.append("apache")

        # ── 2. Parse per-vhost log paths from site configs ────────
        # vhost_map: { hostname → access_log_path }
        vhost_map: dict[str, str] = {}

        if "nginx" in web_servers:
            # -R follows symlinks: sites-enabled entries are usually symlinks into sites-available
            cfg_cmd = (
                "grep -Rn 'server_name\\|access_log' /etc/nginx/sites-enabled/ 2>/dev/null; "
                "grep -Rn 'server_name\\|access_log' /etc/nginx/conf.d/ 2>/dev/null"
            )
            cfg_raw = await self._ssh_cmd(conn, cfg_cmd)
            _fd: dict[str, dict] = {}
            for cfg_line in cfg_raw.splitlines():
                parts = cfg_line.split(":", 2)
                if len(parts) < 3:
                    continue
                fname, content = parts[0], parts[2].strip()
                if fname not in _fd:
                    _fd[fname] = {"names": [], "log": None}
                if content.startswith("server_name "):
                    names = content[len("server_name "):].rstrip(";").split()
                    _fd[fname]["names"].extend(
                        n.lstrip("*.").lower() for n in names if n not in ("_", "")
                    )
                elif content.startswith("access_log ") and _fd[fname]["log"] is None:
                    path = content[len("access_log "):].split()[0].rstrip(";")
                    if path != "off" and ".log" in path:
                        _fd[fname]["log"] = path
            for data in _fd.values():
                if data["log"]:
                    for name in data["names"]:
                        vhost_map[name] = data["log"]

        if "apache" in web_servers:
            cfg_cmd = (
                "grep -Rn 'ServerName\\|CustomLog' /etc/apache2/sites-enabled/ 2>/dev/null; "
                "grep -Rn 'ServerName\\|CustomLog' /etc/httpd/conf.d/ 2>/dev/null"
            )
            cfg_raw = await self._ssh_cmd(conn, cfg_cmd)
            _fd2: dict[str, dict] = {}
            for cfg_line in cfg_raw.splitlines():
                parts = cfg_line.split(":", 2)
                if len(parts) < 3:
                    continue
                fname, content = parts[0], parts[2].strip()
                if fname not in _fd2:
                    _fd2[fname] = {"names": [], "log": None}
                if content.startswith("ServerName ") and not _fd2[fname]["names"]:
                    name = content[len("ServerName "):].strip().lower()
                    if name:
                        _fd2[fname]["names"].append(name)
                elif content.startswith("CustomLog ") and _fd2[fname]["log"] is None:
                    path = content[len("CustomLog "):].split()[0].rstrip(";")
                    if "/log" in path:
                        _fd2[fname]["log"] = path
            for data in _fd2.values():
                if data["log"]:
                    for name in data["names"]:
                        vhost_map[name] = data["log"]

        # ── 3. Scan glob paths to find all available log files ────
        log_files = []
        for ws_type in web_servers:
            for glob_path in self._LOG_PATHS[ws_type]:
                ls_cmd = f"ls -1 {glob_path} 2>/dev/null"
                if sudo_pass:
                    result = await self._ssh_sudo_cmd(conn, ls_cmd, sudo_pass)
                else:
                    result = await self._ssh_cmd(conn, ls_cmd)
                for line in result.strip().split("\n"):
                    line = line.strip()
                    if line and not line.startswith("ls:") and line.endswith(".log"):
                        log_files.append({"path": line, "web_server": ws_type})

        # ── 4. Score the best log path for the requested URL ──────
        suggested_path: str | None = None
        if url_host:
            bare = url_host[4:] if url_host.startswith("www.") else url_host
            for candidate in (url_host, bare, "www." + bare):
                if candidate in vhost_map:
                    suggested_path = vhost_map[candidate]
                    break
            if not suggested_path:
                # Prefix / substring fallback
                prefix = bare.split(".")[0]
                for host, path in vhost_map.items():
                    if host.startswith(prefix) or prefix in host:
                        suggested_path = path
                        break
        if not suggested_path:
            suggested_path = log_files[0]["path"] if log_files else None

        return {
            "web_servers": web_servers,
            "log_files": log_files,
            "vhost_map": vhost_map,
            "suggested_path": suggested_path,
        }

    async def get_site_detail(
        self,
        server: dict[str, Any],
        website: dict[str, Any],
        minutes: int = 5,
    ) -> dict[str, Any]:
        """Get detailed traffic stats for a specific website from its server logs.

        Returns top pages, status code breakdown, recent requests, user agents,
        and server system metrics — similar to the unified monitor drill-down.
        """
        conn = await self._get_ssh_conn(server)
        sudo_pass = server.get("sudo_password")

        # Determine which log file to read
        log_path = website.get("log_path")
        if not log_path:
            # Auto-detect: try nginx first, then apache
            log_path = "/var/log/nginx/*access*.log"
        else:
            # If the configured path is a directory, look for access logs inside it
            # or fall back to the nginx default glob
            is_dir = await self._ssh_cmd(conn, f"test -d {log_path} && echo dir || echo file")
            if is_dir.strip() == "dir":
                log_path = "/var/log/nginx/*access*.log"

        cmd = f"tail -n 15000 {log_path} 2>/dev/null || echo ''"
        if sudo_pass:
            raw = await self._ssh_sudo_cmd(conn, cmd, sudo_pass)
        else:
            raw = await self._ssh_cmd(conn, cmd)

        # Extract the hostname from the website URL for filtering
        url_host = (website.get("url") or "").replace("https://", "").replace("http://", "").split("/")[0].lower()

        from datetime import datetime as dt
        window = minutes * 60
        cutoff = time.time() - window

        # Reuse the same regex as _ssh_nginx
        log_re = re.compile(
            r'(?:(?P<vhost>[a-zA-Z0-9._-]+)\s+)?'
            r'(?P<ip>[\d.]+)\s+\S+\s+\S+\s+'
            r'\[(?P<ts>[^\]]+)\]\s+'
            r'"(?P<method>\S+)\s+(?P<path>\S+)\s+\S+"\s+'
            r'(?P<status>\d+)\s+(?P<bytes>\d+)\s+'
            r'"(?P<ref>[^"]*)"\s+"(?P<ua>[^"]*)"'
        )
        file_header_re = re.compile(r'^==> .*/(?P<fname>[^/]+?)(?:\.access)?\.log <==$')
        _GENERIC_LOG_NAMES = {"access", "error", "default", "nginx", "combined", "main"}
        current_file_site: str | None = None

        pages: dict[str, int] = {}
        status_codes: dict[str, int] = {"2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0}
        unique_ips: set[str] = set()
        user_agents: dict[str, int] = {"Browser": 0, "Bot": 0, "Monitor": 0}
        device_types: dict[str, int] = {"desktop": 0, "mobile": 0, "tablet": 0}
        recent_requests: list[dict[str, Any]] = []
        total_requests = 0
        total_bytes = 0

        for line in raw.strip().split("\n"):
            fh = file_header_re.match(line.strip())
            if fh:
                fname = fh.group("fname")
                current_file_site = None if fname in _GENERIC_LOG_NAMES else fname
                continue

            m = log_re.search(line)
            if not m:
                continue

            try:
                ts_str = m.group("ts")
                ts_dt = dt.strptime(ts_str, "%d/%b/%Y:%H:%M:%S %z")
                ts = ts_dt.timestamp()
            except (ValueError, TypeError):
                continue
            if ts < cutoff:
                continue

            # Filter to this specific site
            vhost = m.group("vhost") or current_file_site
            if vhost:
                vhost_lower = vhost.lower()
                # Match by exact hostname, www. prefix, bare label, or
                # vhost-is-parent checks (e.g. "joshuagoth" matches "joshuagoth.com",
                # "www.joshuagoth.com" matches "joshuagoth.com")
                if url_host and vhost_lower != url_host:
                    # Strip leading www. from both sides for comparison
                    bare_vhost = vhost_lower[4:] if vhost_lower.startswith("www.") else vhost_lower
                    bare_url = url_host[4:] if url_host.startswith("www.") else url_host
                    prefix = bare_url.split(".")[0]
                    if (bare_vhost != bare_url
                            and vhost_lower != prefix
                            and bare_vhost != prefix
                            and not bare_url.startswith(bare_vhost + ".")):
                        continue
            # else: no vhost in log line and no file-header hint — standard
            # combined format; assume traffic belongs to this website (the
            # user pointed the log_path at the correct file).

            total_requests += 1
            status_code = int(m.group("status"))
            ip = m.group("ip")
            method = m.group("method")
            path = m.group("path")
            ua = m.group("ua")
            bsent = int(m.group("bytes")) if m.group("bytes").isdigit() else 0
            total_bytes += bsent

            # Status code buckets
            bucket = f"{status_code // 100}xx"
            if bucket in status_codes:
                status_codes[bucket] += 1

            # Page tracking (skip static assets)
            if not self._STATIC_EXTS.search(path):
                pages[path] = pages.get(path, 0) + 1

            # Visitor tracking (exclude bots)
            if not self._BOT_PATTERNS.search(ua):
                unique_ips.add(ip)

            # User agent classification
            if self._BOT_PATTERNS.search(ua):
                if "httpx" in ua.lower() or "monitoring" in ua.lower():
                    user_agents["Monitor"] += 1
                else:
                    user_agents["Bot"] += 1
            else:
                user_agents["Browser"] += 1
                # Device type classification (only for browsers)
                ua_lower = ua.lower()
                if "ipad" in ua_lower or "tablet" in ua_lower or ("android" in ua_lower and "mobile" not in ua_lower):
                    device_types["tablet"] += 1
                elif self._MOBILE_UA.search(ua):
                    device_types["mobile"] += 1
                else:
                    device_types["desktop"] += 1

            recent_requests.append({
                "ts": ts,
                "method": method,
                "path": path,
                "status": status_code,
                "ip": ip,
                "ua": ua,
                "bytes": bsent,
                "site": url_host,
            })

        recent_requests.sort(key=lambda r: r.get("ts", 0), reverse=True)

        top_pages = sorted(pages.items(), key=lambda x: -x[1])[:20]

        # Get server system metrics from cache
        ssh_data = self.status_cache.get(f"ssh:{server['id']}", {})
        system_metrics = ssh_data.get("metrics", {})
        services = ssh_data.get("services", [])
        pm2 = ssh_data.get("pm2", [])
        fail2ban = ssh_data.get("fail2ban", {})

        # Parse active connections and keep only core protocol types
        raw_connections = system_metrics.get("raw_connections", "")
        connection_types = self._summarize_connection_types(raw_connections)

        return {
            "traffic": {
                "name": website.get("name", url_host),
                "requests": total_requests,
                "unique_visitors": len(unique_ips),
                "req_per_min": round(total_requests / max(minutes, 1), 1),
                "top_pages": [{"path": p, "hits": h} for p, h in top_pages],
                "status_codes": status_codes,
                "user_agents": user_agents,
                "device_types": device_types,
                "bytes": total_bytes,
                "recent_requests": recent_requests[:20],
                "period_minutes": minutes,
            },
            "connection_types": connection_types,
            "system": system_metrics,
            "server_name": server.get("name", "Unknown"),
            "services": services,
            "pm2": pm2,
            "fail2ban": fail2ban,
        }

    # ══════════════════════════════════════════════════════════════
    #  Web Analytics (deep nginx log parse)
    # ══════════════════════════════════════════════════════════════

    _BOT_PATTERNS = re.compile(
        r'bot|spider|crawler|scrapy|curl|wget|python-requests|python-urllib|'
        r'python-httpx|httpx/|centienc|'
        r'go-http|java/|perl/|libwww|nmap|masscan|zgrab|censys|shodan|'
        r'dataforseo|semrush|ahrefs|mj12bot|dotbot|blexbot|yandexbot|'
        r'bingbot|googlebot|duckduckbot|baiduspider|slurp|facebot|'
        r'twitterbot|applebot|linkedinbot|headlesschrome|phantom|selenium|'
        r'scaninfo|nuclei|nikto|sqlmap',
        re.IGNORECASE,
    )
    _STATIC_EXTS = re.compile(
        r'\.(css|js|png|jpg|jpeg|gif|svg|ico|woff|woff2|ttf|eot|map|webp|'
        r'mp4|mp3|pdf|zip|gz|tar|exe|dmg|deb|apk|xml|txt|json|webmanifest|'
        r'otf|avif)(\?.*)?$',
        re.IGNORECASE,
    )
    _MOBILE_UA = re.compile(r'Mobile|Android|iPhone|iPad|iPod|BlackBerry|IEMobile|Opera Mini', re.IGNORECASE)
    _TABLET_UA = re.compile(r'iPad|Android(?!.*Mobile)|Tablet|kindle|silk|GT-P|GT-N|SM-T', re.IGNORECASE)
    _SEARCH_REFS = re.compile(
        r'(google|bing|yahoo|duckduckgo|baidu|yandex|ecosia|brave|kagi|startpage)\.',
        re.IGNORECASE,
    )
    _SOCIAL_REFS = re.compile(
        r'(facebook\.com|twitter\.com|instagram\.com|linkedin\.com|reddit\.com|'
        r'pinterest\.com|tiktok\.com|youtube\.com|t\.co|snapchat\.com|tumblr\.com|'
        r'discord\.com|telegram\.org|whatsapp\.com|news\.ycombinator\.com)',
        re.IGNORECASE,
    )
    _SCANNER_UA_RE = re.compile(
        r'nikto|masscan|zgrab|nmap|sqlmap|dirbuster|gobuster|wfuzz|ffuf|'
        r'burpsuite|acunetix|nessus|w3af|openvas|metasploit|nuclei|'
        r'censys|shodan|havij|commix|appscan|webinspect|vega|skipfish|'
        r'paros|zaproxy|owasp-zap|struts2?-vuln|jexboss|jndi:',
        re.IGNORECASE,
    )
    _HACK_PATH_RE = re.compile(
        r'\.\./|%2e%2e|%252e|/etc/passwd|/etc/shadow|/etc/hosts'
        r'|\.env$|\.env\.|\.git/config|\.git/HEAD|\.htaccess|\.htpasswd'
        r'|wp-login\.php|xmlrpc\.php'
        r'|phpmyadmin|/pma/|adminer\.php'
        r'|UNION.{0,25}SELECT|OR.{0,8}1=1|DROP.{0,8}TABLE'
        r'|<script|javascript:|onerror=|onload=|document\.cookie'
        r'|/bin/sh|/bin/bash|cmd\.exe|;cat\s|wget\shttp|curl\shttp'
        r'|eval\(|base64_decode|system\(|exec\(|passthru\('
        r'|shell\.php|c99\.php|r57\.php|webshell|backdoor\.php',
        re.IGNORECASE,
    )

    def _classify_attack_type(self, path: str, ref: str, method: str, status: int) -> str | None:
        """Classify a single request as a known attack type, or None if benign."""
        combined = path + (ref or "")
        pl = path.lower()
        if re.search(r'\.\./|%2e%2e|%252e|/etc/passwd|/etc/shadow|\.htpasswd|\.git/config|\.htaccess', path, re.I):
            return "Path Traversal"
        if re.search(r'\.env$|\.env\.|\.git/|wp-config\.php|config\.php|settings\.py|\.aws/|\.ssh/', path, re.I):
            return "Config File Probe"
        if re.search(r'wp-admin|wp-login\.php|xmlrpc\.php|/admin\.php|/manager/', pl):
            return "CMS/Admin Probe"
        if re.search(r'phpmyadmin|/pma/|adminer\.php|phpinfo\.php', pl):
            return "DB Admin Probe"
        if re.search(r'UNION.{0,25}SELECT|OR.{0,8}1=1|DROP.{0,8}TABLE|sleep\(\d|1=1--', combined, re.I):
            return "SQL Injection"
        if re.search(r'<script|javascript:|onerror=|onload=|alert\(|document\.cookie', combined, re.I):
            return "XSS Attempt"
        if re.search(r'/bin/sh|/bin/bash|cmd\.exe|;cat\s|wget\shttp|curl\shttp|eval\(|system\(|exec\(|passthru\(', path, re.I):
            return "Command Injection"
        if re.search(r'shell\.php|c99\.php|r57\.php|webshell|backdoor\.php|upload\.php', pl):
            return "Webshell Probe"
        if re.search(r'jndi:|\$\{|log4j|log4shell', combined, re.I):
            return "Log4Shell / JNDI"
        if method in ("TRACE", "CONNECT", "PROPFIND", "TRACK"):
            return "Suspicious Method"
        return None

    _OS_PATTERNS = [
        ("Windows", "Windows"), ("Android", "Android"), ("iPhone", "iOS"),
        ("iPad", "iOS"), ("iPod", "iOS"), ("Mac OS X", "macOS"),
        ("CrOS", "ChromeOS"), ("Linux", "Linux"),
    ]

    def _detect_os(self, ua: str) -> str:
        for token, name in self._OS_PATTERNS:
            if token in ua:
                return name
        return "Other"

    def _detect_browser(self, ua: str) -> str:
        if "Edg/" in ua or "Edge/" in ua:
            return "Edge"
        if "Firefox/" in ua:
            return "Firefox"
        if "Chrome/" in ua:
            return "Chrome"
        if "Safari/" in ua:
            return "Safari"
        if "MSIE" in ua or "Trident/" in ua:
            return "IE"
        return "Other"

    def _classify_source(self, ref: str) -> str:
        if not ref or ref == "-" or ref.startswith("/"):
            return "direct"
        if self._SEARCH_REFS.search(ref):
            return "search"
        if self._SOCIAL_REFS.search(ref):
            return "social"
        return "referral"

    def _extract_search_query(self, ref: str) -> str | None:
        try:
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(ref)
            qs = parse_qs(parsed.query)
            for key in ("q", "query", "search", "p", "text", "s"):
                if key in qs and qs[key]:
                    return qs[key][0].strip()
        except Exception:
            pass
        return None

    async def get_analytics(
        self,
        server: dict[str, Any],
        days: int = 30,
        log_path: str | None = None,
    ) -> dict[str, Any]:
        """Public method: fetch analytics from a server via SSH."""
        empty: dict[str, Any] = {
            "pages": [], "topics": [], "sections": [], "traffic_by_day": [],
            "traffic_by_hour": [0] * 24, "status_codes": {},
            "top_ips": [], "referrers": [], "devices": {"mobile": 0, "desktop": 0, "bot": 0, "tablet": 0},
            "totals": {"views": 0, "unique_visitors": 0, "avg_daily": 0},
            "traffic_by_weekday": [0] * 7, "heatmap": [[0] * 24 for _ in range(7)],
            "browsers": [], "traffic_sources": {"search": 0, "social": 0, "direct": 0, "referral": 0},
            "search_queries": [], "new_vs_returning": {"new": 0, "returning": 0},
            "trending_pages": [], "page_timelines": {}, "unique_by_day": [],
            "error_breakdown": {}, "hack_attempts": [], "attacking_ips": [],
            "scanner_uas": [], "bot_categories": {}, "method_distribution": {},
            "http_versions": {}, "os": [], "countries": [], "top_404s": [],
            "sessions": {"count": 0, "pageviews": 0, "avg_pages": 0,
                         "avg_duration": 0, "bounce_rate": 0},
            "error": None,
        }
        try:
            conn = await self._get_ssh_conn(server)
            sudo_pass = server.get("sudo_password")
            return await self._ssh_analytics(conn, sudo_pass, days=days, log_path=log_path)
        except Exception as exc:
            logger.warning("Analytics SSH error for server %s: %s", server.get("id"), exc)
            empty["error"] = str(exc)
            return empty

    async def _ssh_analytics(
        self,
        conn: asyncssh.SSHClientConnection,
        sudo_pass: str | None,
        days: int = 30,
        log_path: str | None = None,
    ) -> dict[str, Any]:
        """Deep-read nginx logs and return structured analytics data."""
        from datetime import datetime, timezone
        import shlex

        # Build SSH command — use specific log file if provided, else auto-detect
        async def _ssh(c: str, timeout: int = 120) -> str:
            if sudo_pass:
                return await self._ssh_sudo_cmd(conn, c, sudo_pass, timeout=timeout)
            return await self._ssh_cmd(conn, c, timeout=timeout)

        if log_path:
            # If the stored path is actually a directory, fall through to auto-detect
            is_dir = (await _ssh(f"test -d {shlex.quote(log_path)} && echo dir || echo file", timeout=10)).strip()
            if is_dir == "dir":
                log_path = None  # fall through to auto-detect below

        if log_path:
            sp = shlex.quote(log_path)
            cmd = (
                f"(zcat {sp}-*.gz 2>/dev/null; zcat {sp}.gz 2>/dev/null; cat {sp} 2>/dev/null) "
                "| tail -n 2000000 || echo ''"
            )
            raw = await _ssh(cmd)
            log_source = log_path
        else:
            # Auto-discover: try well-known paths in order, then search if all empty
            log_source = "auto"
            raw = ""
            well_known = [
                ("nginx", "(zcat /var/log/nginx/*.gz 2>/dev/null; cat /var/log/nginx/*.log 2>/dev/null) | tail -n 2000000 || echo ''"),
                ("apache2", "(zcat /var/log/apache2/*.gz 2>/dev/null; cat /var/log/apache2/*.log 2>/dev/null) | tail -n 2000000 || echo ''"),
                ("httpd", "(zcat /var/log/httpd/*.gz 2>/dev/null; cat /var/log/httpd/*.log 2>/dev/null) | tail -n 2000000 || echo ''"),
                ("caddy", "(zcat /var/log/caddy/*.gz 2>/dev/null; cat /var/log/caddy/*.log 2>/dev/null) | tail -n 2000000 || echo ''"),
            ]
            for name, try_cmd in well_known:
                result = await _ssh(try_cmd)
                if result.strip():
                    raw = result
                    log_source = f"auto:{name}"
                    break

            # Parse nginx/apache configs to find actual log paths
            if not raw.strip():
                cfg_cmd = (
                    "grep -Rh 'access_log' /etc/nginx/sites-enabled/ /etc/nginx/conf.d/ 2>/dev/null; "
                    "grep -Rh 'CustomLog' /etc/apache2/sites-enabled/ /etc/httpd/conf.d/ 2>/dev/null"
                )
                cfg_raw = await _ssh(cfg_cmd, timeout=10)
                cfg_paths: list[str] = []
                for cfg_line in cfg_raw.splitlines():
                    cfg_line = cfg_line.strip().lstrip("#").strip()
                    for directive in ("access_log ", "CustomLog "):
                        if directive in cfg_line:
                            path_part = cfg_line.split(directive, 1)[1].split()[0].rstrip(";")
                            if path_part.startswith("/") and ".log" in path_part and ".." not in path_part:
                                if path_part not in cfg_paths:
                                    cfg_paths.append(path_part)
                if cfg_paths:
                    parts = []
                    for cp in cfg_paths[:5]:
                        scp = shlex.quote(cp)
                        parts.append(f"zcat {scp}-*.gz 2>/dev/null; zcat {scp}.gz 2>/dev/null; cat {scp} 2>/dev/null")
                    cat_cmd = f"({'; '.join(parts)}) | tail -n 2000000 || echo ''"
                    raw = await _ssh(cat_cmd)
                    if raw.strip():
                        log_source = f"auto:config ({cfg_paths[0]})"

            # Last resort: find any *access* log file under /var/log
            if not raw.strip():
                find_cmd = (
                    "find /var/log -maxdepth 3 -name '*access*' -type f "
                    "\\( -name '*.log' -o -name '*.log.*' -o -name '*.gz' \\) "
                    "2>/dev/null | head -5"
                )
                found_paths = (await _ssh(find_cmd, timeout=15)).strip()
                if found_paths:
                    # Read whatever we found
                    parts = []
                    for fp in found_paths.split("\n"):
                        fp = fp.strip()
                        if not fp:
                            continue
                        sfp = shlex.quote(fp)
                        if fp.endswith(".gz"):
                            parts.append(f"zcat {sfp} 2>/dev/null")
                        else:
                            parts.append(f"cat {sfp} 2>/dev/null")
                    if parts:
                        cat_cmd = f"({'; '.join(parts)}) | tail -n 2000000 || echo ''"
                        raw = await _ssh(cat_cmd)
                        log_source = f"auto:discovered ({found_paths.split(chr(10))[0]})"

        lines_raw = sum(1 for ln in raw.split("\n") if ln.strip())
        lines_matched = 0

        cutoff = time.time() - days * 86400

        log_re = re.compile(
            r'(?:(?P<vhost>[a-zA-Z0-9._-]+)\s+)?'
            r'(?P<ip>[\d.a-fA-F:]+)\s+\S+\s+\S+\s+'
            r'\[(?P<ts>[^\]]+)\]\s+'
            r'"(?P<method>\S+)\s+(?P<path>\S+)\s+(?P<proto>\S+)"\s+'
            r'(?P<status>\d+)\s+\S+\s+'
            r'"(?P<ref>[^"]*)"\s+"(?P<ua>[^"]*)"'
        )

        page_counts: dict[str, int] = {}
        not_found_counts: dict[str, int] = {}
        section_counts: dict[str, int] = {}
        topic_counts: dict[str, int] = {}
        day_counts: dict[str, int] = {}
        hour_counts: list[int] = [0] * 24
        status_codes: dict[str, int] = {}
        ip_counts: dict[str, int] = {}
        referrer_counts: dict[str, int] = {}
        unique_ips: set[str] = set()
        devices: dict[str, int] = {"mobile": 0, "desktop": 0, "bot": 0, "tablet": 0}
        weekday_counts: list[int] = [0] * 7  # Mon=0 .. Sun=6
        heatmap: list[list[int]] = [[0] * 24 for _ in range(7)]
        browser_counts: dict[str, int] = {}
        os_counts: dict[str, int] = {}
        # Session reconstruction: group pageviews by IP+UA within 30-min windows
        sess_map: dict[str, dict[str, Any]] = {}
        sess_agg = {"sessions": 0, "pages": 0, "dur_sum": 0.0, "dur_n": 0, "bounces": 0}

        def _close_session(st: dict[str, Any]) -> None:
            sess_agg["dur_sum"] += max(0.0, st["last"] - st["start"])
            sess_agg["dur_n"] += 1
            if st["pages"] <= 1:
                sess_agg["bounces"] += 1

        source_counts: dict[str, int] = {"search": 0, "social": 0, "direct": 0, "referral": 0}
        search_query_counts: dict[str, int] = {}
        ip_visit_count: dict[str, int] = {}
        day_unique_ips: dict[str, set] = {}
        page_day_counts: dict[str, dict[str, int]] = {}
        # Security / marketing extensions
        method_counts: dict[str, int] = {}
        http_version_counts: dict[str, int] = {}
        error_code_counts: dict[str, int] = {}
        hack_attempt_counts: dict[str, int] = {}
        attacking_ips: dict[str, int] = {}
        scanner_ua_counts: dict[str, int] = {}
        bot_categories: dict[str, int] = {}

        lines_in_window = 0
        for line in raw.split("\n"):
            m = log_re.search(line)
            if not m:
                continue
            lines_matched += 1

            ua = m.group("ua")
            method = m.group("method")
            path = m.group("path").split("?")[0]  # strip query string
            status = m.group("status")
            ip = m.group("ip")
            ref = m.group("ref")

            # Parse timestamp
            try:
                dt = datetime.strptime(m.group("ts"), "%d/%b/%Y:%H:%M:%S %z")
                ts = dt.timestamp()
            except (ValueError, TypeError):
                continue

            if ts < cutoff:
                continue
            lines_in_window += 1

            status_int = int(status)
            proto_val = (m.group("proto") or "HTTP/1.1").upper()

            # ── Security tracking (runs for ALL requests, before any skip) ──────
            method_counts[method] = method_counts.get(method, 0) + 1
            http_version_counts[proto_val] = http_version_counts.get(proto_val, 0) + 1
            if status_int >= 400:
                ec_key = str(status_int)
                error_code_counts[ec_key] = error_code_counts.get(ec_key, 0) + 1
                attacking_ips[ip] = attacking_ips.get(ip, 0) + 1
            atk = self._classify_attack_type(path, ref, method, status_int)
            if atk:
                hack_attempt_counts[atk] = hack_attempt_counts.get(atk, 0) + 1
                attacking_ips[ip] = attacking_ips.get(ip, 0) + 2  # weight attacks higher
            if self._SCANNER_UA_RE.search(ua):
                tool = "Other Scanner"
                for t_name, t_pat in (
                    ("Nikto", "nikto"), ("SQLmap", "sqlmap"), ("Nmap", "nmap"),
                    ("Masscan", "masscan"), ("Nuclei", "nuclei"), ("ZGrab", "zgrab"),
                    ("Censys", "censys"), ("Shodan", "shodan"),
                    ("DirBuster", "dirbuster"), ("GoBuster", "gobuster"),
                    ("Wfuzz", "wfuzz"), ("FFUF", "ffuf"),
                    ("Burp Suite", "burp"), ("Acunetix", "acunetix"),
                    ("Nessus", "nessus"), ("OpenVAS", "openvas"), ("w3af", "w3af"),
                ):
                    if t_pat in ua.lower():
                        tool = t_name
                        break
                scanner_ua_counts[tool] = scanner_ua_counts.get(tool, 0) + 1
                attacking_ips[ip] = attacking_ips.get(ip, 0) + 1

            # ── Bot classification + skip ────────────────────────────────────────
            if self._BOT_PATTERNS.search(ua):
                ua_lower = ua.lower()
                if any(x in ua_lower for x in ("googlebot", "bingbot", "slurp", "duckduckbot", "baiduspider", "yandexbot")):
                    cat = "Search Crawler"
                elif any(x in ua_lower for x in ("facebot", "twitterbot", "linkedinbot", "applebot", "pinterestbot")):
                    cat = "Social Bot"
                elif any(x in ua_lower for x in ("semrush", "ahrefs", "mj12bot", "dotbot", "blexbot", "dataforseo")):
                    cat = "SEO Crawler"
                elif any(x in ua_lower for x in ("nikto", "nmap", "masscan", "zgrab", "nuclei", "sqlmap", "censys", "shodan")):
                    cat = "Security Scanner"
                elif any(x in ua_lower for x in ("curl", "wget", "python-requests", "python-urllib", "httpx", "go-http", "java/")):
                    cat = "Automation/Script"
                else:
                    cat = "Other Bot"
                bot_categories[cat] = bot_categories.get(cat, 0) + 1
                devices["bot"] += 1
                continue  # exclude bots from visitor / traffic counts

            # Skip non-GET requests for page analytics
            if method not in ("GET", "HEAD"):
                pass  # still count status/ip for non-GET

            # Skip static assets for page/topic counts
            is_static = bool(self._STATIC_EXTS.search(path))

            day_key = dt.strftime("%Y-%m-%d")
            day_counts[day_key] = day_counts.get(day_key, 0) + 1
            hour_counts[dt.hour] += 1

            status_bucket = f"{status[0]}xx"
            status_codes[status_bucket] = status_codes.get(status_bucket, 0) + 1

            ip_counts[ip] = ip_counts.get(ip, 0) + 1
            unique_ips.add(ip)

            # Device type
            if self._TABLET_UA.search(ua):
                devices["tablet"] += 1
            elif self._MOBILE_UA.search(ua):
                devices["mobile"] += 1
            else:
                devices["desktop"] += 1

            # Weekday / heatmap
            weekday = dt.weekday()  # Mon=0, Sun=6
            weekday_counts[weekday] += 1
            heatmap[weekday][dt.hour] += 1

            # Daily unique IPs
            if day_key not in day_unique_ips:
                day_unique_ips[day_key] = set()
            day_unique_ips[day_key].add(ip)

            # New vs returning (count visits per IP)
            ip_visit_count[ip] = ip_visit_count.get(ip, 0) + 1

            # Browser / OS
            browser = self._detect_browser(ua)
            browser_counts[browser] = browser_counts.get(browser, 0) + 1
            os_name = self._detect_os(ua)
            os_counts[os_name] = os_counts.get(os_name, 0) + 1

            # Traffic source
            source = self._classify_source(ref)
            source_counts[source] += 1

            # Search query extraction
            if source == "search":
                sq = self._extract_search_query(ref)
                if sq:
                    sq_key = sq.lower()[:80]
                    search_query_counts[sq_key] = search_query_counts.get(sq_key, 0) + 1

            # Referrer host (for referrers table)
            if ref and ref != "-" and not ref.startswith("/"):
                try:
                    from urllib.parse import urlparse
                    parsed_ref = urlparse(ref)
                    ref_host = parsed_ref.netloc.lower().replace("www.", "")
                    if ref_host and len(ref_host) > 3:
                        referrer_counts[ref_host] = referrer_counts.get(ref_host, 0) + 1
                except Exception:
                    pass

            if is_static:
                continue

            # Session tracking (human pageviews only)
            if method in ("GET", "HEAD"):
                skey = f"{ip}|{ua[:120]}"
                st = sess_map.get(skey)
                if st is None or ts - st["last"] > 1800:
                    if st is not None:
                        _close_session(st)
                    st = {"start": ts, "last": ts, "pages": 0}
                    sess_map[skey] = st
                    sess_agg["sessions"] += 1
                st["pages"] += 1
                st["last"] = ts
                sess_agg["pages"] += 1

            # Normalize path
            clean_path = path.rstrip("/") or "/"
            if not clean_path:
                clean_path = "/"

            page_counts[clean_path] = page_counts.get(clean_path, 0) + 1
            if status_int == 404 and method in ("GET", "HEAD"):
                not_found_counts[clean_path] = not_found_counts.get(clean_path, 0) + 1

            # Per-page daily tracking (for timelines + trends)
            if clean_path not in page_day_counts:
                page_day_counts[clean_path] = {}
            page_day_counts[clean_path][day_key] = page_day_counts[clean_path].get(day_key, 0) + 1

            # Section: first path segment
            parts = [p for p in clean_path.split("/") if p]
            if parts:
                section = "/" + parts[0]
            else:
                section = "/"
            section_counts[section] = section_counts.get(section, 0) + 1

            # Topics: extract slug from 2nd segment (blog posts, tools, etc.)
            if len(parts) >= 2:
                slug = parts[1]
                # Convert slug to readable topic name
                topic = slug.replace("-", " ").replace("_", " ").title()
                if topic and len(topic) > 1:
                    topic_counts[topic] = topic_counts.get(topic, 0) + 1

        # Sort and limit results
        def top_n(d: dict[str, int], n: int = 20) -> list[dict[str, Any]]:
            return [{"name": k, "count": v} for k, v in sorted(d.items(), key=lambda x: -x[1])[:n]]

        total_views = sum(day_counts.values())
        avg_daily = round(total_views / max(days, 1), 1)

        # Build daily traffic ordered by date
        from datetime import timedelta
        end_dt = datetime.now(tz=timezone.utc)
        traffic_by_day = []
        for i in range(days - 1, -1, -1):
            dk = (end_dt - timedelta(days=i)).strftime("%Y-%m-%d")
            traffic_by_day.append({"date": dk, "count": day_counts.get(dk, 0)})

        date_keys = [x["date"] for x in traffic_by_day]

        # Daily unique visitors
        unique_by_day = [len(day_unique_ips.get(dk, set())) for dk in date_keys]

        # New vs returning (1 visit = new, 2+ visits = returning)
        new_visitors = sum(1 for cnt in ip_visit_count.values() if cnt == 1)
        returning_visitors = sum(1 for cnt in ip_visit_count.values() if cnt > 1)

        # Trending pages: compare recent 1/3 vs early 1/3 of the period
        top_pages_list = top_n(page_counts, 20)
        third_n = max(1, days // 3)
        early_keys = set(date_keys[:third_n])
        recent_keys = set(date_keys[-third_n:])

        def page_trend(page_name: str) -> int:
            day_data = page_day_counts.get(page_name, {})
            early = sum(day_data.get(d, 0) for d in early_keys)
            recent = sum(day_data.get(d, 0) for d in recent_keys)
            if early == 0:
                return 100 if recent > 0 else 0
            return round((recent - early) / early * 100)

        trending_pages = [
            {"name": p["name"], "count": p["count"], "trend_pct": page_trend(p["name"])}
            for p in top_pages_list
        ]

        # Per-page daily timelines for drill-down (top 20 pages)
        page_timelines = {
            p["name"]: [page_day_counts.get(p["name"], {}).get(dk, 0) for dk in date_keys]
            for p in top_pages_list
        }

        # Close any still-open sessions
        for st in sess_map.values():
            _close_session(st)

        sessions_block = {
            "count": sess_agg["sessions"],
            "pageviews": sess_agg["pages"],
            "avg_pages": round(sess_agg["pages"] / max(sess_agg["sessions"], 1), 1),
            "avg_duration": round(sess_agg["dur_sum"] / max(sess_agg["dur_n"], 1)),
            "bounce_rate": round(sess_agg["bounces"] / max(sess_agg["dur_n"], 1) * 100, 1),
        }

        # Browser list sorted
        browser_list = [
            {"name": k, "count": v}
            for k, v in sorted(browser_counts.items(), key=lambda x: -x[1])
        ]

        os_list = [
            {"name": k, "count": v}
            for k, v in sorted(os_counts.items(), key=lambda x: -x[1])
        ]

        # ── Geo enrichment for top IPs (bounded, cached in va_geo_cache) ──
        country_ip_counts: dict[str, int] = {}
        geo_by_ip: dict[str, dict[str, str]] = {}
        try:
            import ipaddress as _ipaddr
            ranked_ips = sorted(unique_ips, key=lambda i: -ip_counts.get(i, 0))[:60]
            sem = asyncio.Semaphore(6)

            async def _resolve_geo(ip: str) -> None:
                try:
                    addr = _ipaddr.ip_address(ip)
                    if not addr.is_global:
                        return
                except ValueError:
                    return
                try:
                    cached = await self.db.va_geo_get(ip)
                    if cached is None:
                        async with sem:
                            async with httpx.AsyncClient(timeout=5) as client:
                                r = await client.get(f"https://ipinfo.io/{ip}/json")
                                data = r.json() if r.status_code == 200 else {}
                            geo = {
                                "country": (data.get("country") or "")[:8],
                                "country_name": "",
                                "region": (data.get("region") or "")[:80],
                                "city": (data.get("city") or "")[:80],
                                "org": (data.get("org") or "")[:120],
                            }
                            await self.db.va_geo_put(ip, geo)
                            cached = geo
                    if cached and (cached.get("country") or cached.get("city")):
                        geo_by_ip[ip] = {
                            "country": cached.get("country", ""),
                            "city": cached.get("city", ""),
                            "org": cached.get("org", ""),
                        }
                        cc = cached.get("country") or "??"
                        country_ip_counts[cc] = country_ip_counts.get(cc, 0) + 1
                except Exception:
                    pass

            await asyncio.gather(*[_resolve_geo(ip) for ip in ranked_ips])
        except Exception as exc:
            logger.debug("Analytics geo enrichment failed: %s", exc)

        countries_list = [
            {"name": k, "count": v}
            for k, v in sorted(country_ip_counts.items(), key=lambda x: -x[1])
        ]

        # Find peak publishing hour (hour with most traffic)
        peak_hour = hour_counts.index(max(hour_counts)) if hour_counts else 0

        top_ips_list = top_n(ip_counts, 15)
        for entry in top_ips_list:
            geo = geo_by_ip.get(entry["name"])
            if geo:
                entry["geo"] = geo

        return {
            "pages": top_n(page_counts, 25),
            "topics": top_n(topic_counts, 20),
            "sections": top_n(section_counts, 15),
            "traffic_by_day": traffic_by_day,
            "traffic_by_hour": hour_counts,
            "status_codes": status_codes,
            "top_ips": top_ips_list,
            "referrers": top_n(referrer_counts, 15),
            "devices": devices,
            "os": os_list,
            "countries": countries_list,
            "sessions": sessions_block,
            "top_404s": top_n(not_found_counts, 15),
            "totals": {
                "views": total_views,
                "unique_visitors": len(unique_ips),
                "avg_daily": avg_daily,
                "peak_hour": peak_hour,
            },
            "traffic_by_weekday": weekday_counts,
            "heatmap": heatmap,
            "browsers": browser_list,
            "traffic_sources": source_counts,
            "search_queries": top_n(search_query_counts, 15),
            "new_vs_returning": {"new": new_visitors, "returning": returning_visitors},
            "trending_pages": trending_pages,
            "page_timelines": page_timelines,
            "unique_by_day": unique_by_day,
            # Diagnostics
            "_diag": {
                "lines_raw": lines_raw,
                "lines_matched": lines_matched,
                "lines_in_window": lines_in_window,
                "log_source": log_source,
                "days": days,
            },
            # Security / marketing fields
            "error_breakdown": {k: v for k, v in sorted(error_code_counts.items())},
            "hack_attempts": [
                {"name": k, "count": v}
                for k, v in sorted(hack_attempt_counts.items(), key=lambda x: -x[1])
            ],
            "attacking_ips": [
                {"name": k, "count": v}
                for k, v in sorted(attacking_ips.items(), key=lambda x: -x[1])[:20]
            ],
            "scanner_uas": [
                {"name": k, "count": v}
                for k, v in sorted(scanner_ua_counts.items(), key=lambda x: -x[1])
            ],
            "bot_categories": bot_categories,
            "method_distribution": method_counts,
            "http_versions": http_version_counts,
            "error": None,
        }

    async def _ssh_fail2ban(self, conn: asyncssh.SSHClientConnection, sudo_pass: str | None = None) -> dict[str, Any]:
        """Query fail2ban status via SSH."""
        if sudo_pass:
            raw_status = await self._ssh_sudo_cmd(conn, "fail2ban-client status", sudo_pass)
        else:
            raw_status = await self._ssh_cmd(conn, "fail2ban-client status 2>/dev/null || sudo fail2ban-client status 2>/dev/null || echo ''")

        total_banned = 0
        active_bans = 0
        jails: list[dict[str, Any]] = []

        jail_match = re.search(r'Jail list:\s*(.+)', raw_status)
        if jail_match:
            jail_names = [j.strip() for j in jail_match.group(1).split(",") if j.strip()]
            for jail in jail_names:
                if sudo_pass:
                    jail_raw = await self._ssh_sudo_cmd(conn, f"fail2ban-client status {jail}", sudo_pass)
                else:
                    jail_raw = await self._ssh_cmd(conn, f"fail2ban-client status {jail} 2>/dev/null || sudo fail2ban-client status {jail} 2>/dev/null || echo ''")

                currently = 0
                total = 0
                m = re.search(r'Currently banned:\s*(\d+)', jail_raw)
                if m:
                    currently = int(m.group(1))
                m = re.search(r'Total banned:\s*(\d+)', jail_raw)
                if m:
                    total = int(m.group(1))

                banned_ips = []
                m = re.search(r'Banned IP list:\s*(.+)', jail_raw)
                if m:
                    banned_ips = m.group(1).strip().split()

                active_bans += currently
                total_banned += total
                jails.append({
                    "name": jail,
                    "currently_banned": currently,
                    "total_banned": total,
                    "banned_ips": banned_ips[:20],
                })

        return {
            "total_banned": total_banned,
            "active_bans": active_bans,
            "jails": jails,
        }

    async def _ssh_apache(self, conn: asyncssh.SSHClientConnection, sudo_pass: str | None = None) -> dict[str, Any]:
        """Parse recent Apache access logs via SSH."""
        cmd = (
            "tail -n 5000 /var/log/apache2/*access*.log 2>/dev/null || "
            "tail -n 5000 /var/log/httpd/*access*.log 2>/dev/null || "
            "tail -n 5000 /var/log/apache2/*.log 2>/dev/null || "
            "tail -n 5000 /var/log/httpd/*.log 2>/dev/null || echo ''"
        )
        if sudo_pass:
            raw = await self._ssh_sudo_cmd(conn, cmd, sudo_pass)
        else:
            raw = await self._ssh_cmd(conn, cmd)

        window = 300
        cutoff = time.time() - window
        sites: dict[str, dict[str, Any]] = {}
        recent_requests: list[dict[str, Any]] = []
        total_requests = 0

        # Apache combined/common log format:
        #   IP - - [ts] "METHOD path HTTP/x.x" status bytes "ref" "ua"
        # Also support vhost-prefixed: "vhost:port IP ..."
        log_re = re.compile(
            r'(?:(?P<vhost>[a-zA-Z0-9._-]+)(?::\d+)?\s+)?'
            r'(?P<ip>[\d.]+)\s+\S+\s+\S+\s+'
            r'\[(?P<ts>[^\]]+)\]\s+'
            r'"(?P<method>\S+)\s+(?P<path>\S+)\s+\S+"\s+'
            r'(?P<status>\d+)\s+(?P<bytes>\d+|-)'
            r'(?:\s+"(?P<ref>[^"]*)"\s+"(?P<ua>[^"]*)")?'
        )
        file_header_re = re.compile(r'^==> .*/(?P<fname>[^/]+?)(?:\.access)?(?:_log|\.log) <==$')
        _GENERIC_LOG_NAMES = {"access", "error", "default", "apache", "apache2", "httpd", "combined", "main", "other_vhosts_access"}
        current_file_site: str | None = None

        from datetime import datetime as _dt
        for line in raw.strip().split("\n"):
            fh = file_header_re.match(line.strip())
            if fh:
                fname = fh.group("fname")
                current_file_site = None if fname in _GENERIC_LOG_NAMES else fname
                continue
            m = log_re.search(line)
            if not m:
                continue
            try:
                ts_str = m.group("ts")
                dt = _dt.strptime(ts_str, "%d/%b/%Y:%H:%M:%S %z")
                ts = dt.timestamp()
            except (ValueError, TypeError):
                continue
            if ts < cutoff:
                continue

            total_requests += 1
            status_code = int(m.group("status"))
            ip = m.group("ip")

            site_name = m.group("vhost") or current_file_site or "default"
            site = sites.setdefault(site_name, {
                "total_requests": 0,
                "status_codes": {},
                "unique_ips": set(),
            })
            site["total_requests"] += 1
            code_bucket = str(status_code)
            site["status_codes"][code_bucket] = site["status_codes"].get(code_bucket, 0) + 1
            ua = m.group("ua") or ""
            if not self._BOT_PATTERNS.search(ua):
                site["unique_ips"].add(ip)

            if len(recent_requests) < 50:
                recent_requests.append({
                    "ts": ts,
                    "method": m.group("method"),
                    "path": m.group("path"),
                    "status": status_code,
                    "ip": ip,
                    "site": site_name,
                    "ua": ua,
                })

        rpm = total_requests / (window / 60) if total_requests > 0 else 0

        serialized_sites: dict[str, Any] = {}
        for name, data in sites.items():
            serialized_sites[name] = {
                "total_requests": data["total_requests"],
                "status_codes": data["status_codes"],
                "unique_visitors": len(data["unique_ips"]),
                "rpm": round(data["total_requests"] / (window / 60), 1),
                "period_minutes": window // 60,
            }

        recent_requests.sort(key=lambda r: r.get("ts", 0), reverse=True)

        return {
            "sites": serialized_sites,
            "totals": {"rpm": round(rpm, 1), "total_requests": total_requests},
            "recent_requests": recent_requests[:50],
        }

    # ══════════════════════════════════════════════════════════════
    #  Proxmox monitoring (API)
    #  ══════════════════════════════════════════════════════════════

    async def _proxmox_loop(self) -> None:
        """Poll each configured Proxmox node for container/VM stats."""
        while self._running:
            try:
                nodes = await self.db.list_proxmox_nodes(enabled_only=True)
                tasks = [self._poll_proxmox(n) for n in nodes]
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Proxmox loop error: %s", e)
            interval = int(await self.db.get_setting("check_interval", "10"))
            await asyncio.sleep(max(interval * 3, 30))

    async def _poll_proxmox(self, node: dict[str, Any]) -> None:
        """Fetch LXC/VM stats from a Proxmox node via API token."""
        host = node["host"]
        port = node.get("port", 8006)
        pve_node = node.get("node", "pve")
        user = node["user"]
        token_id = node["token_id"]
        token_secret = node["token_secret"]
        verify_ssl = bool(node.get("verify_ssl", 0))
        nid = node["id"]
        cache_key = f"proxmox:{nid}"
        previous = self.status_cache.get(cache_key, {})

        # Smart auth: if user already contains "!tokenid", don't double it.
        # e.g. user="root@pam!centienc" token_id="centienc" → avoid "root@pam!centienc!centienc"
        if "!" in user and token_id and user.endswith(f"!{token_id}"):
            auth_value = f"{user}={token_secret}"
        elif "!" in user and not token_id:
            # User entered full "user!tokenid" in user field with empty token_id
            auth_value = f"{user}={token_secret}"
        else:
            auth_value = f"{user}!{token_id}={token_secret}"

        base = f"https://{host}:{port}/api2/json"
        auth_header = f"PVEAPIToken={auth_value}"
        headers = {"Authorization": auth_header}

        results: dict[str, Any] = {
            "node_id": nid,
            "name": node["name"],
            "last_update": time.time(),
            "status": "unknown",
            "containers": previous.get("containers", []),
            "vms": previous.get("vms", []),
            "node_status": previous.get("node_status", {}),
            "error": None,
        }

        try:
            async with httpx.AsyncClient(timeout=15.0, verify=verify_ssl) as client:
                # Node status (may 403 if token lacks Sys.Audit — that's fine, we still fetch guests)
                try:
                    r = await client.get(f"{base}/nodes/{pve_node}/status", headers=headers)
                    if r.status_code == 200:
                        ns = r.json().get("data", {})
                        cpu_val = ns.get("cpu", 0)
                        if isinstance(cpu_val, (int, float)):
                            cpu_pct = round(cpu_val * 100, 1)
                        else:
                            cpu_pct = 0.0
                        mem_info = ns.get("memory", {})
                        results["node_status"] = {
                            "cpu": cpu_pct,
                            "mem_used": mem_info.get("used", 0),
                            "mem_total": mem_info.get("total", 1),
                            "uptime": ns.get("uptime", 0),
                        }
                        results["status"] = "up"
                    elif r.status_code == 401:
                        results["error"] = "Authentication failed — check API token credentials"
                        results["status"] = "down"
                        logger.warning("Proxmox %s auth failed (401)", host)
                    elif r.status_code == 403:
                        # Token works but lacks Sys.Audit for node stats.
                        # Mark as "up" (token is valid) and try fetching guests.
                        results["status"] = "up"
                        results["error"] = (
                            "Node stats unavailable (403) — token lacks Sys.Audit permission. "
                            "In Proxmox: Datacenter → Permissions → Add, "
                            "Path=/, Role=PVEAuditor, assign to root@pam!monitor."
                        )
                        logger.info("Proxmox %s: node status 403 — fetching guests anyway", host)
                    else:
                        results["error"] = f"HTTP {r.status_code} from Proxmox API"
                        results["status"] = "down"
                        logger.warning("Proxmox %s returned %d", host, r.status_code)
                except Exception as exc:
                    results["status"] = "down"
                    results["error"] = f"Connection error: {exc}"
                    logger.debug("Proxmox node status error: %s", exc)

                # Fetch guests if node is reachable (including partial-403 access)
                if results["status"] == "up":
                    fresh_containers: list[dict[str, Any]] = []
                    fresh_vms: list[dict[str, Any]] = []

                    # LXC containers
                    try:
                        r = await client.get(f"{base}/nodes/{pve_node}/lxc", headers=headers)
                        if r.status_code == 200:
                            for ct in r.json().get("data", []):
                                vmid = ct.get("vmid")
                                try:
                                    rs = await client.get(
                                        f"{base}/nodes/{pve_node}/lxc/{vmid}/status/current",
                                        headers=headers,
                                    )
                                    cdata = rs.json().get("data", {}) if rs.status_code == 200 else {}
                                except Exception:
                                    cdata = {}
                                ipv4 = None
                                try:
                                    ri = await client.get(
                                        f"{base}/nodes/{pve_node}/lxc/{vmid}/interfaces",
                                        headers=headers,
                                    )
                                    if ri.status_code == 200:
                                        iface_data = ri.json().get("data", [])
                                        for iface in iface_data:
                                            # Proxmox returns inet as a plain string "x.x.x.x/prefix",
                                            # not a list — normalise to list before iterating.
                                            inet_raw = iface.get("inet") or []
                                            inet_list = [inet_raw] if isinstance(inet_raw, str) else inet_raw
                                            for addr in inet_list:
                                                ip = str(addr).split("/")[0]
                                                if ip and not ip.startswith("127."):
                                                    ipv4 = ip
                                                    break
                                            if ipv4:
                                                break
                                except Exception:
                                    ipv4 = None
                                maxmem = cdata.get("maxmem", 1) or 1
                                maxdisk = cdata.get("maxdisk", 1) or 1
                                fresh_containers.append({
                                    "vmid": vmid,
                                    "name": ct.get("name", f"CT{vmid}"),
                                    "status": ct.get("status", "unknown"),
                                    "ipv4": ipv4,
                                    "cpu_pct": round(cdata.get("cpu", 0) * 100, 1),
                                    "mem_used": cdata.get("mem", 0),
                                    "mem_total": maxmem,
                                    "mem_pct": round(cdata.get("mem", 0) / maxmem * 100, 1),
                                    "disk_used": cdata.get("disk", 0),
                                    "disk_total": maxdisk,
                                    "disk_pct": round(cdata.get("disk", 0) / maxdisk * 100, 1),
                                    "uptime": cdata.get("uptime", 0),
                                })
                            results["containers"] = fresh_containers
                    except Exception as exc:
                        logger.debug("Proxmox LXC list error: %s", exc)

                    # VMs
                    try:
                        r = await client.get(f"{base}/nodes/{pve_node}/qemu", headers=headers)
                        if r.status_code == 200:
                            for vm in r.json().get("data", []):
                                vmid = vm.get("vmid")
                                try:
                                    rs = await client.get(
                                        f"{base}/nodes/{pve_node}/qemu/{vmid}/status/current",
                                        headers=headers,
                                    )
                                    vdata = rs.json().get("data", {}) if rs.status_code == 200 else {}
                                except Exception:
                                    vdata = {}
                                maxmem = vdata.get("maxmem", 1) or 1
                                fresh_vms.append({
                                    "vmid": vmid,
                                    "name": vm.get("name", f"VM{vmid}"),
                                    "status": vm.get("status", "unknown"),
                                    "cpu_pct": round(vdata.get("cpu", 0) * 100, 1),
                                    "mem_used": vdata.get("mem", 0),
                                    "mem_total": maxmem,
                                    "mem_pct": round(vdata.get("mem", 0) / maxmem * 100, 1),
                                    "uptime": vdata.get("uptime", 0),
                                })
                            results["vms"] = fresh_vms
                    except Exception as exc:
                        logger.debug("Proxmox VM list error: %s", exc)

        except Exception as exc:
            results["error"] = str(exc)
            results["status"] = "down"
            logger.warning("Proxmox poll failed for node %d (%s): %s", nid, host, exc)

        self.status_cache[cache_key] = results

    # ══════════════════════════════════════════════════════════════
    #  Cleanup loop
    # ══════════════════════════════════════════════════════════════

    async def _cleanup_loop(self) -> None:
        """Periodically clean up old check results."""
        while self._running:
            try:
                days = int(await self.db.get_setting("retention_days", "30"))
                deleted = await self.db.cleanup_old_results(days)
                if deleted:
                    logger.info("Cleaned up %d old check results (>%d days)", deleted, days)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Cleanup error: %s", e)
            await asyncio.sleep(3600)

    # ══════════════════════════════════════════════════════════════
    #  Manual check
    # ══════════════════════════════════════════════════════════════

    async def check_now(self, target_type: str, target_id: int) -> dict[str, Any]:
        """Run an immediate check on a specific target."""
        if target_type == "server":
            item = await self.db.get_server(target_id)
            if item:
                await self._check_server(item)
                if item.get("ssh_user"):
                    await self._poll_ssh(item)
        elif target_type == "service":
            item = await self.db.get_service(target_id)
            if item:
                await self._check_service(item)
        elif target_type == "website":
            item = await self.db.get_website(target_id)
            if item:
                await self._check_website(item)
        cache_key = f"{target_type}:{target_id}"
        return self.status_cache.get(cache_key, {"status": "unknown"})

    # ══════════════════════════════════════════════════════════════
    #  Aggregate status
    # ══════════════════════════════════════════════════════════════

    def get_overview(self) -> dict[str, Any]:
        """Get a summary of all monitored targets from the cache."""
        servers = []
        services = []
        websites = []
        proxmox_nodes = []

        for key, val in self.status_cache.items():
            ttype, tid = key.split(":", 1)
            entry = {"id": int(tid), **val}
            if ttype == "server":
                servers.append(entry)
            elif ttype == "service":
                services.append(entry)
            elif ttype == "website":
                websites.append(entry)
            elif ttype == "proxmox":
                proxmox_nodes.append(entry)

        # Merge SSH data into server entries
        for srv in servers:
            ssh_data = self.status_cache.get(f"ssh:{srv['id']}")
            if ssh_data:
                srv["ssh"] = ssh_data

        total = len(servers) + len(services) + len(websites)
        up = sum(1 for s in servers + services + websites if s.get("status") == "up")
        down = sum(1 for s in servers + services + websites if s.get("status") == "down")
        warning = sum(1 for s in servers + services + websites if s.get("status") == "warning")

        # Build a mapping from nginx site short-names to full website hostnames.
        # e.g. "25cent" (from 25cent.access.log) -> "25cent.cloud" (from website URL)
        site_alias: dict[str, str] = {}
        website_hosts: list[str] = []
        for w in websites:
            host = (w.get("url") or "").replace("https://", "").replace("http://", "").split("/")[0].lower()
            if host:
                website_hosts.append(host)
        for host in website_hosts:
            # Map the prefix before first dot, e.g. "25cent" -> "25cent.cloud"
            prefix = host.split(".")[0]
            if prefix and prefix != host:
                site_alias.setdefault(prefix, host)

        # Aggregate nginx + apache + fail2ban across all SSH-monitored servers
        all_recent_requests: list[dict[str, Any]] = []
        total_rpm = 0.0
        fail2ban_total = 0
        fail2ban_active = 0
        device_types: dict[str, int] = {"desktop": 0, "mobile": 0, "tablet": 0}
        connection_types: dict[str, int] = {}
        for srv in servers:
            ssh = srv.get("ssh") or {}
            # Merge requests from both nginx and apache
            for web_key in ("nginx", "apache"):
                web_data = ssh.get(web_key) or {}
                for req in web_data.get("recent_requests", []):
                    raw_site = req.get("site", "default")
                    normalized = site_alias.get(raw_site, raw_site)
                    all_recent_requests.append({**req, "site": normalized, "server_name": srv.get("name", "")})

                    ua = req.get("ua", "")
                    if ua and not self._BOT_PATTERNS.search(ua):
                        ua_lower = ua.lower()
                        if "ipad" in ua_lower or "tablet" in ua_lower or ("android" in ua_lower and "mobile" not in ua_lower):
                            device_types["tablet"] += 1
                        elif self._MOBILE_UA.search(ua):
                            device_types["mobile"] += 1
                        else:
                            device_types["desktop"] += 1

                total_rpm += (web_data.get("totals") or {}).get("rpm", 0)
            fb = ssh.get("fail2ban") or {}
            fail2ban_total += fb.get("total_banned", 0)
            fail2ban_active += fb.get("active_bans", 0)

            # Aggregate simplified connection types from SSH metrics
            raw_conns = (ssh.get("metrics") or {}).get("raw_connections", "")
            for proto, count in self._summarize_connection_types(raw_conns).items():
                connection_types[proto] = connection_types.get(proto, 0) + count

        all_recent_requests.sort(key=lambda r: r.get("ts", 0), reverse=True)

        return {
            "servers": servers,
            "services": services,
            "websites": websites,
            "proxmox_nodes": proxmox_nodes,
            "nginx": {
                "total_rpm": round(total_rpm, 1),
                "recent_requests": all_recent_requests[:20],
            },
            "fail2ban": {
                "total_banned": fail2ban_total,
                "active_bans": fail2ban_active,
            },
            "device_types": device_types,
            "connection_types": connection_types,
            "stats": {
                "total": total,
                "up": up,
                "down": down,
                "warning": warning,
                "uptime_pct": round((up / total * 100) if total > 0 else 100, 1),
            },
        }
