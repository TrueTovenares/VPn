# AWG Router

[Русский](README.md) | **English**

A home VPN router on **Raspberry Pi 4 / Debian 13 (trixie)** running
**AmneziaWG**: clients connect to `awg0`, their traffic exits through the
`awg1` upstream tunnel, and traffic to Russian IP ranges goes directly via
the LAN gateway.

![Platform](https://img.shields.io/badge/platform-Raspberry%20Pi%204%20%7C%20Debian%2013-blue)
![Python](https://img.shields.io/badge/python-3.9%2B-blue)
![Flask](https://img.shields.io/badge/Flask-3.x-green)
![Tests](https://img.shields.io/badge/tests-57%20passed-brightgreen)
![License](https://img.shields.io/github/license/TrueTovenares/VPn)

## Table of Contents

- [About](#about)
- [Features](#features)
- [Architecture](#architecture)
- [Components](#components)
- [Requirements](#requirements)
- [Quick Start](#quick-start)
- [Panel Usage](#panel-usage)
- [Configuration](#configuration)
- [Development and Tests](#development-and-tests)
- [Updating the Panel](#updating-the-panel)
- [Security](#security)
- [Documentation](#documentation)
- [License](#license)
- [Verified On](#verified-on)

## About

AWG Router solves two tasks:

1. **VPN server for clients** — phones and laptops connect to `awg0` and
   reach the internet through the `awg1` upstream tunnel.
2. **Russia split-routing** — addresses from the RU list go directly via
   the home router, while all other traffic goes through the VPN provider.

The web panel creates, deletes, and renames clients, generates QR codes and
configs, restarts interfaces, refreshes RU routes, and edits the upstream
config.

<img src="docs/images/panel.png" alt="AWG Router web panel: awg0 and awg1 interfaces, RU routes, traffic chart, log, and client list" width="900">

## Features

**Router and networking**

- AmneziaWG server `awg0` (`10.8.0.0/24`, UDP `51820`) and `awg1` upstream
  with `Table = off` and policy routing via named table `100`.
- Split-routing: RU networks go via the LAN gateway, everything else via VPN.
- Incremental RU route updates: only new networks are added, removed ones are
  deleted, unchanged routes are left untouched.
- Fail-closed `blackhole default` route in table `100` if `awg1` goes down.
- Healthchecks with automatic recovery, nightly backups, host firewall,
  `unattended-upgrades`, and DKMS rebuilds after kernel updates.

**Web panel**

- HTTP Basic Auth, CSRF token on every POST, rate-limit of `10` failed
  attempts in `600` seconds per IP (`429` + `Retry-After`).
- Dashboard with `awg0`/`awg1` cards, RU route status, client table, log and
  problem panel, and live per-peer traffic graph.
- Handshake status: green ≤ 180 s, orange ≤ 24 h, red > 24 h, grey "none".
- Client creation: `awg` keys, IP from `10.8.0.0/24`, two configs — external
  and local endpoint.
- Peer page: handshake, endpoint, MAC, counters and speed, traffic chart and
  totals for each period (1 h, 6 h, 24 h, 7 d, 30 d, all time), configs,
  rename, and delete.
- Traffic history in SQLite (`/var/lib/awg-web/peers.db`) survives panel and
  router restarts.
- QR page with two codes and a ZIP archive with two configs.
- `awg1.conf` editor with `awg-quick strip` validation, automatic `Table = off`,
  backup, and rollback if no handshake appears within 25 s.
- Automatic page refresh: `/api/status`, `/api/peers`, `/api/ru` every 10 s,
  `/api/logs` every 30 s.

## Architecture

```text
            LAN 192.168.89.0/24
                    │
   ┌────────────────┼─────────────────┐
   │                │                 │
[phone]         [laptop]          [others]
   │                │
   └─────── awg0 (UDP 51820, 10.8.0.0/24) ───────┐
                                                 │
                                   Raspberry Pi 4 (192.168.89.245)
                                   ├── eth0 → 192.168.89.1 → Internet
                                   └── awg1 (10.71.107.82/32) → VPN provider
```

Client routing:

| Traffic | Route |
|---|---|
| RU addresses (table `100`, name `awg_foreign`) | `via 192.168.89.1 dev eth0` — direct |
| Everything else (`default` in table `100`) | `dev awg1` — via VPN |
| Table selection rule | `ip rule from 10.8.0.0/24 lookup awg_foreign priority 400` |
| NAT | `MASQUERADE` for `10.8.0.0/24` on `eth0` and `awg1` |
| MSS | `TCPMSS --set-mss 1240` on `awg1` |

## Components

| Component | Path | Purpose |
|---|---|---|
| Web panel | `/opt/awg-web/` (`app.py` + `awgweb/` package) | Flask app: clients, QR, configs, status, upstream |
| Panel unit | `/etc/systemd/system/awg-web.service` | gunicorn, HTTPS `:51821`, Basic Auth |
| Server interface | `/etc/amnezia/amneziawg/awg0.conf` | `10.8.0.1/24`, UDP `51820` |
| Upstream interface | `/etc/amnezia/amneziawg/awg1.conf` | `10.71.107.82/32`, `Table = off` |
| Client configs | `/etc/amnezia/amneziawg/clients/` | two files per client: external and local |
| Routing rules | `/etc/systemd/system/awg-rules.service` | policy rule, `default dev awg1` + blackhole fallback; `PartOf=awg-quick@*` |
| RU route refresh | `/usr/local/bin/update-ru-routes.sh` | diff in table `100`; cache in `/var/lib/ru-routes/` |
| RU restore and refresh | `ru-routes.service` + `ru-routes-refresh.timer` | `--restore` from cache at boot, refresh every 6 h |
| HTTP → HTTPS | `awg-http-redirect.service` (`/usr/local/bin/awg-http-redirect.py`) | redirects `:80` to `https://<router>:51821` |
| Healthcheck | `awg-healthcheck.timer` (1 min) | tunnel, routes, RU, panel; auto-restart and alerts |
| Backups | `awg-backup.timer` (03:30) | `/var/backups/awg-router/*.tgz`, 14 latest |
| NAT/MSS and firewall | `/etc/iptables/rules.v4` | `iptables-persistent`; template `config/iptables.rules.v4` |
| Auto-updates | `unattended-upgrades` | security updates only, no automatic reboot |
| Journal | `/etc/systemd/journald.conf.d/persistent.conf` | `Storage=persistent`, 200 MB |
| Clock | `fake-hwclock-load.service` + `fake-hwclock-save.timer` | restore time without RTC |
| Sysctl | `/etc/sysctl.d/99-amneziawg-security.conf` | `ip_forward=1`, `rp_filter=2`, BBR, etc. |
| DKMS module | `amneziawg` + `amneziawg-ensure-module.service` | rebuild after kernel upgrades |
| Panel caches | `/var/lib/awg-web/` | SQLite stats, peer MAC cache, last external IP |

> Values above are examples of the reference installation (`192.168.89.0/24`).
> For another network replace the IPs, gateway, interface, and subnet in the
> configs and `panel/awgweb/core/config.py`.

## Requirements

- **Hardware:** Raspberry Pi 4 (or a compatible arm64 board).
- **OS:** Debian 13 (trixie) with systemd and `iptables-persistent`.
- **Network:** AmneziaWG (`awg`, `awg-quick`, DKMS module) and access to an
  upstream VPN provider.
- **Panel:** Python 3.9+ (3.13 on the router), Flask 3, gunicorn, `qrencode`;
  for development also `pytest` and `ruff`.
- **Privileges:** installation and service management use `sudo`.

The full package list and commands are in [docs/INSTALL.md](docs/INSTALL.md)
(Russian).

## Quick Start

1. Read [docs/INSTALL.md](docs/INSTALL.md) and follow steps 0–11 on a clean
   system.
2. Copy the `panel/` directory (including the `awgweb/` package) and the unit
   file (defaults: `/opt/awg-web`, `WEB_USER=admin`), set the panel password
   and TLS certificate.
3. Run the health check: `sudo bash scripts/verify.sh`.
4. Open the panel, create the first client, and download the QR code or ZIP.

## Panel Usage

1. Open `https://<router-address>:51821` and enter the login/password.
2. Click **Create client** and rename the peer if needed.
3. Click **QR** (two codes: external and local) or **`.conf ×2`** (ZIP).
4. Import the config into the AmneziaWG/WireGuard client.
5. A handshake and traffic appear in the table within 10–30 seconds.

Clicking a client name opens the peer page with its traffic chart and history.
The RU refresh button runs an incremental route update.

## Configuration

Settings are read from environment variables and assembled into a typed
`PanelConfig` object in `panel/awgweb/core/config.py`.

| Variable | Default | Purpose |
|---|---|---|
| `WEB_USER` | `admin` | Basic Auth login |
| `WEB_PASSWORD` / `WEB_PASSWORD_FILE` | — | password or password file (required) |
| `WEB_PORT` | `51821` | panel port |
| `WEB_BIND` | `0.0.0.0` | listen address |
| `WEB_TLS_CERT` / `WEB_TLS_KEY` | — | TLS certificate and key |
| `AWG_LISTEN_PORT` | from `awg0.conf` / `51820` | external port in client configs |
| `EXTERNAL_ENDPOINT` | auto-detected | external IP for client configs |
| `INTERNAL_ENDPOINT` | router LAN address | local endpoint for client configs |

## Development and Tests

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -e '.[dev]'
pytest
ruff check panel tests
```

Current result: **57 passed**, `ruff check panel tests` clean.

## Updating the Panel

On the router the script backs up `app.py` and `awgweb/`, checks syntax,
installs the files, restarts `awg-web.service`, and verifies `401`/`200`;
on failure it rolls back the backup. The panel directory and login are taken
from `PANEL_DIR` and `WEB_USER` or from the installed unit (defaults:
`/opt/awg-web`, `admin`).

```bash
# on the router from the repository root
sudo bash scripts/deploy-panel.sh panel
```

From macOS:

```bash
scp -r panel scripts/deploy-panel.sh user@192.168.89.245:/tmp/
ssh user@192.168.89.245 \
  'echo <sudo_password> | sudo -S -p "" bash /tmp/deploy-panel.sh /tmp/panel'
```

Replace `user` with your SSH user.

## Security

- The panel listens on `0.0.0.0:51821` on the LAN; do not expose it to the
  internet. Use the VPN for remote access.
- The password is stored in `web.pass` with mode `600`, not in the unit file.
- TLS uses a self-signed certificate; the browser will ask to accept it.
- Host firewall: `INPUT DROP`; SSH `22`, HTTP `80`, and panel `51821` are
  allowed only from LAN and VPN, UDP `51820` from the internet for clients.
- CSRF token on all POST requests, login rate-limit, and security headers
  (`CSP`, `X-Frame-Options`, `nosniff`, `no-store`).
- Do not commit secrets (`web.pass`, `certs/server.key`, `awg*.conf`, client
  `.conf` files); only `*.example` templates live in the repository.

## Documentation

All detailed guides are currently in Russian:

| Document | Contents |
|---|---|
| [docs/README.md](docs/README.md) | documentation index and conventions |
| [docs/INSTALL.md](docs/INSTALL.md) | step-by-step installation from scratch |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | operations, troubleshooting, backups, security |
| [docs/AI_PROMPT.md](docs/AI_PROMPT.md) | prompt to recreate the project with an AI agent |
| [docs/AUDIT-2026-12-16.md](docs/AUDIT-2026-12-16.md) | historical audit report |
| [AI_DISCLOSURE.md](AI_DISCLOSURE.md) | AI assistance and verification details |

## License

Released under the [MIT License](LICENSE).

## Verified On

- Debian 13 (trixie), Raspberry Pi 4, kernel `6.18.50+rpt-rpi-v8`.
- `amneziawg` / `amneziawg-tools` `1.0.20210914`.
- `python3` 3.13.5, `python3-flask` 3.1.1, `gunicorn` 23.0.0.
- `qrencode` 4.1.1, `iptables-persistent` 1.0.23, `nftables` 1.1.3.
- `pytest` — **57 passed**, `ruff check panel tests` clean.
- On the live router: `scripts/verify.sh` is green, client create/delete
  restored peer and file counts, RU refresh was `added 0, removed 0` in 1–2 s.
