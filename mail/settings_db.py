"""
App-wide key/value settings — used for the Samsung Agent (mail) API
and login credentials (W1 mail vs NERP / recorded RPA — separate passwords).
"""
import os

from sqlalchemy import Column, MetaData, String, Table, Text, select

from db import engine, init_db

metadata = MetaData()

app_settings = Table(
    "app_settings", metadata,
    Column("key", String(64), primary_key=True),
    Column("value", Text),
)


def _ensure_table():
    init_db()
    metadata.create_all(engine)


AGENT_KEYS = (
    "agent_api_url",
    "agent_api_key",
    "agent_mail_component_id",
)

SSO_KEYS = (
    "sso_username",
    "sso_password",
)

W1_KEYS = (
    "w1_username",
    "w1_password",
)

OTP_KEYS = (
    "otp_secret",
)

TABLEAU_KEYS = (
    "tableau_username",
    "tableau_password",
)

ALERT_KEYS = (
    "alert_emails",
    "alert_cc_emails",
    "stuck_minutes",
)

DIGEST_KEYS = (
    "digest_enabled",
    "digest_time",
    "digest_emails",
    "digest_skip_empty",
    "digest_last_sent_at",
)

NERP_KEYS = (
    "nerp_env",
)

CDP_WATCHDOG_KEYS = (
    "cdp_watchdog_enabled",
    "cdp_port",
    "cdp_chrome_path",
    "cdp_profile_dir",
    "cdp_check_seconds",
)

DEFAULTS = {
    "agent_mail_component_id": "knox_portal_mail-1irUi",
    "stuck_minutes": "60",
    "nerp_env": "prod",
    "digest_enabled": "1",
    "digest_time": "18:00",
    "digest_skip_empty": "1",
    "cdp_port": "9333",
    "cdp_check_seconds": "15",
}


def get_setting(key: str, default: str = "") -> str:
    _ensure_table()
    with engine.connect() as conn:
        row = conn.execute(select(app_settings.c.value).where(app_settings.c.key == key)).first()
    if row and row[0]:
        return row[0]
    return DEFAULTS.get(key, default)


def set_setting(key: str, value: str):
    _ensure_table()
    value = (value or "").strip()
    with engine.begin() as conn:
        existing = conn.execute(select(app_settings.c.key).where(app_settings.c.key == key)).first()
        if existing:
            conn.execute(app_settings.update().where(app_settings.c.key == key).values(value=value))
        else:
            conn.execute(app_settings.insert().values(key=key, value=value))


def get_agent_config() -> dict:
    return {k: get_setting(k) for k in AGENT_KEYS}


def is_agent_configured() -> bool:
    cfg = get_agent_config()
    required = ("agent_api_url", "agent_api_key", "agent_mail_component_id")
    return all(cfg.get(k) for k in required)


def get_sso_username() -> str:
    """NERP / recorded RPA SSO username."""
    stored = get_setting("sso_username")
    if stored:
        return stored
    import config
    return (getattr(config, "NERP_USERNAME", None) or "").strip()


def get_sso_password() -> str:
    """NERP / recorded RPA SSO password."""
    stored = get_setting("sso_password")
    if stored:
        return stored
    import config
    return (getattr(config, "NERP_PASSWORD", None) or "").strip()


def save_sso_credentials(username: str, password: str, *, keep_password_if_blank: bool = True):
    """Persist NERP SSO credentials to the settings DB and sync into .env."""
    username = (username or "").strip()
    password = password if password is not None else ""
    set_setting("sso_username", username)
    dotenv_updates = {"NERP_USERNAME": username}
    if password or not keep_password_if_blank:
        set_setting("sso_password", password.strip())
        dotenv_updates["NERP_PASSWORD"] = password.strip()
    _sync_dotenv(dotenv_updates)
    # Refresh in-process config so the next RPA run picks them up without restart.
    try:
        import config
        if username:
            config.NERP_USERNAME = username
        if password or not keep_password_if_blank:
            config.NERP_PASSWORD = password.strip()
    except Exception:
        pass


def get_w1_username() -> str:
    """W1 portal username. Falls back to NERP username if unset."""
    stored = get_setting("w1_username")
    if stored:
        return stored
    return get_sso_username()


def get_w1_password() -> str:
    """W1 portal password. Falls back to NERP password if unset."""
    stored = get_setting("w1_password")
    if stored:
        return stored
    return get_sso_password()


def save_w1_credentials(username: str, password: str, *, keep_password_if_blank: bool = True):
    """Persist W1 mail credentials (separate from NERP)."""
    username = (username or "").strip()
    password = password if password is not None else ""
    set_setting("w1_username", username)
    if password or not keep_password_if_blank:
        set_setting("w1_password", password.strip())


def get_tableau_username() -> str:
    """d2cbi / Tableau MFA username. Falls back to NERP username if unset."""
    stored = get_setting("tableau_username")
    if stored:
        return stored
    return get_sso_username()


def get_tableau_password() -> str:
    """d2cbi / Tableau MFA password. Does NOT fall back to NERP — different site."""
    return (get_setting("tableau_password", "") or "").strip()


def save_tableau_credentials(username: str, password: str, *, keep_password_if_blank: bool = True):
    """Persist Tableau / d2cbi login (separate from W1 and NERP)."""
    username = (username or "").strip()
    password = password if password is not None else ""
    set_setting("tableau_username", username)
    if password or not keep_password_if_blank:
        set_setting("tableau_password", password.strip())


def get_otp_secret() -> str:
    """Base32 TOTP secret for MFA (Tableau / web traffic, etc.)."""
    return (get_setting("otp_secret", "") or "").strip()


def save_otp_secret(secret: str) -> None:
    """Persist the TOTP secret. Pass empty to clear."""
    set_setting("otp_secret", (secret or "").strip())


def clear_otp_secret() -> None:
    set_setting("otp_secret", "")


def get_nerp_env() -> str:
    """Active NERP environment: 'prod' or 'test'."""
    stored = (get_setting("nerp_env", "") or "").strip().lower()
    if stored in ("test", "testing", "qa", "nerpsr"):
        return "test"
    if stored in ("prod", "production", "live", "nerps"):
        return "prod"
    import config
    raw = (getattr(config, "NERP_ENV", None) or "prod").strip().lower()
    if raw in ("test", "testing", "qa", "nerpsr"):
        return "test"
    return "prod"


def get_nerp_url() -> str:
    """FLP start URL for the active NERP environment."""
    import config
    return config.nerp_url(get_nerp_env())


def save_nerp_env(env: str) -> str:
    """Persist NERP env (prod/test) and refresh in-process config.NERP_URL."""
    import config
    value = "test" if (env or "").strip().lower() in ("test", "testing", "qa", "nerpsr") else "prod"
    set_setting("nerp_env", value)
    config.NERP_ENV = value
    config.NERP_URL = config.nerp_url(value)
    # Keep RPA job start_url rows in sync so the dashboard doesn't show stale prod/test.
    try:
        from sqlalchemy import text as sqltext
        from db import engine
        with engine.begin() as conn:
            conn.execute(
                sqltext(
                    "UPDATE rpa_jobs SET start_url = :url "
                    "WHERE rpa_id IN ('final_oc', 'final_oc_multi', 'nerp_upload_pi') "
                    "   OR start_url LIKE '%nerps.sec.samsung.net%' "
                    "   OR start_url LIKE '%nerpsr.sec.samsung.net%'"
                ),
                {"url": config.NERP_URL},
            )
    except Exception as e:
        print(f"[settings] Could not sync RPA start_url rows: {e}")
    return value

def _sync_dotenv(updates: dict):
    """Merge key=value pairs into the project .env (create if missing)."""
    import config

    path = os.path.join(config.BASE_DIR, ".env")
    existing: dict = {}
    order: list = []
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            for raw in f:
                line = raw.rstrip("\n")
                if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
                    order.append(("raw", line))
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                existing[key] = val.strip().strip('"').strip("'")
                order.append(("key", key))
    for k, v in updates.items():
        if not k:
            continue
        if k not in existing:
            order.append(("key", k))
        existing[k] = v
    lines = []
    seen = set()
    for kind, item in order:
        if kind == "raw":
            lines.append(item)
            continue
        if item in seen:
            continue
        seen.add(item)
        lines.append(f"{item}={existing.get(item, '')}")
    for k, v in existing.items():
        if k not in seen:
            lines.append(f"{k}={v}")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines).rstrip() + "\n")
