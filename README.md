<p align="center">
  <img src="centienc-logo.png" alt="CentienC logo" width="120">
</p>

<h1 align="center">CentienC</h1>

<p align="center">
  <strong>Lightweight, self-hosted server &amp; infrastructure monitoring dashboard</strong><br>
  <em>Inspired by Prometheus · Customized for web developers in mind</em>
</p>

<p align="center">
  <a href="https://github.com/JoshuaMGoth/centienc/releases"><img src="https://img.shields.io/github/v/release/JoshuaMGoth/centienc?style=flat-square&color=blue" alt="Release"></a>
  <img src="https://img.shields.io/badge/python-3.10+-green?style=flat-square" alt="Python">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0-blue?style=flat-square" alt="License"></a>
  <img src="https://img.shields.io/badge/RAM-~30MB-brightgreen?style=flat-square" alt="RAM">
  <a href="https://centienc.joshuagoth.com"><img src="https://img.shields.io/badge/website-centienc.joshuagoth.com-blue?style=flat-square" alt="Website"></a>
  <a href="https://centienc.joshuagoth.com/demo.html"><img src="https://img.shields.io/badge/demo-try it live-green?style=flat-square" alt="Live Demo"></a>
  <a href="https://joshuagoth.com/downloads/centienc/"><img src="https://img.shields.io/badge/downloads-joshuagoth.com-orange?style=flat-square" alt="Downloads"></a>
</p>

---

## About

**CentienC** is a professional-grade, self-hosted monitoring dashboard that tracks your servers, services, websites, and Proxmox infrastructure — all from a single lightweight process. Inspired by **Prometheus**, CentienC was customized for web developers in mind — delivering real-time infrastructure visibility without the complexity of deploying and configuring multiple services.

There are no separate agents to install on your monitored machines. CentienC connects to your servers via SSH to collect system metrics (CPU, RAM, disk, network, nginx, PM2, systemd, fail2ban) in real time. For Proxmox users, API token integration gives you container and VM stats alongside your servers.

### See it in action

<p align="center">
  <a href="https://centienc.joshuagoth.com/demo.html"><img src="docs/screenshots/demo.png" alt="CentienC interactive demo" width="860"></a>
</p>

<p align="center"><em><a href="https://centienc.joshuagoth.com/demo.html">Try the fully interactive live demo →</a> — simulated data, no install required.</em></p>

### Key Features — Free core

- **Server Monitoring** — ICMP ping, SSH-based CPU / RAM / disk / network / load metrics
- **Website Monitoring** — HTTP/HTTPS checks with status code validation and SSL verification
- **Service Monitoring** — TCP port connectivity checks (SSH, databases, mail, etc.)
- **Proxmox Integration** — Container and VM metrics via API token
- **Nginx Live Feed** — Real-time request log with per-site traffic breakdown
- **Visitor Analytics** — JS beacon tracker with live visitors, per-page engagement (time on page, scroll depth), device/browser/OS breakdowns, geo-IP (country/city via cached ipinfo.io lookups), UTM source tracking, custom events, and session journeys
- **No-Code Analytics** — Session reconstruction, countries, OS breakdowns, and top-404 reports derived automatically from existing nginx/apache/Caddy access logs over SSH — no JavaScript required
- **Public Status Pages** — Shareable read-only uptime pages (`/status/your-slug`) showing per-target status, 90-day uptime bars, and incident history — analytics are never exposed
- **Uptime Badges** — Shields.io-style SVG badges (`/badge/your-slug.svg`, per-target variants) embeddable in READMEs and websites
- **SSL Expiry Monitoring** — Automatic TLS certificate checks for HTTPS sites with warning alerts before expiry
- **Anomaly Alerts** — Response-time spike detection against your trailing baseline
- **Weekly Digest** — Configurable scheduled email summary of uptime, incidents, and SSL status
- **AI Insights** — Optional DeepSeek-powered weekly analysis of your infrastructure (set `CENTIENT_DEEPSEEK_API_KEY`)
- **IP Geolocation** — Click any IP in the feed to see a map with city, ISP, and org data
- **Fail2ban & Firewall** — View banned IPs and active jail stats
- **PM2 Process Monitoring** — See all PM2 processes across your servers
- **Setup Wizard** — First-run configuration with open-access or password-protected modes
- **Admin Panel** — Full CRUD for servers, services, websites, users, and notification channels
- **Notifications** — Email (SMTP), webhooks, and Discord alerts on incidents
- **Dark / Light Theme** — Toggle from the dashboard or admin settings
- **Incident Tracking** — Automatic detection and duration tracking of outages
- **One-Click Updates** — Built-in Update Center with automatic version checks and in-app upgrades
- **Cross-Platform** — Linux, macOS, Windows, Proxmox LXC
- **Two Modes** — System tray icon (desktop) or headless service
- **Ultra-Low Footprint** — Single process, SQLite database, ~30 MB RAM

### CentienC Pro (optional add-on)

Everything above is free and open source. **CentienC Pro** ($79/year) is a license-activated add-on delivered as a separate package — the open-source repo contains no Pro code:

- **Deep Traffic Analytics** — top pages, referrers, devices, OS, countries, search queries, UTM sources, and attack/bot classification parsed from your nginx/apache/Caddy logs over SSH — no JavaScript required
- **Visitor Analytics** — JS beacon tracker with live visitors, per-page engagement (time on page, scroll depth), session journeys, custom events, and geo-IP
- **Reports & Exports** — SLA/uptime reports, incident summaries, fail2ban reports, weekly digests, CSV / HTML / PDF export
- **AI Insights** — optional DeepSeek-powered weekly infrastructure analysis

Pro activates automatically: paste your license key into **Admin → License**, and the Pro package validates, downloads, installs, and enables itself. A **14-day free trial** (no credit card) is available at [centienc.joshuagoth.com/#pricing](https://centienc.joshuagoth.com/#pricing).

---

## Quick Start

### One-Line Install (Linux)

**Debian / Ubuntu:**
```bash
curl -fsSL https://raw.githubusercontent.com/JoshuaMGoth/centienc/main/installers/debian/install.sh | sudo bash
```

**Arch Linux:**
```bash
curl -fsSL https://raw.githubusercontent.com/JoshuaMGoth/centienc/main/installers/arch/install.sh | sudo bash
```

**Fedora / RHEL / CentOS:**
```bash
curl -fsSL https://raw.githubusercontent.com/JoshuaMGoth/centienc/main/installers/fedora/install.sh | sudo bash
```

**Universal (auto-detects distro):**
```bash
curl -fsSL https://raw.githubusercontent.com/JoshuaMGoth/centienc/main/installers/universal/install.sh | sudo bash
```

After install, open `http://<your-ip>:9099` to run the setup wizard.

### Manual Install

```bash
git clone https://github.com/JoshuaMGoth/centienc.git
cd centienc
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[tray]"

# Run as tray app (opens browser)
centient --tray --open

# Or run as headless service
centient --service
```

### Proxmox LXC Container

Run directly on your Proxmox VE host:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/JoshuaMGoth/centienc/main/installers/proxmox/create-centienc-lxc.sh) \
    --name centienc --ip 10.10.10.50/24 --gw 10.10.10.1 --cores 1 --memory 512
```

### macOS & Windows

- **macOS**: Download and double-click [`centienc-installer.command`](https://raw.githubusercontent.com/JoshuaMGoth/centienc/main/installers/macos/centienc-installer.command)
- **Windows**: Download and run [`centienc-installer.bat`](https://raw.githubusercontent.com/JoshuaMGoth/centienc/main/installers/windows/centienc-installer.bat)

---

## Platform Installers

| Platform | Script | Method |
|----------|--------|--------|
| **Debian / Ubuntu** | [`installers/debian/install.sh`](installers/debian/install.sh) | apt + systemd |
| **Arch Linux** | [`installers/arch/install.sh`](installers/arch/install.sh) | pacman + systemd |
| **Fedora / RHEL** | [`installers/fedora/install.sh`](installers/fedora/install.sh) | dnf/yum + systemd |
| **Universal Linux** | [`installers/universal/install.sh`](installers/universal/install.sh) | Auto-detects distro |
| **macOS** | [`installers/macos/centienc-installer.command`](installers/macos/centienc-installer.command) | launchd agent |
| **Windows** | [`installers/windows/centienc-installer.bat`](installers/windows/centienc-installer.bat) | Service or tray |
| **Proxmox LXC** | [`installers/proxmox/create-centienc-lxc.sh`](installers/proxmox/create-centienc-lxc.sh) | LXC container |
| **Target Prep** | [`installers/universal/prepare-target.sh`](installers/universal/prepare-target.sh) | SSH user setup |

All installers are also available at **[joshuagoth.com/downloads/centienc](https://joshuagoth.com/downloads/centienc/)**.

### Install from RIOT

If you run [RIOT](https://riotready.pro) (Rapid Inventory of Things), its **Add-ons** page can install CentienC on any inventoried server with one click — RIOT runs the universal installer over SSH, then you paste the CentienC URL into **Settings → CentienC Monitoring** and get the dashboard inside RIOT plus live CPU/memory/disk stats on matching device pages.

---

## Configuration

CentienC stores its data in `~/.centient` (user mode) or `/var/lib/centient` (system install). The database and all settings are managed through the web UI.

### CLI Options

```
centient [OPTIONS]

Modes (mutually exclusive):
  --tray       Run with system tray icon (desktop, binds 127.0.0.1)
  --service    Run headless as a background service (binds 0.0.0.0)
  (default)    Auto-detect: tray if display available, service otherwise

Options:
  --host       Bind address        (auto per mode)
  --port       Listen port         (default: 9099)
  --data-dir   Data directory      (default: ~/.centient)
  --open       Open browser on start (tray mode)
  --version    Show version
```

### Environment Variables

| Variable | Description |
|----------|-------------|
| `CENTIENT_DATA_DIR` | Override the data directory path |
| `CENTIENT_JWT_SECRET` | Override the JWT signing secret |

### Default Credentials

On first install, a default admin account is created:

| Credential | Username | Password | Where |
|------------|----------|----------|-------|
| **Web Admin** | `admin` | `changeme` | Dashboard login (http://IP:9099) |
| **LXC Root** | `root` | `centienc` | SSH to the Proxmox container |

Change both passwords after first login:
- **Web admin:** Admin panel → Users
- **LXC root:** `passwd` via SSH or `pct enter <CTID>`

---

## Preparing Target Servers for Monitoring

CentienC connects to your servers via SSH to collect metrics. Rather than using root, we recommend creating a dedicated `centienc` monitoring user with **key-only SSH access** and **restricted sudo** (read-only commands only). A helper script automates this.

### Automatic Setup (Recommended)

On each server you want to monitor, run as root:

```bash
curl -sL https://raw.githubusercontent.com/JoshuaMGoth/centienc/main/installers/universal/prepare-target.sh \
  | sudo bash -s -- "<SSH_PUBLIC_KEY>"
```

Replace `<SSH_PUBLIC_KEY>` with the CentienC instance's public key. You can find it:

- **Proxmox LXC install:** Displayed in the post-install summary, or run:
  ```bash
  pct exec <CTID> -- cat /var/lib/centienc/.ssh/id_ed25519.pub
  ```
- **Systemd install:** Check `/var/lib/centienc/.ssh/id_ed25519.pub` or `~/.centient/.ssh/id_ed25519.pub`
- **Linux installers:** Printed at the end of the install script output

### What the Script Does

1. Creates a system user `centienc` with no password and no login shell
2. Installs the SSH public key for key-only authentication
3. Configures restricted sudo permissions — **read-only commands only**:
   - `systemctl status`, `journalctl` (service & log viewing)
   - `fail2ban-client status` (firewall stats)
   - `docker ps`, `docker stats --no-stream` (container listing)
   - `pm2 jlist` (Node.js process stats)
   - `df -h` (disk usage)
   - Package update checks (`apt list`, `dnf check-update`, `pacman -Qu`)
4. Validates the sudoers file syntax
5. Verifies `PubkeyAuthentication` is enabled in sshd

### Manual Setup

If you prefer to set it up yourself:

```bash
# 1. Create the user
sudo useradd -r -m -d /var/lib/centienc -s /bin/bash centienc

# 2. Install the SSH key
sudo mkdir -p /var/lib/centienc/.ssh
echo "<SSH_PUBLIC_KEY>" | sudo tee /var/lib/centienc/.ssh/authorized_keys
sudo chmod 700 /var/lib/centienc/.ssh
sudo chmod 600 /var/lib/centienc/.ssh/authorized_keys
sudo chown -R centienc:centienc /var/lib/centienc/.ssh

# 3. (Optional) Add sudo permissions for monitoring commands
sudo visudo -f /etc/sudoers.d/centienc
# Add: centienc ALL=(ALL) NOPASSWD: /usr/bin/systemctl status *, /usr/bin/journalctl *, /usr/bin/df -h
```

### Proxmox Containers

The Proxmox LXC installer (`create-centienc-lxc.sh`) runs an interactive wizard that offers to automatically configure all other containers on the host. For each container you can:

- **Auto-setup** — pushes and runs `prepare-target.sh` inside the container
- **Manual** — enter SSH credentials (host, port, user, password or key)
- **Skip** — configure later via the dashboard

You can also run `prepare-target.sh` manually against any container from the Proxmox host:

```bash
pct push <CTID> prepare-target.sh /tmp/prepare-target.sh --perms 755
pct exec <CTID> -- bash /tmp/prepare-target.sh "<SSH_PUBLIC_KEY>"
```

### Adding Servers in CentienC

Once the target server is prepared:

1. Open the CentienC dashboard → **Admin** → **Servers**
2. Click **Add Server**
3. Enter the server's IP address and set **SSH User** to `centienc`
4. Leave **Auth Method** as "SSH Key" (the key is auto-detected)
5. Save — CentienC will begin collecting metrics immediately

### Revoking Access

To remove CentienC's access from a target server:

```bash
sudo userdel -r centienc
sudo rm -f /etc/sudoers.d/centienc
```

---

## API Reference

All API routes return JSON. When auth is enabled, include a `Cookie: centient_token=<jwt>` or `Authorization: Bearer <jwt>` header.

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/health` | Health check (no auth) |
| `GET` | `/api/overview` | Dashboard overview with all stats |
| `GET` | `/api/update-check` | Check for new versions |
| `GET` | `/api/updates` | List all GitHub releases |
| `POST` | `/api/update-install` | Download, install & restart (one-click update) |
| `GET` | `/api/update-progress` | Poll update install progress |
| `POST` | `/api/setup` | Complete the setup wizard |
| `POST` | `/api/auth/login` | Login, returns JWT in cookie |
| `POST` | `/api/auth/logout` | Clear auth cookie |
| `GET` | `/api/servers` | List servers |
| `POST` | `/api/servers` | Add a server |
| `PUT` | `/api/servers/:id` | Update |
| `DELETE` | `/api/servers/:id` | Delete |
| `GET` | `/api/websites` | List websites |
| `POST` | `/api/websites` | Add a website |
| `PUT` | `/api/websites/:id` | Update |
| `DELETE` | `/api/websites/:id` | Delete |
| `GET` | `/api/services` | List services |
| `POST` | `/api/services` | Add a service |
| `GET` | `/api/settings` | Get all settings |
| `PUT` | `/api/settings` | Update settings |
| `GET` | `/api/users` | List admin users |
| `POST` | `/api/users` | Create user |
| `GET` | `/api/notifications` | List notification channels |
| `POST` | `/api/notifications` | Add channel |
| `GET` | `/api/incidents` | List recent incidents |

---

## Architecture

```
centient/
├── __init__.py          # Version & metadata
├── __main__.py          # CLI entry point
├── app.py               # FastAPI application + all API routes
├── auth.py              # bcrypt password hashing + JWT
├── database.py          # Async SQLite layer (aiosqlite)
├── monitors.py          # Background monitoring workers
├── notifications.py     # Email, webhook, Discord dispatchers
├── tray.py              # System tray icon (optional)
├── templates/
│   ├── dashboard.html   # Main monitoring dashboard
│   ├── admin.html       # Settings & administration panel
│   ├── updates.html     # Update Center (one-click upgrades)
│   ├── setup.html       # First-run setup wizard
│   └── login.html       # Login page
└── static/              # Icons, logos, and static assets
```

---

## Visitor Analytics

CentienC includes a privacy-first web analytics tracker — no cookies for identity, no fingerprints, honours DNT/GPC, and skips bots. Each tracked site gets a unique key; paste one snippet before `</body>`:

```html
<script src="https://YOUR-CENTIENC:9099/centience-track.js?site=SITE_KEY" defer></script>
```

Manage tracked sites and copy ready-made snippets from **👥 Visitors** in the dashboard. The tracker records:

- **Live visitors** — who's on the site right now, which page, for how long (auto-refreshes)
- **Page engagement** — views, unique visitors, average time on page, scroll depth, exit rate, load time per page
- **Audience** — device (desktop/mobile/tablet), browser, OS, screen size, language, timezone
- **Geography** — country/city from IP via ipinfo.io, cached in SQLite (no per-request API calls)
- **Sources** — UTM parameters captured on landing plus HTTP referrer
- **Sessions** — full journeys: entry → pages → exit, duration, engagement, bounce rate
- **Custom events** — call `centience.track('signup_click', 'hero')` from your own JS

Data is stored in SQLite (`va_*` tables), retained for 90 days, rate-limited per IP, and geo lookups only run for public IPs. Because the tracker is first-party to your CentienC instance, you own all the data.

## Reporting Issues

Found a bug or have a feature request? We use **[GitHub Issues](https://github.com/JoshuaMGoth/centienc/issues)** for all bug reports and feature requests.

### How to Report a Bug

1. Go to [Issues → New Issue](https://github.com/JoshuaMGoth/centienc/issues/new/choose)
2. Select the **Bug Report** template
3. Include your OS, Python version, and CentienC version (`centient --version`)
4. Attach relevant logs: `journalctl -u centient -n 50` (Linux) or check the admin panel
5. Describe the expected vs. actual behavior

### How to Request a Feature

1. Go to [Issues → New Issue](https://github.com/JoshuaMGoth/centienc/issues/new/choose)
2. Select the **Feature Request** template
3. Describe the feature and the use case

### Security Vulnerabilities

Please **do not** open a public issue for security vulnerabilities. See [SECURITY.md](SECURITY.md) for responsible disclosure instructions.

---

## Contributing

Contributions are welcome! Please read [CONTRIBUTING.md](CONTRIBUTING.md) before submitting a pull request.

---

## Updates

CentienC includes a built-in **Update Center** that checks for new releases automatically. When an update is available:

1. A banner appears on the dashboard with the new version number
2. Click **"Update Now"** or visit the **Update Center** (`/updates`) for full release notes
3. The updater downloads, installs, and restarts the service automatically

The Update Center supports PM2, systemd, and standalone deployments.

### One-Click Update (v1.8.2+)

From the dashboard or the Update Center page, click the update button. CentienC will:
- Download the latest release from GitHub via `pip install --upgrade`
- Restart the service (PM2 → systemd → self-restart fallback)
- Reload the dashboard automatically once the new version is running

### Upgrading from v1.6.0 or Earlier

Versions prior to v1.8.2 do not have the Update Center. To upgrade, re-run the installer — this upgrades in-place without losing your data:

```bash
sudo bash <(curl -fsSL https://raw.githubusercontent.com/JoshuaMGoth/centienc/main/installers/universal/install.sh)
```

After this one-time upgrade, all future updates are available via the built-in Update Center.

### Manual Update

**Systemd installs (Linux):**
```bash
cd /opt/centienc && source venv/bin/activate
pip install --upgrade "centient @ git+https://github.com/JoshuaMGoth/centienc.git"
systemctl restart centienc
```

**PM2 installs:**
```bash
cd /opt/centienc && source venv/bin/activate
pip install --upgrade "centient @ git+https://github.com/JoshuaMGoth/centienc.git"
pm2 reload centienc
```

**Development installs:**
```bash
cd centienc && git pull
pip install -e ".[tray]"
```

---

## License

CentienC is free software distributed under the **[GNU General Public License v3.0](https://www.gnu.org/licenses/gpl-3.0.html)**.

```
Copyright (C) 2026 Joshua Goth

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
GNU General Public License for more details.
```

See the [LICENSE](LICENSE) file for the full license text.

---

<p align="center">
  <strong>A <a href="https://joshuagoth.com">JoshuaGoth</a> Software</strong><br>
  <a href="https://github.com/JoshuaMGoth/centienc">GitHub</a> · <a href="https://joshuagoth.com">JoshuaGoth.com</a> · <a href="https://joshuagoth.com/downloads/centienc/">Downloads</a>
</p>
