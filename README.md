# Cluster Access Manager

A centralized SSH host scheduling system for shared Linux infrastructure. Controls who can SSH into which machine, and when — enforced via PAM integration on every managed host.

```
+─────────────────────+     reserve / cancel
│  CLI  (cam.py)      │ ──────────────────────────┐
+─────────────────────+                           │
                                                  ▼
+─────────────────────+     REST API     +─────────────────────+
│  Web Dashboard      │ ────────────────▶│  Central Scheduler  │
│  (http://...:8090)  │                 │  (Flask + PostgreSQL)│
+─────────────────────+                 +──────────┬──────────+
                                                   │ check-access
                                      ┌────────────┴──────────┐
                                      │   Linux Hosts (PAM)   │
                                      │  host01 · host02 · …  │
                                      └───────────────────────┘
```

## Features

- **Time-based SSH access** — users can only connect during their scheduled window
- **Conflict prevention** — double-bookings are rejected at reservation time
- **Group scheduling** — reserve "any available GPU node" and the system assigns one
- **PAM integration** — enforcement happens at login, before SSH session starts
- **Fail-open by default** — if the scheduler is unreachable, login is still allowed (prevents lockout)
- **Web dashboard** — host status grid, reservation calendar, Gantt timeline
- **CLI tool** — `cam reserve host03 14 16`
- **REST API** — for scripting and integrations
- **Access logging** — every login attempt (allowed or denied) is recorded

## Quick Start

### 1. Start the scheduler

```bash
cp .env.example .env
# Edit .env — set POSTGRES_PASSWORD and ADMIN_KEY
docker compose up -d
```

Dashboard: `http://localhost:8090`

Or run without Docker:

```bash
cd server
pip install -r requirements.txt
DATABASE_URL=postgresql://... ADMIN_KEY=mykey python3 app.py
```

### 2. Add hosts (via web or API)

```bash
curl -s -X POST http://localhost:8090/api/hosts \
  -H "X-Admin-Key: mykey" \
  -H "Content-Type: application/json" \
  -d '{"name":"host01","hostname":"192.168.1.10","group_name":"lab"}' | jq .
# Returns: {"id": 1, "api_key": "abc123..."}
```

### 3. Install host client (on each managed host)

```bash
sudo bash host-client/install.sh \
  --url http://10.0.0.1:8090 \
  --key <api_key_from_step_2> \
  --host host01
```

This installs the PAM check script and adds it to `/etc/pam.d/sshd`.

### 4. Reserve and connect

```bash
# Set up CLI
cam config set-url http://10.0.0.1:8090
cam config set-user alice

# Reserve host01 from 14:00 to 16:00 UTC today
cam reserve host01 14 16

# Or reserve any host in a group
cam reserve gpu-hosts 09 12

# Connect
ssh alice@host01
# → Access granted until 16:00

# Someone else trying to connect:
# → Access denied: Host reserved by alice until 2026-04-19T16:00:00+00:00
```

---

## Architecture

### Central Scheduler (`server/`)

Flask REST API + PostgreSQL. Manages hosts, reservations, and access validation.

| Endpoint | Method | Description |
|---|---|---|
| `/api/health` | GET | Health check |
| `/api/stats` | GET | Dashboard stats |
| `/api/hosts` | GET | List hosts with live status |
| `/api/hosts` | POST | Add host (admin) |
| `/api/hosts/<id>` | PUT/DELETE | Update/delete host (admin) |
| `/api/groups` | GET | List host groups |
| `/api/reservations` | GET | List reservations |
| `/api/reservations` | POST | Create reservation |
| `/api/reservations/<id>` | DELETE | Cancel reservation |
| `/api/check-access` | POST | PAM validation (host key required) |
| `/api/schedule/today` | GET | Today's reservations (Gantt) |
| `/api/logs` | GET | Access log (admin) |
| `/` | GET | Web dashboard |

### Host Client (`host-client/`)

Installed on each managed Linux machine. Called by PAM on every SSH login.

```
/usr/local/bin/cam-check     ← PAM exec target
/etc/cam/config.json         ← host API key + scheduler URL
```

PAM config line added to `/etc/pam.d/sshd`:
```
account required pam_exec.so seteuid /usr/local/bin/cam-check
```

### CLI (`cli/cam.py`)

Single-file Python script, no external dependencies.

```bash
cam list-hosts                          # list all hosts with status
cam list-hosts --group gpu-hosts        # filter by group
cam reserve host03 14 16               # reserve today 14:00–16:00 UTC
cam reserve gpu-hosts 09 12 --date 2026-04-21
cam cancel 25                          # cancel reservation #25
cam show host03                        # host details + upcoming schedule
cam whoami                             # your active reservations
cam config set-url http://...          # set scheduler URL
cam config set-user alice              # set username
cam config show                        # show current config
```

---

## Configuration

### Scheduler environment variables

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | — | PostgreSQL connection string |
| `ADMIN_KEY` | `admin-changeme` | Admin API key (set to something strong) |
| `CAM_PORT` | `8090` | Server port |
| `CAM_HOST` | `0.0.0.0` | Bind address |
| `LOG_LEVEL` | `INFO` | Log level |

### Host client (`/etc/cam/config.json`)

```json
{
  "scheduler_url": "http://10.0.0.1:8090",
  "host_name": "host01",
  "api_key": "abc123...",
  "timeout": 5
}
```

---

## Authentication

| Who | How | Access |
|---|---|---|
| Admin | `X-Admin-Key: <key>` header | Add/delete hosts, view logs, cancel any reservation |
| User | `username` in request body | Create/cancel own reservations |
| Host client | `X-API-Key: <host_key>` header | POST `/api/check-access` only |

---

## Project Structure

```
cluster-access-manager/
├── server/
│   ├── app.py               # Flask REST API + embedded web dashboard
│   ├── db.py                # PostgreSQL connection + schema + queries
│   ├── config.py            # Config dataclass (env vars)
│   ├── requirements.txt
│   └── Dockerfile
├── host-client/
│   ├── check_access.py      # PAM exec script (contacts scheduler API)
│   ├── install.sh           # Installs PAM integration on a Linux host
│   └── uninstall.sh         # Removes PAM integration
├── cli/
│   ├── cam.py               # CLI tool (no external dependencies)
│   └── requirements.txt
├── docker-compose.yml       # Scheduler + PostgreSQL
├── .env.example
├── .gitignore
└── README.md
```

---

## Tech Stack

| Layer | Technology |
|---|---|
| Language | Python 3.9+ |
| API | Flask |
| Storage | PostgreSQL 16 via psycopg2 |
| Enforcement | Linux PAM (`pam_exec`) |
| Deployment | Docker + Docker Compose |
| CLI | Python stdlib only |

---

## Security Notes

- Host API keys are stored in the database and in `/etc/cam/config.json` (chmod 600)
- The scheduler uses `X-Admin-Key` authentication for privileged operations
- PAM is configured with `seteuid` so the check script runs as the logging-in user
- By default the system **fails open** — if the scheduler is unreachable, login succeeds (prevents admin lockout). Change to fail-closed with `--fail-closed` during install
- Root is always allowed through (emergency access)

---

## Supported Linux Distributions

- Rocky Linux 8/9
- Ubuntu 20.04 / 22.04 / 24.04
- CentOS 7/8
- RHEL 8/9
- Any distro with PAM + `pam_exec`
