"""
Central configuration for Samsung automation pipelines.
Change values here and every script picks them up.
"""
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_dotenv():
    """Load .env from project root (optional — for NERP_PASSWORD etc.)."""
    path = os.path.join(BASE_DIR, ".env")
    if not os.path.isfile(path):
        return
    try:
        from dotenv import load_dotenv
        load_dotenv(path)
    except ImportError:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key, val = key.strip(), val.strip().strip('"').strip("'")
                if key and val and key not in os.environ:
                    os.environ[key] = val


_load_dotenv()

# ── W1 / Order Extract ─────────────────────────────────────────
# Live Windows box profile (override with env DESKTOP_DIR if needed).
DESKTOP_DIR = os.environ.get("DESKTOP_DIR") or r"C:\Users\Daniel\Desktop"
DOWNLOAD_DIR = os.path.join(DESKTOP_DIR, "Order-Extract")

# Chrome profile that stays logged into W1 (created on first run)
PROFILE_DIR = os.path.join(BASE_DIR, "chrome-profile")

W1_URL = "http://w1.samsung.net"
# Hit the bare host so a valid cookie rides straight into the W1 shell.
# /portalapp/home and /loginapp/login both force re-auth on stale cookies
# and trip the Samsung single-session collision against Teams Windows SSO.

# Set True to hide the browser window on scheduled W1 runs.
HEADLESS = False

# ── Mail monitoring ────────────────────────────────────────────
# Scheduler checks every N seconds for jobs whose next_run time has passed.
# Jobs do NOT run immediately on startup — configure them in the dashboard.
SCHEDULER_TICK_SECONDS = 60

# Clock grid for mail cron (minutes). Jobs snap to this grid (:00, :05, :10…)
# and are staggered so they don't overlap — e.g. 12:00, 12:15, 12:30, 12:45.
SCHEDULER_SLOT_MINUTES = 5
SCHEDULER_MIN_INTERVAL_MINUTES = 5

# Default interval when seeding jobs from MAIL_FILTERS below (minutes).
DEFAULT_JOB_INTERVAL_MINUTES = 120
DEFAULT_JOB_INTERVAL_HOURS = 2  # legacy alias (hours ≈ minutes / 60)

# Each filter = one mailbox + subject pattern → one SQL table.
# Add more dicts to monitor additional email types.
MAIL_FILTERS = [
    {
        "id": "order_extract",
        "mailbox": "Extract",
        "subject": "Order Extract - AE/GCC",
        "table": "orders",
        "folder": "Order-Extract",
    },
    {
        "id": "product_extract",
        "mailbox": "Product Extract",
        "subject": "Product Extract - SGE+GCC",
        "table": "product_orders",
        "folder": "Product-Extract",
    },
]

# Embedded cron inside dashboard.py (set False to use run_monitor.bat separately).
DASHBOARD_RUNS_SCHEDULER = True

# Backward-compatible aliases (first filter)
MAILBOX = MAIL_FILTERS[0]["mailbox"]
MAIL_SUBJECT = MAIL_FILTERS[0]["subject"]
MONITOR_INTERVAL_HOURS = DEFAULT_JOB_INTERVAL_HOURS

# ── NERP RPA ───────────────────────────────────────────────────
# Switch with NERP_ENV ("prod" | "test"), Settings → NERP environment,
# or env var NERP_ENV. Scripts/codegen rewrite nerps/nerpsr gotos to match.
NERP_ENV = (os.environ.get("NERP_ENV") or "prod").strip().lower()
NERP_URL_PROD = "https://nerps.sec.samsung.net/sap/bc/ui2/flp#Shell-home"
NERP_URL_TEST = "https://nerpsr.sec.samsung.net/sap/bc/ui2/flp#Utility-home"


def nerp_url(env=None):
    """Resolve the active NERP FLP URL for prod or test."""
    e = (env or NERP_ENV or "prod").strip().lower()
    if e in ("test", "testing", "qa", "nerpsr"):
        return NERP_URL_TEST
    return NERP_URL_PROD


NERP_URL = nerp_url()
NERP_PROFILE_DIR = os.path.join(BASE_DIR, "chrome-profile-nerp")
NERP_HEADLESS = False

# Samsung SSO — edit here. Empty .env values are ignored; non-empty env overrides.
NERP_USERNAME = os.environ.get("NERP_USERNAME") or "m.tasoglu"
NERP_PASSWORD = os.environ.get("NERP_PASSWORD") or "Pass2002?"

NERP_UPLOAD_FILE = os.path.join(BASE_DIR, "data", "Book1.xlsx")
NERP_PROGRAM_UPLOAD = "ZLSDF50270"
NERP_PROGRAM_PI = "ZSDM31520"

# Recorded Playwright codegen scripts (one .py per custom RPA job).
RPA_SCRIPTS_DIR = os.path.join(BASE_DIR, "rpa", "scripts")

# Max concurrent RPA Chrome windows after mail download (separate processes).
# Each worker uses its own Chrome profile + upload/PDF folders.
RPA_PARALLEL_WORKERS = int(os.environ.get("RPA_PARALLEL_WORKERS", "4"))

# Email a screenshot + logs if a Live session is still running after this many minutes.
# Override in Settings → Stuck-session alerts (or env RPA_STUCK_MINUTES).
RPA_STUCK_MINUTES = int(os.environ.get("RPA_STUCK_MINUTES", "60"))

# How long a work item may be "running" before another worker can reclaim it.
# Short enough that a crashed Chrome does not freeze its RPA for an hour.
RPA_WORK_LEASE_MINUTES = int(os.environ.get("RPA_WORK_LEASE_MINUTES", "20"))

# How many times a worker subprocess may be re-spawned on transient Chrome
# failures (bind errors, SingletonLock, early crash). Each retry picks a new
# port + profile. The Chrome launch itself also retries inside the child.
RPA_WORKER_MAX_ATTEMPTS = int(os.environ.get("RPA_WORKER_MAX_ATTEMPTS", "3"))

LOG_DIR = os.path.join(BASE_DIR, "logs")
MAIL_CDP_PORT = 9222

# Optional: if set, mail jobs attach to an already-running Chrome at this
# CDP endpoint instead of launching their own, so they share the user's
# Samsung SSO session (no single-session collision with Teams/Windows SSO).
# Launch that Chrome once with:
#   chrome.exe --remote-debugging-port=9333
# then set MAIL_CDP_ATTACH_URL=http://localhost:9333 in .env.
# Empty = disabled, fall back to launching our own Chrome.
MAIL_CDP_ATTACH_URL = os.environ.get("MAIL_CDP_ATTACH_URL", "")

# ── Database ───────────────────────────────────────────────────
# SQLite by default (WAL mode enabled for concurrent dashboard reads).
# For heavy LAN querying, switch to MySQL on a small server:
#   DB_URL = "mysql+pymysql://user:password@host:3306/dbname"
DB_URL = f"sqlite:///{os.path.join(BASE_DIR, 'orders.db')}"

ORDERS_TABLE = MAIL_FILTERS[0]["table"]

# ── Dashboard (LAN-accessible) ─────────────────────────────────
# Optional API key for LAN access (leave empty to allow all on the network).
# Colleagues pass header:  X-API-Key: your-key-here
API_KEY = os.environ.get("API_KEY", "")

# Bind 0.0.0.0 so colleagues on the same network can open the dashboard.
# Example: http://192.168.1.50:5000
DASHBOARD_HOST = "0.0.0.0"
DASHBOARD_PORT = 5000

# ── Legacy scheduler ───────────────────────────────────────────
INTERVAL_HOURS = 2
