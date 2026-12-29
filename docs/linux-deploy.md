# Linux & Docker Deployment

Search Iwara supports two production deployment setups:

- **Docker Compose** using the prebuilt multi-arch (`linux/amd64`, `linux/arm64`) image on GHCR (see [Docker](#docker))
- **`systemd` + `nginx`** directly on a Linux host (`deploy/linux/`, documented below)

For the host-installed path, `deploy/linux/manage.py` manages the service user, `/etc/search-iwara/search-iwara.env`, `systemd` units, `nginx` virtual host, database migrations, and service restarts. `deploy/linux/install.sh` bootstraps prerequisites (`uv`, Python, `nginx`) and delegates to `manage.py install --non-interactive`.

## Docker

### Standalone Compose (Recommended)

`compose.yaml` pulls `ghcr.io/beautifulrem/iwara-search:latest` (`linux/amd64` and `linux/arm64`) and requires no source checkout:

```bash
mkdir search-iwara && cd search-iwara
curl -fsSLO https://raw.githubusercontent.com/beautifulrem/iwara-search/main/compose.yaml
docker compose up -d
```

Common operations:

```bash
docker compose logs -f sync                                    # watch sync logs
docker compose exec sync search-iwara sync full                # resumable full mirror
docker compose exec backup search-iwara db backup --compress   # immediate compressed backup
docker compose pull && docker compose up -d                    # upgrade to latest release
```

To pin a specific release or run a locally built image, set `SEARCH_IWARA_IMAGE` in `.env` next to `compose.yaml`:

```ini
SEARCH_IWARA_IMAGE=ghcr.io/beautifulrem/iwara-search:0.3.0
SEARCH_IWARA_PORT=8000
SEARCH_IWARA_PROXY=
SYNC_INTERVAL_SECONDS=21600
BACKUP_KEEP=7
```

To build from a local git checkout instead of pulling from GHCR:

```bash
docker build -t search-iwara:local .
SEARCH_IWARA_IMAGE=search-iwara:local docker compose up -d
```

### Compose Services & Container Design

| Service | Behaviour |
|---|---|
| `web` | Runs `search-iwara db migrate`, then `search-iwara serve` bound to `127.0.0.1:${SEARCH_IWARA_PORT:-8000}` on the host; `HEALTHCHECK` probes `/healthz` |
| `sync` | Runs [`sync-loop.sh`](../deploy/docker/sync-loop.sh): executes an immediate `sync latest` on startup, then repeats every `SYNC_INTERVAL_SECONDS` (default `21600`, plus `0`–`10 min` jitter) while forwarding `SIGTERM` cleanly. Exit `2` (parser drift) writes `/data/.sync-parser-drift` and idles unhealthy until the image is upgraded |
| `backup` | Runs [`backup-loop.sh`](../deploy/docker/backup-loop.sh): executes `db backup` every 24 hours (plus `0`–`30 min` jitter), keeping `BACKUP_KEEP` (default `7`) snapshots in `/data/backups` |

The `Dockerfile` uses a multi-stage build (`uv` builder -> `python:3.15-slim`), runs as unprivileged UID/GID `10001`, stores state in `/data`, and pins every base image by SHA-256 digest. `compose.yaml` adds `init: true`, `read_only: true`, `cap_drop: [ALL]`, and `no-new-privileges:true`. Place `nginx`, Caddy, or another reverse proxy in front when exposing the UI beyond localhost.

---

## Linux Host (`systemd` + `nginx`)

### Installed Components

| Component | Purpose |
|---|---|
| `searchiwara` user & group | Non-login system account owning only the data and backup directories |
| `/etc/search-iwara/search-iwara.env` | Environment configuration (`0600`, owned by `root`) |
| `search-iwara-web.service` | Runs `db migrate` (`ExecStartPre=`), then `search-iwara serve` with `WatchdogSec=90s` + `OOMPolicy=kill` |
| `search-iwara-sync.service` + `.timer` | Runs `sync latest` every `N` hours (`OnCalendar=`, randomized delay, `Persistent=true`) |
| `search-iwara-backup.service` + `.timer` | Daily online SQLite backup (`--compress`) with file rotation |
| `search-iwara-alert@.service` | `OnFailure=` unit logging `err` journal entries and posting validated webhook alerts |
| `nginx` site `search-iwara.conf` | Reverse proxy, TLS 1.2/1.3, gzip, immutable static caching, per-IP rate limits |

Services execute `${APP_DIR}/.venv/bin/search-iwara` directly. The virtual environment is built once with `uv sync --frozen --no-dev` during install or update so service restarts never touch the network.

### Prerequisites

- A Linux distribution with `systemd` (Debian/Ubuntu, RHEL/Rocky/Fedora, Arch, openSUSE, Alpine with `systemd`).
- Repository cloned on the host, ideally at `/opt/search-iwara` owned by `root` so the service account only has read access to code. Checkouts under `/home` also work (units switch to `ProtectHome=read-only`), provided parent directories grant traverse (`o+x`) permissions.
- `install.sh` automatically installs `uv` (downloaded to disk rather than piped into `sh`), Python `>= 3.13` under `/usr/local/share/search-iwara/python` if needed, and `nginx` when reverse-proxy mode is enabled.

### Install Commands

```bash
sudo git clone https://github.com/beautifulrem/iwara-search.git /opt/search-iwara
cd /opt/search-iwara

# HTTP behind nginx on port 80, syncing every 6 hours
sudo ./deploy/linux/install.sh --server-name search.example.com --sync-hours 6

# HTTPS with an existing certificate
sudo ./deploy/linux/install.sh \
  --server-name search.example.com \
  --tls-cert /etc/letsencrypt/live/search.example.com/fullchain.pem \
  --tls-key  /etc/letsencrypt/live/search.example.com/privkey.pem

# Direct bind without nginx (generates a random /metrics bearer token automatically)
sudo ./deploy/linux/install.sh --skip-nginx --web-host 0.0.0.0 --web-port 8000
```

Re-running `install.sh` is idempotent: omitted flags keep their existing values from `/etc/search-iwara/search-iwara.env`. To inspect generated units without modifying the host:

```bash
./deploy/linux/manage.py render --env-file /etc/search-iwara/search-iwara.env --output /tmp/search-iwara-preview
```

> [!TIP]
> **Low-RAM VPS (`<= 1 GiB` RAM):** `search-iwara-web.service` enables `WatchdogSec=90s` + `OOMPolicy=kill`, and SQLite automatically scales `mmap_size` down to `32 MiB` on `< 1.5 GiB` cgroups/hosts. If you add a custom systemd memory drop-in, set `MemoryMax=` without `MemoryHigh=` so cgroup v2 triggers a clean restart rather than synchronous reclaim throttling.

### Interactive Manager (`manage.py`)

Run `sudo ./deploy/linux/manage.py` for an interactive menu covering service status, domain/TLS reconfiguration, crawler/proxy settings, immediate `sync latest` / `sync full` / `backup` runs, and in-place upgrades.

Non-interactive subcommands:

```bash
sudo ./deploy/linux/manage.py status
sudo ./deploy/linux/manage.py update
sudo ./deploy/linux/manage.py backup
```

When an existing database is present, `install` and `update` pause scheduled jobs and take a verified backup before replacing the configuration, stopping the web service and migrating. On a managed host, `update` uses the installed CLI **before** `git pull` or `uv sync` so that an automatic web restart after a failed backup still runs the previous release. A first install with an imported database builds its CLI before the backup. Use `--skip-backup` only if you have already verified a suitable snapshot. Stop any manually launched sync or backup jobs before upgrading.

If the backup fails, the old web process keeps serving and the installer restarts only timers it stopped. Fix the backup error and retry the update. Take a verified backup yourself before manually replacing the checkout or virtual environment. The systemd sync job uses `--no-migrate` and refuses to run on a missing or incompatible schema. The web unit and manual sync commands can migrate the database at startup.

If the installed executable or its interpreter is missing, repair the existing release first. Alternatively, create and verify a separate SQLite online backup before retrying with `--skip-backup`. Never copy an open database without accounting for its WAL.

If stopping the web service fails, or if restarting services fails after a successful migration, the installer attempts to resume the timers it paused. A failed migration leaves scheduled jobs stopped. Verify the database and fix the migration or restore a compatible backup before rerunning the deployment.

### Deployment Environment Variables

Configured in `/etc/search-iwara/search-iwara.env` (see [`search-iwara.env.example`](../deploy/linux/search-iwara.env.example)):

| Variable | Default | Purpose |
|---|---|---|
| `SEARCH_IWARA_DB` | `APP_DIR/data/oreno3d.sqlite3` | SQLite database file |
| `SEARCH_IWARA_HOST` / `SEARCH_IWARA_PORT` | `127.0.0.1` / `8000` | Application listen address |
| `SEARCH_IWARA_REQUEST_CONCURRENCY` | `4` | Concurrent upstream HTTP requests |
| `SEARCH_IWARA_REQUEST_RATE` | `2.0` | Upstream request ceiling (req/s) |
| `SEARCH_IWARA_LIST_PREFETCH_PAGES` | `4` | Prefetch batch size for `sync full` |
| `SEARCH_IWARA_PROXY` | unset | Outbound proxy (`socks5://127.0.0.1:1080`, `http://...`) |
| `SEARCH_IWARA_TRUST_ENV` | `true` | Honour `HTTP(S)_PROXY` / `ALL_PROXY` environment variables |
| `SEARCH_IWARA_LOG_FORMAT` / `SEARCH_IWARA_LOG_LEVEL` | `json` / `INFO` | Structured journald logging |
| `SEARCH_IWARA_BACKUP_DIR` / `SEARCH_IWARA_BACKUP_KEEP` | `<db_dir>/backups` / `7` | Backup directory and retained snapshot count |
| `SEARCH_IWARA_BACKUP_COMPRESS` | `true` (`systemd`) | Write `.sqlite3.gz` compressed snapshots |
| `SEARCH_IWARA_STABLE_PAGES` / `SEARCH_IWARA_MAX_PAGES` | `3` / unset | `sync latest` stop threshold and optional page cap |
| `SEARCH_IWARA_SYNC_HOURS` | `6` | `systemd` sync timer interval (`1`–`24` hours) |
| `SEARCH_IWARA_ALERT_WEBHOOK` | unset | HTTPS/HTTP webhook URL receiving JSON POST payloads on unit failure |
| `SEARCH_IWARA_METRICS_TOKEN` | unset (generated in `public` mode) | Bearer token required on `/metrics` when exposed publicly |
| `SEARCH_IWARA_API_DOCS_ENABLED` | `false` | Enable `/api/docs` |
| `SEARCH_IWARA_HSTS_MAX_AGE` | `63072000` | `Strict-Transport-Security` max-age in HTTPS mode (`0` disables) |

### TLS with Certbot

Use `certbot certonly --webroot` rather than `certbot --nginx` so Certbot does not overwrite the `nginx` config managed by `manage.py`:

```bash
sudo mkdir -p /var/www/html
sudo certbot certonly --webroot -w /var/www/html -d search.example.com
sudo ./deploy/linux/install.sh \
  --server-name search.example.com \
  --tls-cert /etc/letsencrypt/live/search.example.com/fullchain.pem \
  --tls-key  /etc/letsencrypt/live/search.example.com/privkey.pem
```

Both HTTP and HTTPS templates serve `/.well-known/acme-challenge/` from `/var/www/html` for automatic renewals.

## Security Hardening

- **Privilege separation**: `searchiwara` has `/usr/sbin/nologin` and write access only to the data and backup paths; application source remains owned by `root`.
- **Safe directory & ownership preparation**: `manage.py install` and `manage.py update` traverse `SEARCH_IWARA_DB`'s parent directory (`data_dir`) and `SEARCH_IWARA_BACKUP_DIR` (`backup_dir`) component-by-component using `O_NOFOLLOW` file descriptors and apply ownership/modes via `fchown`/`fchmod`. Both final directories must be real directories (symlinks are rejected). Intermediate ancestor symlinks are rejected unless both the symlink and its parent directory are owned by `root`, the parent is not group- or world-writable, and the target contains no `..`; prefer canonical real paths (e.g. `/opt/search-iwara/data` or `/var/lib/search-iwara`). Existing database files (`<db>`, `-wal`, `-shm`) must be single-link regular files (symlinks, hard-linked files, and non-regular entries fail closed), while non-regular entries (subdirectories, sockets, FIFOs) and hard-linked files in `backup_dir` are skipped without changing ownership (symlinks in `backup_dir` still fail closed).
- **Host path assumptions**: Privileged runs assume Linux kernel defaults (`fs.protected_hardlinks=1` and `fs.protected_symlinks=1`) remain enabled so the service account cannot hard-link files it does not own inside service-owned directories. Non-root owners of real ancestor directories (such as a `/home/<user>` checkout parent) are assumed to be trusted operators; for strict isolation, place the checkout under root-owned `/opt/search-iwara` and state under `/var/lib/search-iwara` or `/opt/search-iwara/data`.
- **`systemd` sandboxing**: Units enable `ProtectSystem=strict`, `ReadWritePaths=`, `ProtectHome=`, `PrivateTmp=true`, `PrivateDevices=true`, `NoNewPrivileges=true`, empty `CapabilityBoundingSet=`, `RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX`, `SystemCallFilter=@system-service`, `MemoryDenyWriteExecute=true`, `ProtectKernel*`, `ProtectProc=invisible`, and `UMask=0027`. Inspect with `systemd-analyze security search-iwara-web.service`.
- **`nginx` & webhook guards**: `server_tokens off`, `16 KiB` body limit, per-IP rate limiting (`10 r/s` burst `20` on HTML routes, `20 r/s` burst `40` on `/api/`), loopback-only `/metrics`, TLS 1.2/1.3, HSTS, and security headers preserved on `/static/` responses. Alert webhooks reject `file://`, embedded credentials, cloud metadata IPs (`169.254.169.254`), and unsafe redirects.

## Health Checks, Metrics & Alerts

| Endpoint | Purpose |
|---|---|
| `GET /healthz` | Liveness check (`200` when the web process is up) |
| `GET /readyz` | Readiness check (`200` when SQLite is readable and at Schema v5, `503` otherwise) |
| `GET /metrics` | Prometheus metrics (request latency histograms, dataset counts, last sync status, request/retry/throttle counters) |

`/metrics` is loopback-only by default. When binding publicly or running in Docker, set `SEARCH_IWARA_METRICS_TOKEN` and configure Prometheus with `Authorization: Bearer <token>`.

[`deploy/prometheus/alerts.yml`](../deploy/prometheus/alerts.yml) defines five alert rules (`SearchIwaraDown`, `SearchIwaraSyncStale`, `SearchIwaraSyncFailed`, `SearchIwaraThrottled`, `SearchIwaraHighLatency`):

```bash
sudo install -m 0644 deploy/prometheus/alerts.yml /etc/prometheus/rules/search-iwara-alerts.yml
promtool check rules /etc/prometheus/rules/search-iwara-alerts.yml
```

## Backups & Restore

`search-iwara-backup.timer` (on `systemd`) and the `backup` service (in Docker Compose) run daily using SQLite's online backup API, verify `PRAGMA quick_check` and free disk headroom before writing, and rotate older snapshots. On a Linux host, check `SEARCH_IWARA_BACKUP_DIR` in the service environment file. It defaults to `<db_dir>/backups`. Docker Compose stores backups in `/data/backups`.

> [!IMPORTANT]
> **Rolling back from v0.3.0 to v0.2.2** requires a pre-upgrade Schema v4 snapshot.
> Stop the web service, both sync and backup timers, and any running sync and backup jobs.
> Keep them stopped while switching to the v0.2.2 code, dependencies and service definitions
> and restoring the verified v4 snapshot. Reload systemd after changing the units.
> Before restarting anything, confirm that the service points to v0.2.2. The v0.3.0 web
> unit runs migrations at startup and would immediately upgrade the restored database to v5.
> Archive newer compressed snapshots separately because v0.2.2 rotates only `*.sqlite3` files.

Stop any manual jobs first. The examples stop managed services, validate the snapshot in a temporary file next to the live database and checkpoint the old database before an atomic swap. If a step fails, investigate before restarting. Keep a separate copy of the original database and its sidecars if you may need to revert the restore.

### Restore on a Linux Host (`systemd`)

Replace `BACKUP` with the snapshot you want to restore (both `.sqlite3.gz` and uncompressed `.sqlite3` backups are supported; set `EXPECTED_SCHEMA="4"` when restoring a Schema v4 snapshot for a v0.2.2 rollback). The outer subshell uses `set -euo pipefail` so any failure during shutdown, staging, verification, checkpointing, swap, restart, or readiness polling stops the procedure without exiting your interactive shell:

```bash
(
  set -euo pipefail

  BACKUP="/opt/search-iwara/data/backups/oreno3d-20260410T040000Z.sqlite3.gz"
  EXPECTED_SCHEMA="5"

  # Read only deployment paths and listener settings. Parse the systemd file as data.
  SETTINGS=$(sudo python3 -I - <<'PYCONFIG'
import shlex
import subprocess
from pathlib import Path

def unit_value(key):
    result = subprocess.run(
        ["systemctl", "show", "-p", key, "--value", "search-iwara-web.service"],
        text=True, capture_output=True,
    )
    return result.stdout.strip() if result.returncode == 0 else ""

keys = ("APP_DIR", "SEARCH_IWARA_DB", "SEARCH_IWARA_HOST", "SEARCH_IWARA_PORT",
        "SEARCH_IWARA_SERVICE_USER", "SEARCH_IWARA_SERVICE_GROUP")
values = {}
for line in Path("/etc/search-iwara/search-iwara.env").read_text(encoding="utf-8").splitlines():
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        continue
    key, raw = stripped.split("=", 1)
    key = key.strip()
    if key in keys:
        fields = shlex.split(raw)
        if len(fields) != 1 or not fields[0] or any(ch.isspace() for ch in fields[0]):
            raise SystemExit(f"Check {key} before restoring")
        values[key] = fields[0]

# Older installations may store the account only in the web unit.
user, group = keys[-2:]
if user not in values:
    values[user] = unit_value("User") or "searchiwara"
if group not in values:
    values[group] = unit_value("Group") or values[user]
for key in keys:
    if not values.get(key) or any(ch.isspace() for ch in values[key]):
        raise SystemExit(f"Check {key} before restoring")
print(*(values[key] for key in keys))
PYCONFIG
  )
  read -r APP_DIR DB HOST PORT SERVICE_USER SERVICE_GROUP <<< "$SETTINGS"
  test -n "$SERVICE_GROUP"

  sudo systemctl stop \
    search-iwara-web.service \
    search-iwara-sync.timer search-iwara-sync.service \
    search-iwara-backup.timer search-iwara-backup.service

  sudo -u "$SERVICE_USER" -g "$SERVICE_GROUP" sh -eu -c '
    BACKUP=$1
    DB=$2
    APP_DIR=$3
    EXPECTED_SCHEMA=$4
    STAGE=$(mktemp "${DB}.restore.XXXXXX")
    trap '\''rm -f -- "$STAGE" "${STAGE}-wal" "${STAGE}-shm"'\'' EXIT

    case "$BACKUP" in
      *.gz)
        gzip -t -- "$BACKUP"
        gzip -dc -- "$BACKUP" > "$STAGE"
        ;;
      *)
        cp -- "$BACKUP" "$STAGE"
        ;;
    esac
    test -s "$STAGE"

    "${APP_DIR}/.venv/bin/python" - "$STAGE" "$DB" "$EXPECTED_SCHEMA" <<'\''PY'\''
import contextlib, sqlite3, sys
from pathlib import Path

stage, db, expected_schema = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
if not stage.is_file() or stage.stat().st_size == 0:
    raise SystemExit("staged backup is empty")

required = {
    "movies", "authors", "tags", "origins", "characters",
    "movie_tags", "movie_origins", "movie_characters",
    "movie_search", "movie_search_short", "entity_stats",
    "crawl_state", "crawl_errors", "sync_runs", "app_meta",
}
with contextlib.closing(sqlite3.connect(f"{stage.resolve().as_uri()}?mode=ro", uri=True)) as conn:
    qc = conn.execute("PRAGMA quick_check").fetchall()
    if qc != [("ok",)]:
        raise SystemExit(f"staged backup failed quick_check: {qc}")
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = '\''table'\''")}
    missing = sorted(required - tables)
    if missing:
        raise SystemExit(f"staged backup missing Search Iwara tables: {missing}")
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version != expected_schema:
        raise SystemExit(f"staged backup schema v{version} != expected v{expected_schema}")

if not db.exists() and any(Path(f"{db}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
    raise SystemExit("archive orphaned SQLite sidecars before restoring")
if db.exists():
    with contextlib.closing(sqlite3.connect(db, timeout=5)) as live:
        busy, log, ckpt = live.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy != 0 or (log != -1 and ckpt != log):
            raise SystemExit(f"old database checkpoint incomplete: busy={busy} log={log} checkpointed={ckpt}")
if Path(f"{db}-journal").exists():
    raise SystemExit("archive the original database and rollback journal together before restoring")
PY

    chmod 0640 "$STAGE"
    rm -f -- "${DB}-wal" "${DB}-shm"
    mv -fT -- "$STAGE" "$DB"
  ' _ "$BACKUP" "$DB" "$APP_DIR" "$EXPECTED_SCHEMA"

  if [[ "$EXPECTED_SCHEMA" == 4 ]]; then
    echo "Snapshot restored. Keep services stopped until v0.2.2 is installed."
    exit 0
  fi
  sudo systemctl start search-iwara-web.service

  case "$HOST" in
    0.0.0.0) READY_HOST="127.0.0.1" ;;
    ::)      READY_HOST="[::1]" ;;
    *:*)     READY_HOST="[${HOST}]" ;;
    *)       READY_HOST="$HOST" ;;
  esac

  READY=0
  for _ in $(seq 1 30); do
    if curl -fsS --max-time 2 "http://${READY_HOST}:${PORT}/readyz"; then
      READY=1
      break
    fi
    sleep 1
  done
  test "$READY" -eq 1
  sudo systemctl start search-iwara-sync.timer search-iwara-backup.timer
)
```

- Use the environment file generated by the installer. Adjust its path if you used `--env-file`. The configured service account must be able to read the snapshot.
- If the existing live database is already corrupted and `PRAGMA wal_checkpoint(TRUNCATE)` fails, move `${DB}`, `${DB}-wal`, and `${DB}-shm` aside into a separate recovery directory first before running the restore.
- For Schema v4, the example stops after the swap. After switching to v0.2.2 and running `sudo systemctl daemon-reload`, start the web unit and check its configured `/readyz` endpoint. Then start both `search-iwara-sync.timer` and `search-iwara-backup.timer`.

### Restore with Docker Compose

From the directory containing `compose.yaml`, list available snapshots if needed (`docker compose exec backup ls -la /data/backups`), then replace `BACKUP` with the snapshot path inside `/data/backups` (both `.sqlite3.gz` and uncompressed `.sqlite3` backups are supported; set `EXPECTED_SCHEMA="4"` for a v0.2.2 rollback):

```bash
(
  set -euo pipefail

  BACKUP="/data/backups/oreno3d-20260410T040000Z.sqlite3.gz"
  EXPECTED_SCHEMA="5"

  docker compose stop

  docker compose run --rm --no-deps web sh -eu -c '
    BACKUP=$1
    DB=/data/oreno3d.sqlite3
    EXPECTED_SCHEMA=$2
    STAGE=$(mktemp "${DB}.restore.XXXXXX")
    trap '\''rm -f -- "$STAGE" "${STAGE}-wal" "${STAGE}-shm"'\'' EXIT

    case "$BACKUP" in
      *.gz)
        gzip -t -- "$BACKUP"
        gzip -dc -- "$BACKUP" > "$STAGE"
        ;;
      *)
        cp -- "$BACKUP" "$STAGE"
        ;;
    esac
    test -s "$STAGE"

    python - "$STAGE" "$DB" "$EXPECTED_SCHEMA" <<'\''PY'\''
import contextlib, sqlite3, sys
from pathlib import Path

stage, db, expected_schema = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
if not stage.is_file() or stage.stat().st_size == 0:
    raise SystemExit("staged backup is empty")

required = {
    "movies", "authors", "tags", "origins", "characters",
    "movie_tags", "movie_origins", "movie_characters",
    "movie_search", "movie_search_short", "entity_stats",
    "crawl_state", "crawl_errors", "sync_runs", "app_meta",
}
with contextlib.closing(sqlite3.connect(f"{stage.resolve().as_uri()}?mode=ro", uri=True)) as conn:
    qc = conn.execute("PRAGMA quick_check").fetchall()
    if qc != [("ok",)]:
        raise SystemExit(f"staged backup failed quick_check: {qc}")
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = '\''table'\''")}
    missing = sorted(required - tables)
    if missing:
        raise SystemExit(f"staged backup missing Search Iwara tables: {missing}")
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version != expected_schema:
        raise SystemExit(f"staged backup schema v{version} != expected v{expected_schema}")

if not db.exists() and any(Path(f"{db}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
    raise SystemExit("archive orphaned SQLite sidecars before restoring")
if db.exists():
    with contextlib.closing(sqlite3.connect(db, timeout=5)) as live:
        busy, log, ckpt = live.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy != 0 or (log != -1 and ckpt != log):
            raise SystemExit(f"old database checkpoint incomplete: busy={busy} log={log} checkpointed={ckpt}")
if Path(f"{db}-journal").exists():
    raise SystemExit("archive the original database and rollback journal together before restoring")
PY

    chmod 0640 "$STAGE"
    rm -f -- "${DB}-wal" "${DB}-shm"
    mv -fT -- "$STAGE" "$DB"
  ' _ "$BACKUP" "$EXPECTED_SCHEMA"

  if [[ "$EXPECTED_SCHEMA" == 4 ]]; then
    echo "Snapshot restored. Keep services stopped until the v0.2.2 image is selected."
    exit 0
  fi
  docker compose up -d web

  LISTEN=$(docker compose port web 8000 | head -n 1)
  test -n "$LISTEN"
  case "$LISTEN" in
    0.0.0.0:*) LISTEN="127.0.0.1:${LISTEN#0.0.0.0:}" ;;
    \[::\]:*)  LISTEN="[::1]:${LISTEN#\[::\]:}" ;;
  esac

  READY=0
  for _ in $(seq 1 30); do
    if curl -fsS --max-time 2 "http://${LISTEN}/readyz"; then
      READY=1
      break
    fi
    sleep 1
  done
  test "$READY" -eq 1
  docker compose up -d sync backup
)
```

- The container runs as `searchiwara:searchiwara` (UID/GID `10001`), so files staged inside `/data` keep the expected volume ownership automatically.
- `docker compose port web 8000` resolves the effective host listener (including `SEARCH_IWARA_PORT` set in `.env`) instead of assuming port `8000`.
- For Schema v4, the example stops after the swap. Pin the v0.2.2 image in `SEARCH_IWARA_IMAGE` and use the target release’s Compose file before starting the stack. Verify the web service before resuming background jobs.

For common deployment issues, see [docs/troubleshooting.md](troubleshooting.md).
