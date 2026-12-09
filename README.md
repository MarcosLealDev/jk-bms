# JK-BMS Modbus Web Monitor

A self-hosted web app that monitors and configures a **JK-BMS** over **RS485 Modbus RTU**.
Plug a USB-RS485 adapter into a Raspberry Pi (or any Linux box), run one install script, and open the dashboard from any browser on your network.

It runs in one of two ways:

* **All on the Pi** (default): the Pi reads the BMS and serves the web pages. See [Install](#3-install).
* **Four parts** (new in 2.0): the Pi only collects data into a shared PostgreSQL database, and a backend API and a frontend run on another computer in Docker. See [Four-part setup](#four-part-setup-pi-database-backend-frontend).

> **Versions.** [**v1.0**](https://github.com/MarcosLealDev/jk-bms/tree/v1.0) is the all-on-the-Pi release, without the four-part setup or Docker.
> **v2.0** adds the four-part setup. All-on-the-Pi still works as before, so v2.0 is a drop-in update for v1.0 installs.

* **Live status**: pack voltage, current, power, SOC, temperatures and per-cell voltages, updated every second.
* **Settings**: every writable BMS register, grouped like the JK phone app. Each write is read back to confirm it.
* **Settings backups**: save all settings under a name (for example "Initial setup"), compare a backup with the BMS now, download it as JSON.
* **Controls**: charge, discharge, balance and heating switches, clock sync, and calibration.
* **Charge limit**: keeps SOC between two percentages (for example 30–90 %) by switching charging on and off for you.
* **History**: charts from 1 hour to 30 days, with CSV export. Data is stored in SQLite on the Pi, or in PostgreSQL/TimescaleDB for years of history.
* **Alarms and event log**: protection alarms, every write, login and lost connection.
* **Password protection**: anyone can view; changing anything needs a login.
* **Lightweight**: no cloud, no account, no build step. Python with FastAPI on the server, plain JavaScript in the browser.
* **Four-part option** (2.0): Pi collector, shared database, backend API and frontend, with Docker images and `docker compose`.

> ⚠️ **Disclaimer**: this is an unofficial community project, not affiliated with JK / Jikong.
> Wrong BMS settings can damage batteries or cause fires. Change protection values only if you understand them.
> The software comes with **no warranty** (see [LICENSE](LICENSE)).

---

## Contents

1. [What you need](#1-what-you-need)
2. [Wiring](#2-wiring)
3. [Install](#3-install)
4. [First use](#4-first-use)
5. [Configuration](#5-configuration)
   * [Four-part setup: Pi, database, backend, frontend](#four-part-setup-pi-database-backend-frontend)
6. [Update, stop, uninstall](#6-update-stop-uninstall)
7. [Troubleshooting](#7-troubleshooting)
8. [Pages](#pages)
9. [Charge limit](#charge-limit)
10. [Security](#security)
11. [Try it without a BMS](#try-it-without-a-bms-development)
12. [API](#api)
13. [JK-BMS Modbus notes](#jk-bms-modbus-notes)

---

## 1. What you need

| Item | Notes |
|---|---|
| JK-BMS with an RS485 port | Tested on **JK_B1A8S10P** (the "inverter" BMS, HW 15H, SW 15.41). Other JK models that use the same Modbus register map (0x1000/0x1200/0x1400) should work. |
| USB-RS485 adapter | Any adapter based on CH340, FTDI, CP210x or PL2303. It shows up as `/dev/ttyUSB0`. |
| Raspberry Pi or any Linux computer | Pi 3, 4 or 5, or Zero 2 W, running Raspberry Pi OS / Debian / Ubuntu with **Python 3.9 or newer**. |
| Network access to the Pi | The web page is served on port **8080**. |

## 2. Wiring

Connect the adapter's RS485 **A/B** lines to the BMS RS485 port. On inverter models the RS485 port is an RJ45 socket; see your BMS manual for its pinout.

```
USB-RS485 adapter          JK-BMS RS485 port
   A (D+)  ───────────────  A (RS485+)
   B (D-)  ───────────────  B (RS485-)
   GND     ─ ─ ─ ─ ─ ─ ─ ─  GND (recommended if available)
```

* The serial settings are **115200 baud, 8 data bits, no parity, 1 stop bit**. The Modbus slave address is usually **1**; on inverter models it is set with the BMS DIP switches.
* If nothing answers, first swap A and B. That is the most common cause.

Optional quick test before installing (needs `sudo apt install mbpoll`):

```bash
mbpoll -a 1 -b 115200 -P none -t 4 -r 4609 -c 10 -1 /dev/ttyUSB0
```

If the wiring is right, this prints 10 register values instead of timeouts. `mbpoll` addresses are 1-based, so `-r 4609` reads Modbus address `0x1200`.

## 3. Install

On the Raspberry Pi:

```bash
sudo apt update && sudo apt install -y git python3 python3-venv
git clone https://github.com/MarcosLealDev/jk-bms.git ~/jk-bms
cd ~/jk-bms
./deploy/install.sh
```

The install script does the following:

1. Creates a Python virtual environment in `~/jk-bms/.venv` and installs the dependencies. Nothing is installed system-wide.
2. Writes a default `config.json` (port `/dev/ttyUSB0`, 115200 baud, slave address 1, web port 8080).
3. Adds your user to the `dialout` group so it can open the serial port.
4. Runs the unit tests.
5. Installs and starts the `jk-bms` systemd service, which starts on boot and restarts if it crashes.
6. Prints the address to open in your browser.

Then **create the password** for settings and controls: open the page (next step) and click **Create password** in the header.
The password must be at least 8 characters. Until it is set, the app is read-only.

> The first person to open the page while no password exists sets it, so do this right after installing.
> From a shell you can also run `~/jk-bms/set-password.sh` (this is also the reset if you forget it).

## 4. First use

1. Open **`http://<pi-hostname>.local:8080`** or **`http://<pi-ip>:8080`**.
2. The **Status** page should show your pack voltage, SOC and cells within a few seconds.
   A green dot in the header means the BMS is answering.
3. To change anything, click **Log in** in the header and use the password you just set.
4. To change the password later, click **Unlocked** in the header (while logged in), then **Change password**. Everyone else is logged out.

## 5. Configuration

The app reads `~/jk-bms/config.json`. Any key you set there overrides the defaults in `jkbms/config.py`.

```json
{
  "serial": {"port": "/dev/ttyUSB0", "baudrate": 115200, "unit": 1, "frame_gap": 0.04},
  "poll":   {"live_interval": 1.0, "settings_interval": 30, "info_interval": 60},
  "http":   {"host": "0.0.0.0", "port": 8080},
  "history": {"sample_interval": 10, "raw_days": 30, "minute_days": 365},
  "auth":   {"session_hours": 12}
}
```

| Key | Meaning |
|---|---|
| `serial.port` | Serial device. Use a stable path such as `/dev/serial/by-id/usb-…` if you have several USB adapters. |
| `serial.unit` | Modbus slave address of the BMS. |
| `serial.frame_gap` | Silence between requests, in seconds. The BMS needs at least 0.02. |
| `http.port` | Web port. |
| `history.*` | Samples are kept every 10 s for 30 days, then as 1-minute averages for a year (about 150 MB). |
| `auth.session_hours` | How long a login lasts. |

After editing, restart the service: `sudo systemctl restart jk-bms`.

### Optional: store history in PostgreSQL

By default history is stored in a local SQLite file. To keep **2 years** of history on a PostgreSQL server (version 12 or newer, no extensions needed), add this to `config.json`:

```json
"history": {
  "backend": "postgres",
  "retention_days": 730,
  "postgres": {"host": "192.168.1.10", "port": 5432, "user": "jkbms", "password": "…", "dbname": "jk_bms"}
}
```

* The database is created on first start if the user is allowed to create databases. Otherwise create it yourself and grant the user access.
  The tables are created automatically.
* **Layout:**
  * 10 s samples go in a table **partitioned by month**. Old months are dropped as a whole when they pass `retention_days`.
  * **1-minute** and **1-hour** averages are kept up to date every minute.
* **Charts:** the database itself reduces each chart to about 1,500 points, using the right table for the range. A 2-year chart reads about 17,000 hourly rows instead of 6 million raw ones.
* **Server outages:** the app keeps working. Rows are buffered in memory (about 2 days' worth) and written when the server is back.
  The current state is shown in `GET /api/snapshot` → `history`.
* **Moving existing data:** to copy an existing SQLite history across, run this once after switching:
  `.venv/bin/python -m jkbms.migrate_pg`.
  It is safe to run again.
* **Protect the config file:** `config.json` now contains a password, so run `chmod 600 config.json`.

#### Logs with PostgreSQL (no SD-card writes)

With the PostgreSQL backend, jk-bms writes nothing to the Pi's SD card during normal operation:

* **History and events:** stored in the database.
* **Service log:** INFO and above go to the `app_log` table, also kept for `retention_days`.
  You can see it under **Info → Service log**, or via `GET /api/logs?level=WARNING`.
* **Web requests:** no longer logged (set `http.access_log` to `true` to log them).
* **Systemd journal:** the installer keeps jk-bms's journal **in RAM only**. It uses a journald namespace, `deploy/journald@jk-bms.conf`, with `Storage=volatile`.
  It is useful if the service fails before it reaches the database. Read it with `journalctl --namespace=jk-bms -u jk-bms -f`.
* **Still written to disk:** only `data/charge_limit.json`, a few times a day when the charge limit changes phase, plus logins and password changes.

#### TimescaleDB (recommended for PostgreSQL)

If the [TimescaleDB](https://github.com/timescale/timescaledb) extension is installed in the database, the app uses it automatically (`"timescaledb": "auto"`; set `"off"` to disable):

* **Raw samples:** 10 s samples go in a **hypertable** (7-day chunks), **compressed after 7 days**. Each cell has its own column.
* **Averages:** `samples_1m` and `samples_1h` are **continuous aggregates**. They are real-time, so charts include the latest seconds.
* **Retention:** a retention policy deletes data older than `retention_days`.
* **Background jobs:** the database runs compression, aggregate refresh and retention itself.
* **Existing data:** a plain PostgreSQL history is converted once, automatically, keeping its rows.

Enable the extension once as a superuser in the app's database: `CREATE EXTENSION timescaledb;`.
For example, with the `timescale/timescaledb-ha:pg18` Docker image.

### Four-part setup: Pi, database, backend, frontend

With the PostgreSQL backend, the app can run as four parts. The Pi only collects, the database is shared, and a backend API and a frontend run on another computer, in Docker.
Nothing connects to the Pi directly. Everything goes through the database.

```
                                                       ┌──────── server computer (docker compose) ────────┐
 JK-BMS ─RS485─ Raspberry Pi ──► PostgreSQL (NAS) ◄────┤ backend  (API: /api/*, /ws)  ◄── frontend (nginx) ├──◄ browsers
                collector        shared with other     │ jk-bms image, mode "web"        pages + proxy     │    other software
                (no HTTP)        software              └───────────────────────────────────────────────────┘    (/api/...)
```

| Part | Runs | What it does |
|---|---|---|
| **1. Collector** | Raspberry Pi: `"mode": "collector"` (systemd, or `deploy/pi/docker-compose.yml`) | Polls the BMS, stores history, events and logs, publishes the live snapshot, runs the commands the backend queues, and runs the charge limit. **No HTTP port.** |
| **2. Database** | your existing PostgreSQL/TimescaleDB | All data lives in its own database, `jk_bms`. Other software can share the server. |
| **3. Backend** | `backend` container (image `jk-bms`, `JKBMS_MODE=web`, API only) | JSON API and live WebSocket, read from the database. Login and password live here. It never creates or changes tables. |
| **4. Frontend** | `frontend` container (nginx) | Serves the web pages and forwards `/api` and `/ws` to the backend. The browser sees one address, so no CORS setup is needed and the login cookie works. |

Mode `all` (the default) is the original single-machine setup: the Pi polls and serves the pages. With PostgreSQL it also publishes live data, so you can switch over gradually.

How it works:

* **Live values:** each poll, the collector writes the full snapshot (every value, cells, alarms, charge-limit state) to `jkbms_live` and sends `NOTIFY jkbms_live`. The backend pushes it to browsers within about a second.
* **Settings, controls, charge limit, raw reads:** the backend adds a row to `jkbms_commands`. The Pi picks it up at once (`LISTEN`), runs it with the same checks and read-back as before, and writes the result into the row. A write takes about 0.2 s.
* **Stale commands never run:** a command the Pi has not started within `link.command_timeout` seconds (20 by default) is cancelled by the backend, or expired by the Pi. A change made while the Pi was offline cannot fire hours later.
* **Pi offline:** after `link.stale_after` seconds (15) without a snapshot, the page says "No data from the Raspberry Pi" and keeps showing the last values. Changes are refused (HTTP 503) until it is back.
* **Logs:** the backend's log lines go to the same `app_log` table, prefixed `web/`.
* **Health:** `GET /api/health` returns the database state and the age of the newest Pi snapshot. It answers 200 when the database is reachable, else 503. Docker uses it.

#### Setup

Move gradually, so the Pi's own page keeps working until the new server is confirmed.

1. **Pi:** update (`git pull && ./deploy/install.sh`). Leave `mode` at `all` for now. The Pi now also publishes live data and accepts commands.
2. **Server computer** (Docker with Compose v2, can reach the NAS on port 5432):
   ```bash
   git clone https://github.com/MarcosLealDev/jk-bms.git ~/jk-bms && cd ~/jk-bms
   cp .env.example .env && chmod 600 .env        # database host, user, password
   docker compose up -d --build
   ```
   Open `http://<server>:8080` (`HTTP_PORT` in `.env`) and click **Create password** in the header, before anyone else can reach the page.
   Then check live values, history and a harmless write.
   The password is stored in the database (table `jkbms_auth`), so every backend shares it and nothing depends on the container volume.
   Forgot it? `docker compose exec backend python -m jkbms.passwd` sets a new one.
   To update later: `git pull && docker compose up -d --build`.
3. **Pi:** set `"mode": "collector"` in `config.json` (see `config.collector.example.json`) and run `./deploy/install.sh` again. Port 8080 on the Pi closes.

The Pi can also run the collector in Docker (`deploy/pi/docker-compose.yml`, 64-bit OS). The systemd install is the recommended way: it is lighter, it keeps the journal in RAM, and it needs no Docker daemon on the Pi.

Without Docker, the backend can also run from a checkout: `config.web.example.json` → `config.json`, then `./deploy/install.sh`. It then serves the pages itself (`http.serve_ui`, on by default).

#### Ready-made images (Docker Hub, Dockhand, Portainer)

The backend and frontend images are published on Docker Hub for amd64 and arm64:
`marcoslealdev/jk-bms` and `marcoslealdev/jk-bms-frontend`. Tags are `2.2.1`, `2.2` and `latest`.
With them, the server needs no source code and no build step:

1. In Dockhand (or Portainer, or plain `docker compose`), create a stack from [`docker-compose.hub.yml`](docker-compose.hub.yml).
2. Set its environment: `JKBMS_PG_HOST`, `JKBMS_PG_PORT`, `JKBMS_PG_USER`, `JKBMS_PG_PASSWORD`, `JKBMS_PG_DBNAME`, `HTTP_PORT`.
   You can also set `JKBMS_VERSION` to pin a version; the default is `latest`.
   When PostgreSQL runs in Docker on the same host, set `JKBMS_DB_NETWORK` to its Docker network (see `docker network ls`). The backend then reaches it by container name:
   set `JKBMS_PG_HOST` to the container name and `JKBMS_PG_PORT` to the port inside the container (usually `5432`).
   Addresses such as a Tailscale IP are often not reachable from containers on a NAS.
3. Deploy, then open `http://<server>:<HTTP_PORT>`.
   No volumes are needed: the password, backups and history are all in the database.

To update, pull the new images and redeploy the stack.

**Publishing images.** Check out a release tag, run `docker login`, then run `./deploy/push-images.sh`.
It builds both images for amd64 and arm64 and pushes `{version}`, `{major.minor}` and `latest`.
GitHub can do the same with `.github/workflows/docker-images.yml`. It is started by hand (**Actions → Docker images → Run workflow**) and needs the repository secrets `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN`.

#### Using the API from other software

Everything the pages use is available at `http://<server>:8080/api/...`. To publish the backend port directly as well, uncomment `ports` under `backend` in `docker-compose.yml`. Reading needs no login. See [API](#api).

* `GET /api/snapshot`: all current values.
* `GET /api/history?start=…&end=…&metrics=BatVol,SOCStateOfcharge`: charts.
* `GET /api/events`: event log.
* `ws://<server>:8080/ws`: live stream, one snapshot per second.

#### Environment variables (Docker)

These override `config.json`:

* `JKBMS_MODE`
* `JKBMS_PG_HOST`, `JKBMS_PG_PORT`, `JKBMS_PG_USER`, `JKBMS_PG_DBNAME`, `JKBMS_PG_SSLMODE`
* `JKBMS_PG_PASSWORD`, or `JKBMS_PG_PASSWORD_FILE` (Docker secrets)
* `JKBMS_DATA_DIR`, `JKBMS_SERIAL_PORT`, `JKBMS_HTTP_PORT`, `JKBMS_SERVE_UI`, `JKBMS_FORWARDED_ALLOW_IPS`, `JKBMS_TIMESCALEDB`

The full list is in `jkbms/config.py`.

#### Security (shared database)

Anyone who can write to `jkbms_commands` can change BMS settings, so treat the database password like the web password. Use two roles:

* **Owner role (the Pi):** creates and maintains the tables.
* **`jkbms_web` (the backend):** only what it needs. Run this as the owner, in `jk_bms`, after the collector has started once:

```sql
CREATE ROLE jkbms_web LOGIN PASSWORD '…';
GRANT SELECT ON ALL TABLES IN SCHEMA public TO jkbms_web;
GRANT INSERT ON events, app_log, jkbms_commands TO jkbms_web;
GRANT INSERT, UPDATE ON jkbms_auth TO jkbms_web;              -- web password (create / change)
GRANT INSERT, DELETE ON jkbms_settings_backups TO jkbms_web;  -- settings backups
GRANT UPDATE (status, finished, error, http_status) ON jkbms_commands TO jkbms_web;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO jkbms_web;
```

The frontend serves plain HTTP. For access from outside your LAN, put it behind HTTPS (a reverse proxy, or `tailscale serve`). The backend trusts `X-Forwarded-*` headers only from the frontend container.

## 6. Update, stop, uninstall

```bash
# update to the latest version (your config, password and history are kept)
cd ~/jk-bms && git pull && ./deploy/install.sh

# status and logs
systemctl status jk-bms
journalctl -u jk-bms -f                       # SQLite backend
journalctl --namespace=jk-bms -u jk-bms -f    # PostgreSQL backend (journal kept in RAM)

# stop / start
sudo systemctl stop jk-bms
sudo systemctl start jk-bms

# uninstall
sudo systemctl disable --now jk-bms
sudo rm /etc/systemd/system/jk-bms.service && sudo systemctl daemon-reload
rm -rf ~/jk-bms            # also deletes history and the password file
```

To stay on a release, check out its tag instead of following `main`: `git checkout v2.0 && ./deploy/install.sh`. Use `v1.0` for the all-on-the-Pi release without the four-part setup.

Four-part setup (server computer): `cd ~/jk-bms && git pull && docker compose up -d --build`. Status: `docker compose ps` and `curl http://localhost:8080/api/health`. Logs: `docker compose logs -f backend`.

To deploy from your own computer instead, run `./deploy/deploy.sh user@pi-hostname`. It copies your checkout to `~/jk-bms` on the Pi with rsync and runs the installer there.

## 7. Troubleshooting

| Symptom | What to check |
|---|---|
| Red dot / "No communication with the BMS" | Check the wiring and try swapping A and B. Check the slave address (`serial.unit`), and that the adapter is `/dev/ttyUSB0` (`ls /dev/ttyUSB*`). Make sure no other program is using the port (`sudo fuser /dev/ttyUSB0`). |
| `Permission denied: /dev/ttyUSB0` | Your user is not in `dialout` yet. Log out and back in, or reboot. |
| Page does not load | Check `systemctl status jk-bms` and `journalctl -u jk-bms -n 50`. The port may be taken; change `http.port`. |
| "No data from the Raspberry Pi" (web mode) | The collector is not writing to the database. On the Pi, check `systemctl status jk-bms` and `journalctl --namespace=jk-bms -u jk-bms -n 50`; on the NAS, check that PostgreSQL is up. |
| "Settings are locked" | Log in from the header. If it says **Create password**, no password exists yet: create one there. |
| Forgot the password | Run `~/jk-bms/set-password.sh` (Docker: `docker compose exec backend python -m jkbms.passwd`). It replaces the old one and logs everyone out. |
| `mbpoll` / other tools cannot open the port | The service opens the port exclusively. Run `sudo systemctl stop jk-bms` first. |
| Values look wrong for my model | Run `~/jk-bms/.venv/bin/python -m jkbms.dump` with the service stopped. Then compare with the JK app and open an issue with the output. |

## Pages

| Page | What it shows / does |
|---|---|
| Status | Charge, discharge and balance state; pack V, A and W; SOC; capacity; cycles; temperatures; and the cells, laid out like the JK app |
| Cells | Per-cell voltage and wire resistance, min/max, deviation chart, wire alarms |
| Settings | Every writable register, grouped. Edit, review the changes, then save. Each value is written and verified by reading it back. **Backups**: save all settings under a name, view a backup next to the current values (differences highlighted), download it as JSON. |
| Control | Charge, discharge, balance and heating switches; [charge limit](#charge-limit); clock sync; emergency; shutdown; one-key LFP/NMC/LTO presets; V/A calibration |
| Alarms | 24 protection alarm bits, release timers, sensor presence, event log |
| History | Charts of V, A, SOC, temperatures, cells and cell delta, from 1 h to 30 d, with CSV export |
| Info | Device model and versions, comms statistics, searchable table of all registers |
| Raw | Direct block reads of any register range, with decoded fields, for debugging |

## Charge limit

**Control → Charge limit** keeps the battery inside an SOC window, for example to make LiFePO4 last longer by not sitting at 100 %.

* Charging continues until SOC reaches the **stop %**. The app then turns the BMS charge switch off.
* When SOC falls to the **start %**, the app turns charging back on.
* With the limit enabled, the **Charge** switch means "charging allowed". If it is off, charging stays off.
* With the limit disabled, the Charge switch is manual again.

The limit runs inside the service, so it keeps working without a browser open and survives restarts.
It relies on the BMS's own SOC estimate. All BMS protections stay active.

## Security

* **Viewing is open; writing needs a login.** The BMS does **not** password-protect Modbus writes. Anyone who can reach the serial port, or an unprotected web UI, can change it.
* The password is stored as a salted PBKDF2-SHA256 hash: in the database (table `jkbms_auth`) with the PostgreSQL backend, else in `data/auth.json` (file mode 600). Set `auth.store` to `"file"` or `"database"` to choose; an existing `auth.json` is imported into an empty database once.
* **First run:** while no password exists, whoever opens the page first creates it. Set it right after installing.
* **Change:** on the page (header → **Change password**, needs the current password), or reset with `set-password.sh` / `python -m jkbms.passwd`. A change logs out every other session, on every backend.
* Sessions use signed HttpOnly cookies.
* After 5 wrong passwords, the address is blocked for 5 minutes.
* Risky actions (cell count, calibration, presets, shutdown) need a typed confirmation.
* The app serves **plain HTTP**. Keep it on your LAN or a VPN such as Tailscale or WireGuard, and **do not expose port 8080 to the internet**.
* The device info area includes the BMS Bluetooth passcodes. The **Raw** page hides them and the serial number (shown as `••••`) unless you are logged in.

## Try it without a BMS (development)

The simulator serves a real captured register dump (serial number and passcodes removed), with values that change slightly over time:

```bash
git clone https://github.com/MarcosLealDev/jk-bms.git && cd jk-bms
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest httpx
.venv/bin/python -m pytest -q                       # unit tests
# PostgreSQL tests (create and drop a temporary database):
JKBMS_TEST_PG='{"host":"db","port":5432,"user":"me"}' PGPASSWORD=… .venv/bin/python -m pytest -q
JKBMS_SIMULATE=1 .venv/bin/python -m jkbms.main     # open http://localhost:8080
.venv/bin/python -m jkbms.passwd                    # set a password to try writes
```

Project layout:

```
jkbms/registers.py   register map, parsed from JK-BMS_v0.2.csv (+ overrides: names, scales, limits)
jkbms/codec.py       bytes <-> values (big-endian, packed bytes, bit fields)
jkbms/bus.py         Modbus RTU via minimalmodbus (block reads, frame gap, retries)
jkbms/poller.py      polling loop, snapshot, verified writes
jkbms/charge_limit.py SOC window that drives the charge switch
jkbms/history.py     SQLite history and event log
jkbms/history_pg.py  PostgreSQL history: plain (monthly partitions + rollups) or TimescaleDB (hypertable + continuous aggregates)
jkbms/api.py         REST + WebSocket (FastAPI)
web/                 single-page UI (vanilla JS, uPlot)
deploy/              install.sh, systemd unit, deploy.sh
```

## API

| Method | Path | Auth |
|---|---|---|
| GET | `/api/snapshot` — all decoded values | — |
| WS | `/ws` — snapshot pushed after every poll | — |
| GET | `/api/registers` — register metadata | — |
| GET | `/api/history?start&end&metrics&cells`, `/api/history.csv` | — |
| GET | `/api/events` | — |
| GET | `/api/logs?limit&level` — service log (PostgreSQL backend) | — |
| GET | `/api/health` — database and Pi link state (200 / 503) | — |
| GET | `/api/raw?address&count` | — |
| GET | `/api/auth` · POST `/api/login` `{"password"}` · POST `/api/logout` | — |
| POST | `/api/setup` `{"password"}` — first run only (409 once a password exists) | — |
| POST | `/api/password` `{"current", "new"}` | login |
| GET | `/api/backups` · `/api/backups/{id}` · `/api/backups/{id}/download` | — |
| POST / DELETE | `/api/backups` `{"name"}` · `/api/backups/{id}` | login |
| PUT | `/api/settings/{tag}` `{"value", "confirm"?}` | login |
| POST | `/api/command/{tag}` | login |
| GET / PUT | `/api/charge-limit` `{"enabled", "start_soc", "stop_soc", "charge_on"}` | PUT: login |

## JK-BMS Modbus notes

These findings were checked on a real device and may help other projects:

* **Addressing**: request the CSV "Register (hex)" value directly (area base + byte offset).
  * Areas: settings `0x1000`, live data `0x1200`, device info `0x1400`, write-only commands `0x1600`.
  * A block read from address R returns the area's bytes contiguously: word *k* holds byte offset (R − base) + 2k.
* **Reads**: the start address must be **even**, and one read can return at most about 110 words. The app reads ≤100 words per request.
* **Byte order**: big-endian, with 32-bit values high word first. In packed UINT8 pairs, the first CSV row is the high byte.
* **Timing**: the BMS needs **≥ 20 ms of silence between frames**. With less, about half the requests go unanswered.
  `minimalmodbus` with a 40 ms gap works reliably; `pymodbus` 3.x had trouble with this adapter.
* **Clock**: the RTC (`0x1300`) counts seconds since 2020-01-01 in **local** time.
* **Missing temperature sensors** read −200 °C.
* **Writes are not password-protected** on the Modbus side.

The register map `JK-BMS_v0.2.csv` was translated from JK's Chinese protocol document. Corrections are welcome.

## Contributing

Issues and pull requests are welcome, especially register dumps from other JK models (`python -m jkbms.dump --save dump.json`).
**Remove the serial number and passcodes from a dump before sharing it.**

## License

[MIT](LICENSE). Bundles [uPlot](https://github.com/leeoniya/uPlot) (MIT).
