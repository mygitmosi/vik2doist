# vik2doist

**vik2doist** is a self-hosted, multi-user, bidirectional synchronization engine between **Todoist (API v1)** and **Vikunja (API v1)**, paired with a minimalist web portal for configuration, KPI monitoring, change-approval reviews, and user management.

The sync engine (`todoist-vikunja-sync`) and web portal (`vik2doist-web`) are intentionally decoupled into separate Docker containers that share state exclusively through a persistent SQLite database (WAL mode) mounted on a Docker volume.

---

## Architecture

```text
                         +-------------------------------+
                         |  Todoist API v1  &  Vikunja   |
                         +---------------+---------------+
                                         ^
                                         | HTTPS (IPv4 fallback + keep-alive pool)
                                         v
+-------------------------+      +-------+---------------+      +-------------------------+
|     vik2doist-web       |      |  todoist-vikunja-sync |      |   Docker Host / Proxy   |
|  Flask + Gunicorn :8080 |<---->|   Standalone Worker   |      |   :${WEB_PORT:-8180}    |
+------------+------------+      +-----------+-----------+      +------------+------------+
             |                               |                               ^
             |        SQLite (WAL mode)      |                               |
             +--------------> +--------------+ <-----------------------------+
                              |  sync-data   |         (Browser / HTTP API)
                              | /data/sync.db|
                              +--------------+
```

- **`todoist-vikunja-sync`**: Lightweight standalone Python worker with zero web dependencies. Runs independent per-user sync loops according to each user's configured interval.
- **`vik2doist-web`**: Flask + Gunicorn web portal serving the dashboard, configuration UI, live logs, approval workflow, user management, and JSON API.
- **`sync-data` volume**: Stores `/data/sync.db` (users, per-user settings, project/task/comment mappings, metrics, activity history, logs, and approval queues).

---

## Features

- **Full Bidirectional Task Sync (3-Way Diff)**
  - Syncs titles, descriptions (**HTML ↔ Markdown** conversion for Vikunja TipTap HTML and Todoist Markdown), priorities (mapped cleanly between Todoist `1–4` and Vikunja `0–5`), due dates & times (UTC-normalized), durations (`duration` ↔ `start_date`/`end_date`), labels, completion/reopen state, bidirectional deletions, subtasks, and comments.
  - Legacy Todoist ID migration support via Todoist API v1 `id_mappings`.
- **1:1 Project Mirroring & Multi-Project Selection**
  - **All Projects (1:1)** mode mirrors all active projects across both platforms by name and automatically creates missing counterpart projects.
  - **Custom Selection** mode lets you multi-select specific projects by name (internal IDs stay hidden in the UI), with a **Live Sync Preview** table showing matched pairs and auto-created counterparts before saving.
- **Change Protection & Approval Gate**
  - Runs a dry-run diff before executing mutations. If the number of planned changes exceeds `APPROVAL_THRESHOLD` (default: `5`), the sync pauses and creates an Inbox task (in Todoist, Vikunja, or both) containing a unique `/approval/<token>` review link where you can inspect every planned operation and **Approve** or **Prevent** the batch.
- **Multi-User Isolation**
  - Role-based user management (`admin` / `user`, PBKDF2-HMAC-SHA256 password hashing). Every active user gets completely isolated credentials, project/task/comment mappings, sync schedule, KPIs, activity logs, and approval queues.
- **Web Portal & Bilingual UI (`DE` / `EN`)**
  - **Overview (`/`)**: Lifetime KPIs (mapped tasks, completion rate, sync success rate, direction balance, average duration), synchronized projects overview, and filterable activity feed.
  - **Configuration (`/config`)**: Collapsible connection tiles, segmented project mapping + live preview, preset/custom interval selector, change protection with private-LAN URL warning, and a sticky save bar with dirty-state tracking.
  - **Sync Status (`/status`)**: Live worker state, task counters, and recent log entries.
  - **Users / Account (`/users`)**: Admin user CRUD and self-service password updates.
- **Container-Friendly Networking**
  - Persistent `requests.Session` connection pooling, safe retries with exponential backoff on transient connect / `429` / `5xx` errors, and automatic IPv4 fallback when the Docker bridge has no IPv6 route (avoiding intermittent `[Errno 101] Network is unreachable` errors).

---

## Installation (Docker Compose)

### Prerequisites

- Docker Engine & Docker Compose v2 (`docker compose`)
- A **Todoist API token** (*Todoist → Settings → Integrations → Developer*)
- A **Vikunja instance URL** and **API token** with permissions for projects, tasks, labels, and comments

### 1. Prepare Environment Configuration

Clone the repository and create your `.env` file from the template:

```bash
git clone <repository-url> vik2doist
cd vik2doist
cp .env.example .env
```

Edit `.env` to set your preferred host port and initial administrator credentials (and optionally your initial Todoist/Vikunja tokens). `.env` is excluded from Git via `.gitignore`.

---

### Option A: Combined Deployment (Worker + Web Portal — Recommended)

Runs both `todoist-vikunja-sync` and `vik2doist-web` together, sharing the `sync-data` named volume:

```bash
docker compose up -d --build
```

Verify both containers are healthy:

```bash
docker compose ps
docker compose logs -f todoist-vikunja-sync
```

Open the web portal at `http://<docker-host>:8180` (or your configured `WEB_PORT`), sign in with your initial `ADMIN_USERNAME` / `ADMIN_PASSWORD` (default `admin` / `admin`), and configure Todoist & Vikunja under **Configuration**.

---

### Option B: Independent — Sync Worker Only (Headless)

Because `todoist-vikunja-sync` has no dependency on `vik2doist-web`, you can run the sync engine completely standalone:

```bash
docker compose up -d --build todoist-vikunja-sync
```

**Important notes for headless operation:**
- On a **fresh database**, populate `TODOIST_TOKEN`, `VIKUNJA_URL`, `VIKUNJA_TOKEN`, and `SYNC_INTERVAL` in `.env` so `sync.py` seeds `user_id = 1` automatically at startup.
- On an **existing database**, the worker immediately resumes syncing all active users from `/data/sync.db`.
- **Change Protection caveat:** `APPROVAL_ENABLED` defaults to `1` (`> 5` changes). If triggered without `vik2doist-web` running, you will either need to start `vik2doist-web` temporarily to open the `/approval/<token>` link, or add `- APPROVAL_ENABLED=0` to `todoist-vikunja-sync`'s `environment:` in `docker-compose.yml` before initial seeding (or disable it in the UI prior to stopping the web container).

---

### Option C: Independent — Web Portal Only

Start only the web UI and HTTP API (for example, to pre-configure accounts/settings, inspect historical KPIs/logs, or run the sync worker separately against the same shared volume):

```bash
docker compose up -d --build vik2doist-web
```

---

### Stopping, Updating & Backing Up

```bash
# Rebuild and recreate after pulling updates (preserves the sync-data volume)
docker compose up -d --build

# Safe hot backup of the SQLite WAL database
docker compose exec vik2doist-web python -c \
  "import sqlite3; src=sqlite3.connect('/data/sync.db'); dst=sqlite3.connect('/data/sync-backup.db'); src.backup(dst); dst.close(); src.close()"
docker cp vik2doist-web:/data/sync-backup.db ./sync-backup.db
```

---

## Configuration Parameters

### Precedence & Seeding Model

1. **Runtime infrastructure variables** (`DB_PATH`, `WEB_PORT`, `SECRET_KEY`, `FORCE_IPV4`) are read from the container environment on every start.
2. **Initial admin account variables** (`ADMIN_*`) are evaluated **only when the `users` table is empty** (fresh installation). Updating them later does not overwrite existing accounts; use `./reset-admin-password.sh` or `/users` instead.
3. **Sync setting variables** seed missing keys for the primary admin user (`user_id = 1`) on first start. Once stored in `/data/sync.db`, **SQLite is the source of truth** — changes saved in the Web UI or via `POST /api/config` take effect dynamically on the next poll cycle without restarting containers.

---

### 1. Container & Infrastructure Parameters

| Parameter | Default | Applies To | Description |
| :--- | :--- | :--- | :--- |
| `WEB_PORT` | `8180` | `vik2doist-web` (host port) | Host TCP port mapped to container port `8080`. |
| `DB_PATH` | `/data/sync.db` | Both services | Path to the SQLite database inside the container (mounted on `sync-data:/data`). |
| `SECRET_KEY` | *(auto-generated)* | `vik2doist-web` | Flask session signing key. If unset or empty, a 256-bit random key is generated once and persisted in SQLite (`app_meta`) so login sessions survive restarts. |
| `FORCE_IPV4` | `auto` | Both services | Controls outbound IPv4/IPv6 resolution in `urllib3`. `auto` performs a zero-packet kernel route check and forces IPv4 if no IPv6 route exists; set `1` to always force IPv4 or `0` to use default dual-stack resolution. |

---

### 2. Initial Administrator Account (Fresh Install Only)

Wired in `docker-compose.yml` for both services so whichever container boots first initializes the database consistently.

| Parameter | Default | Valid Values | Description |
| :--- | :--- | :--- | :--- |
| `ADMIN_USERNAME` | `admin` | String (min. 2 chars) | Login username for the initial administrator (`user_id = 1`). |
| `ADMIN_PASSWORD` | `admin` | String (min. 4 chars) | Initial administrator password (stored as a salted PBKDF2-HMAC-SHA256 hash). Change immediately after first login. |
| `ADMIN_DISPLAY_NAME` | `Administrator` | String | Display name shown in the portal UI. |
| `ADMIN_LANGUAGE` | `de` | `de`, `en` | Default UI language for the initial administrator account. |

---

### 3. Sync & Connection Parameters

Configurable per user in the Web UI (`/config`), via `POST /api/config`, or seeded for `user_id = 1` via environment variables on a fresh database.

| Parameter | Default | Wired in Compose | Valid Values / Format | Description |
| :--- | :--- | :---: | :--- | :--- |
| `TODOIST_TOKEN` | `""` | Yes | Todoist API v1 token | Bearer token for `https://api.todoist.com/api/v1`. Required for sync. |
| `VIKUNJA_URL` | `""` | Yes | `http://...` or `https://...` | Base URL of your Vikunja instance **without** a trailing slash (e.g., `https://tasks.example.com`). Required for sync. |
| `VIKUNJA_TOKEN` | `""` | Yes | Vikunja API token (`tk_...`) | Bearer token with read/write access to projects, tasks, labels, and comments. Required for sync. |
| `SYNC_INTERVAL` | `300` | Yes | Integer: `30`–`3600` (seconds) | Per-user sync cadence. Values outside `30–3600` are clamped to `[30, 3600]`. UI offers presets (`30s`, `1m`, `5m`, `15m`, `30m`, `60m`) plus custom sec/min input. |
| `MIRROR_ALL_PROJECTS` | `1` *(if no project IDs set)* | Optional* | `1`/`true` or `0`/`false` | Enables **All Projects (1:1)** mode. Automatically falls back to `1` if both project ID lists are empty. |
| `TODOIST_PROJECT_ID` | `""` | Yes | Single Todoist project ID | Legacy single-project seed value; migrated into `TODOIST_PROJECT_IDS`. Leave empty for 1:1 full mirroring. |
| `TODOIST_PROJECT_IDS` | `[]` | Optional* | JSON array or comma-separated IDs | Explicit list of Todoist project IDs to sync when `MIRROR_ALL_PROJECTS=0`. Managed by name via multi-select in the Web UI. |
| `VIKUNJA_PROJECT_ID` | `""` | Yes | Single integer project ID | Legacy single-project seed value; migrated into `VIKUNJA_PROJECT_IDS`. Leave empty for 1:1 full mirroring. |
| `VIKUNJA_PROJECT_IDS` | `[]` | Optional* | JSON array or comma-separated int IDs | Explicit list of Vikunja project IDs to sync when `MIRROR_ALL_PROJECTS=0`. Managed by name via multi-select in the Web UI. |

*\*Not listed in `docker-compose.yml` by default; `config_db.py` automatically reads them during initial seeding if you add them under `environment:`.*

#### Project Mapping Behavior

- **All Projects (1:1) (`MIRROR_ALL_PROJECTS=1`):** Every active Todoist project and Vikunja project is matched case-insensitively by name (Todoist's Inbox pairs with Vikunja's `Inbox`). Unmatched projects are automatically created on the opposite platform and recorded in `project_map`.
- **Custom Selection (`MIRROR_ALL_PROJECTS=0`):**
  - **1 Todoist + 1 Vikunja selected:** Directly paired 1:1 regardless of differing project names.
  - **Multiple projects selected:** Matched by name across selected projects; unmatched selected projects have their counterpart auto-created by name on the opposite platform.
  - **0 projects selected on both sides:** Automatically falls back to **All Projects (1:1)** on save.

---

### 4. Change Protection & Approval Parameters

Configurable per user under **Configuration → Change Protection & Approval**, via `POST /api/config`, or via optional environment variables during initial seeding.

| Parameter | Default | Valid Values | Description |
| :--- | :--- | :--- | :--- |
| `APPROVAL_ENABLED` | `1` (`true`) | `1`/`true` or `0`/`false` | Enables the dry-run change guard. When disabled, all detected changes execute immediately. |
| `APPROVAL_THRESHOLD` | `5` | Integer: `1`–`1000` | Maximum number of changes allowed automatically per sync cycle. A batch with **strictly more** than this number (`> N`, e.g., `6+` for default `5`) pauses sync and requests approval. |
| `APPROVAL_INBOX_TARGET` | `both` | `both`, `todoist`, `vikunja` | Where to create the approval notification task containing the review link. |
| `WEB_BASE_URL` | `http://localhost:8180` | `http://...` or `https://...` | Public/reachable base URL of `vik2doist-web` used to build `/approval/<token>` links inside the Inbox task description. The UI displays an inline warning if set to `localhost`, `.local`, or a private RFC1918 LAN IP. |

---

## Operations & Administration

### Resetting the Admin Password

If you lose access to the admin account (or accidentally disable it), use the included helper script from the host:

```bash
# Interactive hidden prompt (resets the primary admin and reactivates if disabled)
./reset-admin-password.sh

# Target a specific admin username
./reset-admin-password.sh --username admin

# Non-interactive (e.g., automation)
./reset-admin-password.sh --username admin --password "NewSecurePassword"

# Create a new admin user if it does not exist
./reset-admin-password.sh --username recoveryadmin --create
```

`reset-admin-password.sh` automatically forwards arguments into the running `vik2doist-web` container (falling back to `todoist-vikunja-sync` or a temporary `docker compose run --rm`). Inside a container, you can also invoke `python /app/reset_admin_password.py` directly.

### Reverse Proxy Recommendations

When placing `vik2doist-web` behind Nginx, Caddy, or Traefik:
- Proxy traffic to `http://<host>:8180` (or join the Docker network and proxy directly to `http://vik2doist-web:8080`).
- Set **Web UI base URL for approval links** (`WEB_BASE_URL`) to your external HTTPS URL (e.g., `https://sync.example.com`) so approval links inside Todoist/Vikunja mobile apps open reliably outside your LAN.
- Optionally bind the host port to loopback in `docker-compose.yml` (`127.0.0.1:${WEB_PORT:-8180}:8080`) if all external access terminates at a local reverse proxy.

### HTTP API Access

When `vik2doist-web` is running, the JSON API is accessible on `${WEB_PORT:-8180}` using Flask session cookies:

```bash
# Authenticate and store session cookie
curl -c cookies.txt -X POST http://localhost:8180/login \
  -d "username=admin&password=your-password"

# Read sync status or trigger an immediate sync
curl -b cookies.txt http://localhost:8180/api/status
curl -b cookies.txt -X POST http://localhost:8180/api/sync-now
```

| Endpoint | Auth | Description |
| :--- | :--- | :--- |
| `GET /health` | None | Liveness probe (`{"ok": true, "service": "vik2doist-web"}`). |
| `GET /api/status` | Session | Current user's sync worker state, counters, and recent logs. |
| `POST /api/sync-now` | Session | Flags the worker to trigger an immediate sync cycle for the current user. |
| `GET /api/overview` | Session | Lifetime KPIs, project mappings, and paginated activity history. |
| `GET` / `POST /api/config` | Session | Read or update the current user's sync settings. |
| `POST /api/test/todoist` | Session | Validate a Todoist token and return active projects. |
| `POST /api/test/vikunja` | Session | Validate a Vikunja URL + token and return active projects. |
| `POST /api/approval/<token>/<decision>` | Token* | Approve (`approve`) or prevent (`reject`) a pending change batch. |
| `GET` / `POST /api/users` | Admin | List or create user accounts. |
| `PATCH` / `DELETE /api/users/<id>` | Admin | Update role/active/language/password or delete a user and all their sync data. |

*\*Accessible via the unguessable 192-bit token URL (directly when unauthenticated, or by the owning user / any admin when signed in).*

---

## Troubleshooting

- **Inspect worker logs:** `docker compose logs -f todoist-vikunja-sync`
- **Inspect web logs:** `docker compose logs -f vik2doist-web`
- **Network unreachable (`Errno 101`) in Docker:** `FORCE_IPV4=auto` automatically detects missing IPv6 routes and forces IPv4. If your container has a broken IPv6 route that passes kernel lookup, set `FORCE_IPV4=1` in `.env` and recreate the containers.
- **SQLite database inspection:** `/data/sync.db` runs in WAL mode (`busy_timeout=15000`); always keep `DB_PATH` on a local volume (avoid NFS/SMB mounts for SQLite WAL).
