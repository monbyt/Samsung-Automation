"""
Flask blueprint — Settings + Email Jobs UI.

Wire into dashboard.py with:
    from mail.email_web import email_bp
    app.register_blueprint(email_bp)
"""
from html import escape as html_escape

from flask import Blueprint, jsonify, redirect, render_template_string, request, url_for

from mail.email_jobs_db import (
    delete_email_job, get_email_job_for_rpa, list_email_jobs,
    mark_send_finished, upsert_email_job,
)
from mail.sender import SendError, send_for_rpa
from mail.settings_db import AGENT_KEYS, get_agent_config, is_agent_configured, set_setting

email_bp = Blueprint("email_bp", __name__)


_STYLE = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body { margin: 0; background: #0d1017; color: #e6e9ef;
  font-family: -apple-system, Segoe UI, Roboto, sans-serif; }
.wrap { max-width: 1200px; margin: 0 auto; padding: 24px 24px 64px; }
nav { display: flex; gap: 12px; margin-bottom: 24px; flex-wrap: wrap; }
nav a { color: #8ab4ff; text-decoration: none; font-size: 14px; padding: 6px 12px;
  border-radius: 8px; background: #161b26; border: 1px solid #232a38; }
nav a.active { background: #232a38; color: #fff; }
h1 { font-size: 22px; margin: 0 0 4px; }
.sub { color: #8a94a6; font-size: 13px; margin-bottom: 24px; }
.panel { background: #161b26; border: 1px solid #232a38; border-radius: 12px;
  padding: 20px; margin-bottom: 20px; }
.panel h2 { font-size: 13px; margin: 0 0 14px; color: #b7c0d0;
  text-transform: uppercase; letter-spacing: .04em; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid #232a38; vertical-align: top; }
th { color: #8a94a6; font-weight: 500; white-space: nowrap; }
tr:hover td { background: #1b2130; }
.ok { color: #4ec98a; } .err { color: #ef6a6a; }
.muted { color: #8a94a6; font-size: 13px; }
textarea, input[type=text], input[type=number], input[type=password], input[type=time], select {
  background: #0d1017; color: #e6e9ef; border: 1px solid #232a38;
  border-radius: 8px; padding: 10px; font-family: inherit; font-size: 13px; width: 100%; }
textarea { min-height: 120px; font-family: monospace; }
button { background: #232a38; color: #e6e9ef; border: 1px solid #3a4458;
  border-radius: 8px; padding: 8px 14px; cursor: pointer; }
.btn-run { background: #1a4d2e; border-color: #2d6b42; }
.btn-danger { background: #4d1a1a; border-color: #6b2d2d; }
.btn-sm { font-size: 12px; padding: 4px 10px; }
.form-row { margin-bottom: 14px; }
.form-row label { display: block; font-size: 12px; color: #8a94a6; margin-bottom: 4px; }
.flash { padding: 12px; border-radius: 8px; margin-bottom: 16px; }
.flash.ok { background: #1a3d2a; color: #4ec98a; }
.flash.err { background: #3d1a1a; color: #ef6a6a; }
.pill { font-size: 11px; padding: 2px 8px; border-radius: 999px;
  background: #232a38; color: #b7c0d0; }
.grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
@media (max-width: 720px) { .grid-2 { grid-template-columns: 1fr; } }
.tokens { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
.token { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11px; padding: 3px 8px; border-radius: 6px; cursor: pointer;
  background: #0d1017; border: 1px solid #3a4458; color: #8ab4ff; }
.token:hover { border-color: #8ab4ff; color: #fff; }
.token-help { margin-top: 10px; padding: 12px; border-radius: 8px;
  background: #0d1017; border: 1px dashed #232a38; }
"""


def _shell(title: str, active: str, body: str, **ctx) -> str:
    template = f"""
<!doctype html><html><head><meta charset="utf-8">
<title>{{{{ title }}}} — Samsung Mail DB</title>
<style>{_STYLE}</style></head><body>
<div class="wrap">
  <nav>
    <a href="/">Overview</a>
    <a href="/jobs">Mail Jobs</a>
    <a href="/rpa">RPA Tools</a>
    <a href="/email-jobs" class="{{{{ 'active' if active=='email' else '' }}}}">Email Jobs</a>
    <a href="/settings" class="{{{{ 'active' if active=='settings' else '' }}}}">Settings</a>
    <a href="/data">Data Explorer</a>
  </nav>
  {body}
</div></body></html>
"""
    return render_template_string(template, title=title, active=active, **ctx)


def _flash(msg: str, ok: bool = True) -> str:
    if not msg:
        return ""
    cls = "ok" if ok else "err"
    return f'<div class="flash {cls}">{msg}</div>'


# ── Settings ──────────────────────────────────────────────────────────────

_AGENT_LABELS = {
    "agent_api_url": (
        "Agent API URL",
        "e.g. https://agent.sec.samsung.net/api/v1/run/&lt;flow-id&gt;?stream=false",
    ),
    "agent_api_key": (
        "API key",
        "Sent as the x-api-key header (starts with sk-)",
    ),
    "agent_mail_component_id": (
        "Mail component ID",
        "Langflow component id inside the flow — default: knox_portal_mail-1irUi",
    ),
}


@email_bp.route("/settings/otp/code")
def settings_otp_code():
    """Live TOTP for the Settings panel (and RPA health checks)."""
    from mail.otp import code_status
    return jsonify(code_status())


@email_bp.route("/settings", methods=["GET", "POST"])
def settings_page():
    from mail.settings_db import (
        get_sso_password, get_sso_username,
        save_sso_credentials, save_tableau_credentials, save_w1_credentials,
    )

    msg = ""
    ok = True
    if request.method == "POST":
        form = request.form
        section = form.get("section", "agent")
        try:
            if section == "sso":
                save_sso_credentials(
                    form.get("sso_username", ""),
                    form.get("sso_password", ""),
                    keep_password_if_blank=True,
                )
                msg = "NERP login credentials saved."
            elif section == "w1":
                save_w1_credentials(
                    form.get("w1_username", ""),
                    form.get("w1_password", ""),
                    keep_password_if_blank=True,
                )
                msg = "W1 login credentials saved."
            elif section == "tableau":
                save_tableau_credentials(
                    form.get("tableau_username", ""),
                    form.get("tableau_password", ""),
                    keep_password_if_blank=True,
                )
                msg = "Tableau / d2cbi login credentials saved."
            elif section == "otp_clear":
                from mail.otp import clear_secret
                clear_secret()
                msg = "MFA OTP secret cleared."
            elif section == "otp":
                from mail.otp import save_secret
                raw = (form.get("otp_secret", "") or "").strip()
                upload = request.files.get("otp_file")
                if upload and upload.filename:
                    try:
                        file_text = upload.read().decode("utf-8", errors="replace")
                    except Exception as e:
                        raise ValueError(f"Could not read uploaded file: {e}") from e
                    raw = file_text if file_text.strip() else raw
                if not raw:
                    raise ValueError(
                        "Paste a secret / otpauth:// URI, or upload otp_secret.txt."
                    )
                save_secret(raw)
                from mail.otp import otp_secret_path
                msg = (
                    f"MFA OTP secret saved. Live codes appear below. "
                    f"Copy {otp_secret_path()} to another PC to transfer it."
                )
            elif section == "nerp_env":
                from mail.settings_db import save_nerp_env, get_nerp_url
                env = save_nerp_env(form.get("nerp_env", "prod"))
                msg = f"NERP environment set to {env.upper()} ({get_nerp_url()})."
            elif section == "alerts":
                set_setting("alert_emails", form.get("alert_emails", ""))
                set_setting("alert_cc_emails", form.get("alert_cc_emails", ""))
                set_setting("stuck_minutes", form.get("stuck_minutes", "60"))
                msg = "Alert settings saved."
            elif section == "digest":
                set_setting("digest_enabled", "1" if form.get("digest_enabled") else "0")
                set_setting("digest_time", form.get("digest_time", "18:00") or "18:00")
                set_setting("digest_emails", form.get("digest_emails", ""))
                set_setting("digest_skip_empty", "1" if form.get("digest_skip_empty") else "0")
                msg = "Order Creation digest settings saved."
            elif section == "pop3":
                set_setting("pop3_enabled", "1" if form.get("pop3_enabled") else "0")
                set_setting("pop3_host", (form.get("pop3_host", "") or "").strip())
                set_setting("pop3_port", (form.get("pop3_port", "") or "").strip())
                set_setting("pop3_username", (form.get("pop3_username", "") or "").strip())
                pop3_pw = (form.get("pop3_password", "") or "").strip()
                if pop3_pw:
                    set_setting("pop3_password", pop3_pw)
                state = "ON" if form.get("pop3_enabled") else "OFF"
                msg = f"POP3 mail settings saved (POP3 is {state})."
            elif section == "cdp_watchdog":
                set_setting("cdp_watchdog_enabled", "1" if form.get("cdp_watchdog_enabled") else "0")
                set_setting("cdp_port", (form.get("cdp_port", "") or "9333").strip())
                set_setting("cdp_chrome_path", (form.get("cdp_chrome_path", "") or "").strip())
                set_setting("cdp_profile_dir", (form.get("cdp_profile_dir", "") or "").strip())
                set_setting("cdp_check_seconds", (form.get("cdp_check_seconds", "") or "15").strip())
                try:
                    import chrome_watchdog
                    chrome_watchdog.start()
                except Exception as exc:
                    print(f"CDP watchdog start skipped: {exc}", flush=True)
                state = "ON" if form.get("cdp_watchdog_enabled") else "OFF"
                msg = f"CDP watchdog settings saved (watchdog is {state})."
            elif section == "digest_test":
                from mail.oc_digest import send_digest
                to = send_digest(force=True)
                msg = f"Order Creation digest sent to {to}." if to else "Digest marked sent (no OC runs in window)."
            elif section == "alert_test":
                from rpa.hang_alert import send_test_alert
                to = send_test_alert()
                msg = f"Test alert sent to {to}."
            else:
                for k in AGENT_KEYS:
                    set_setting(k, form.get(k, ""))
                msg = "Agent API settings saved."
        except Exception as e:
            ok = False
            msg = f"Failed to save: {e}"

    cfg = get_agent_config()
    from mail.settings_db import get_setting, get_nerp_env, get_nerp_url, get_otp_secret
    from mail.otp import code_status, otp_secret_path, sync_otp_secret_file
    # Keep otp_secret.txt in sync so an already-saved secret is exportable.
    try:
        sync_otp_secret_file()
    except Exception:
        pass
    alert_to = get_setting("alert_emails", "")
    alert_cc = get_setting("alert_cc_emails", "")
    stuck = get_setting("stuck_minutes", "60") or "60"
    digest_on = (get_setting("digest_enabled", "1") or "1").strip() not in ("0", "false", "no", "off")
    digest_time = get_setting("digest_time", "18:00") or "18:00"
    digest_emails = get_setting("digest_emails", "")
    digest_skip = (get_setting("digest_skip_empty", "1") or "1").strip() not in ("0", "false", "no", "off")
    nerp_env = get_nerp_env()
    nerp_url = get_nerp_url()
    nerp_prod_sel = "selected" if nerp_env == "prod" else ""
    nerp_test_sel = "selected" if nerp_env == "test" else ""
    otp_status = code_status()
    has_otp = bool(get_otp_secret())
    otp_code_display = html_escape(otp_status.get("code") or "——————")
    otp_remaining = int(otp_status.get("remaining") or 0)
    otp_err = html_escape(otp_status.get("error") or "")
    otp_live = (
        f'<p class="ok">Secret saved ✓ — current code '
        f'<code id="otp-code" style="font-size:1.4em;letter-spacing:0.12em">'
        f'{otp_code_display}</code> '
        f'(<span id="otp-remaining">{otp_remaining}</span>s left)</p>'
        if has_otp and not otp_err
        else (
            f'<p class="err">{otp_err}</p>'
            if otp_err
            else '<p class="muted">No secret saved yet.</p>'
        )
    )
    rows = []
    for key in AGENT_KEYS:
        label, hint = _AGENT_LABELS[key]
        is_secret = "key" in key
        input_type = "password" if is_secret else "text"
        rows.append(f"""
        <div class="form-row">
          <label for="{key}">{label}</label>
          <input type="{input_type}" id="{key}" name="{key}"
                 value="{cfg.get(key, '') or ''}" autocomplete="off">
          <div class="muted" style="margin-top:4px">{hint}</div>
        </div>
        """)

    status = "Configured ✓" if is_agent_configured() else "Not configured yet."
    status_cls = "ok" if is_agent_configured() else "err"
    sso_user = get_sso_username()
    has_pw = bool(get_sso_password())
    # Show stored W1 fields (not NERP fallback) so the form is clear when unset.
    w1_user = get_setting("w1_username", "") or sso_user
    has_w1_pw = bool(get_setting("w1_password", ""))
    tableau_user = get_setting("tableau_username", "") or sso_user
    has_tableau_pw = bool(get_setting("tableau_password", ""))
    pop3_enabled = (get_setting("pop3_enabled", "") or "").strip().lower() in ("1", "true", "yes", "on")
    pop3_host = get_setting("pop3_host", "") or "pop3.w1.samsung.net"
    pop3_port = get_setting("pop3_port", "") or "995"
    pop3_user = get_setting("pop3_username", "")
    has_pop3_pw = bool(get_setting("pop3_password", ""))
    cdp_enabled = (get_setting("cdp_watchdog_enabled", "") or "").strip().lower() in ("1", "true", "yes", "on")
    cdp_port = get_setting("cdp_port", "") or "9333"
    cdp_chrome_path = get_setting("cdp_chrome_path", "")
    cdp_profile_dir = get_setting("cdp_profile_dir", "")
    cdp_check_seconds = get_setting("cdp_check_seconds", "") or "15"
    cdp_last_check = get_setting("cdp_watchdog_last_check", "") or "—"
    cdp_last_status = get_setting("cdp_watchdog_last_status", "") or "—"
    cdp_respawn_count = get_setting("cdp_watchdog_respawn_count", "") or "0"

    body = f"""
    <h1>Settings</h1>
    <div class="sub">W1 mail login, NERP login, MFA OTP, Agent API, hang alerts, and the Order Creation daily digest.</div>
    {_flash(msg, ok)}
    <div class="panel">
      <h2>NERP environment</h2>
      <p class="muted" style="margin-bottom:14px;line-height:1.5">
        Switch Final OC / recorded RPA between <b>test</b> (<code>nerpsr</code>) and
        <b>prod</b> (<code>nerps</code>). Active URL is rewritten into scripts at run time.
      </p>
      <form method="post">
        <input type="hidden" name="section" value="nerp_env">
        <div class="form-row">
          <label for="nerp_env">Environment</label>
          <select id="nerp_env" name="nerp_env">
            <option value="test" {nerp_test_sel}>TEST — nerpsr (safe for trials)</option>
            <option value="prod" {nerp_prod_sel}>PROD — nerps (live)</option>
          </select>
        </div>
        <p class="muted" style="margin:8px 0 14px">Current URL: <code>{nerp_url}</code></p>
        <button type="submit" class="btn-run">Save NERP environment</button>
      </form>
    </div>
    <div class="panel">
      <h2>POP3 mail (recommended)</h2>
      <p class="muted" style="margin-bottom:14px;line-height:1.5">
        Pulls mail directly over POP3S — no browser, no W1 login page, no Knox
        single-session kick. When ON, scheduled mail jobs skip Chrome entirely
        and download attachments through this connection instead. Leave the
        username blank to reuse your W1 mail login credentials below.
      </p>
      <form method="post">
        <input type="hidden" name="section" value="pop3">
        <div class="form-row">
          <label><input type="checkbox" name="pop3_enabled" {"checked" if pop3_enabled else ""}>
            Use POP3 for mail jobs (ignores W1 Chrome flow)</label>
        </div>
        <div class="grid-2">
          <div class="form-row">
            <label for="pop3_host">Server</label>
            <input type="text" id="pop3_host" name="pop3_host" value="{pop3_host}">
          </div>
          <div class="form-row">
            <label for="pop3_port">Port</label>
            <input type="number" id="pop3_port" name="pop3_port" value="{pop3_port}" min="1" max="65535">
          </div>
        </div>
        <div class="grid-2">
          <div class="form-row">
            <label for="pop3_username">Username override (optional)</label>
            <input type="text" id="pop3_username" name="pop3_username"
                   value="{pop3_user}" placeholder="leave blank to use W1 username"
                   autocomplete="username">
          </div>
          <div class="form-row">
            <label for="pop3_password">Password {"(saved ✓)" if has_pop3_pw else "(blank = use W1 password)"}</label>
            <input type="password" id="pop3_password" name="pop3_password"
                   value="" placeholder="{'••••••••' if has_pop3_pw else 'optional — overrides W1 password'}"
                   autocomplete="new-password">
          </div>
        </div>
        <button type="submit" class="btn-run">Save POP3 settings</button>
      </form>
    </div>
    <div class="panel">
      <h2>CDP Chrome watchdog</h2>
      <p class="muted" style="margin-bottom:14px;line-height:1.5">
        Keeps a user-launched Chrome with <code>--remote-debugging-port</code> running.
        Samsung session timeouts eventually close the window; the watchdog pings the port
        every few seconds and re-launches Chrome when it's gone. You still have to sign
        in once per respawn — the session itself can't be recovered.
        Leave <b>Chrome path</b> blank to auto-detect. Set <b>User-data dir</b> to keep
        a dedicated profile for this window (recommended, so it doesn't conflict with
        your everyday Chrome).
      </p>
      <p class="muted" style="margin:0 0 14px">
        Last check: <code>{cdp_last_check}</code> · Status:
        <code>{cdp_last_status}</code> · Respawns this session:
        <code>{cdp_respawn_count}</code>
      </p>
      <form method="post">
        <input type="hidden" name="section" value="cdp_watchdog">
        <div class="form-row">
          <label><input type="checkbox" name="cdp_watchdog_enabled" {"checked" if cdp_enabled else ""}>
            Keep CDP Chrome alive (re-launch when the window closes)</label>
        </div>
        <div class="grid-2">
          <div class="form-row">
            <label for="cdp_port">Debug port</label>
            <input type="number" id="cdp_port" name="cdp_port" value="{cdp_port}" min="1" max="65535">
          </div>
          <div class="form-row">
            <label for="cdp_check_seconds">Check every (seconds)</label>
            <input type="number" id="cdp_check_seconds" name="cdp_check_seconds" value="{cdp_check_seconds}" min="5" max="600">
          </div>
        </div>
        <div class="form-row">
          <label for="cdp_chrome_path">Chrome path <span class="muted">(blank = auto-detect)</span></label>
          <input type="text" id="cdp_chrome_path" name="cdp_chrome_path"
                 value="{cdp_chrome_path}"
                 placeholder="C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe">
        </div>
        <div class="form-row">
          <label for="cdp_profile_dir">User-data dir <span class="muted">(blank = Chrome default profile)</span></label>
          <input type="text" id="cdp_profile_dir" name="cdp_profile_dir"
                 value="{cdp_profile_dir}"
                 placeholder="C:\\Users\\you\\samsung-chrome-profile">
        </div>
        <button type="submit" class="btn-run">Save & start watchdog</button>
      </form>
    </div>
    <div class="panel">
      <h2>W1 mail login</h2>
      <p class="muted" style="margin-bottom:14px;line-height:1.5">
        Used only when the mail job hits the W1 login page. Separate from NERP —
        put your W1 password here. Leave password blank to keep the current one.
        W1 also reuses the Chrome profile under <code>chrome-profile/</code> —
        delete that folder if you need a fully fresh browser login.
      </p>
      <form method="post">
        <input type="hidden" name="section" value="w1">
        <div class="grid-2">
          <div class="form-row">
            <label for="w1_username">Username</label>
            <input type="text" id="w1_username" name="w1_username"
                   value="{w1_user}" autocomplete="username">
          </div>
          <div class="form-row">
            <label for="w1_password">Password {"(saved ✓)" if has_w1_pw else "(not set — falls back to NERP)"}</label>
            <input type="password" id="w1_password" name="w1_password"
                   value="" placeholder="{'••••••••' if has_w1_pw else 'Enter W1 password'}"
                   autocomplete="new-password">
          </div>
        </div>
        <button type="submit" class="btn-run">Save W1 login</button>
      </form>
    </div>
    <div class="panel">
      <h2>NERP / RPA login</h2>
      <p class="muted" style="margin-bottom:14px;line-height:1.5">
        Used when NERP or a recorded RPA script hits the User Account / Password form.
        Leave password blank to keep the current one.
      </p>
      <form method="post">
        <input type="hidden" name="section" value="sso">
        <div class="grid-2">
          <div class="form-row">
            <label for="sso_username">Username</label>
            <input type="text" id="sso_username" name="sso_username"
                   value="{sso_user}" autocomplete="username">
          </div>
          <div class="form-row">
            <label for="sso_password">Password {"(saved ✓)" if has_pw else "(not set)"}</label>
            <input type="password" id="sso_password" name="sso_password"
                   value="" placeholder="{'••••••••' if has_pw else 'Enter NERP password'}"
                   autocomplete="new-password">
          </div>
        </div>
        <button type="submit" class="btn-run">Save NERP login</button>
      </form>
    </div>
    <div class="panel">
      <h2>Tableau / d2cbi login</h2>
      <p class="muted" style="margin-bottom:14px;line-height:1.5">
        Username + password for <code>mfa-d2cbi</code> / Traffic Raw. This is
        <b>separate</b> from NERP and W1 — use the password for that site here.
        Pair with <b>MFA OTP</b> below. Used by BI jobs
        (<code>traffic_sales_raw</code>, <code>traffic_raw</code>,
        <code>traffic_mx</code>, <code>traffic_vd</code>, <code>traffic_da</code>).
      </p>
      <form method="post">
        <input type="hidden" name="section" value="tableau">
        <div class="grid-2">
          <div class="form-row">
            <label for="tableau_username">Username</label>
            <input type="text" id="tableau_username" name="tableau_username"
                   value="{tableau_user}" autocomplete="username">
          </div>
          <div class="form-row">
            <label for="tableau_password">Password {"(saved ✓)" if has_tableau_pw else "(not set)"}</label>
            <input type="password" id="tableau_password" name="tableau_password"
                   value="" placeholder="{'••••••••' if has_tableau_pw else 'Enter Tableau / d2cbi password'}"
                   autocomplete="new-password">
          </div>
        </div>
        <button type="submit" class="btn-run">Save Tableau login</button>
      </form>
    </div>
    <div class="panel">
      <h2>MFA OTP (authenticator)</h2>
      <p class="muted" style="margin-bottom:14px;line-height:1.5">
        Same secret you put into <code>otp.exe</code> / Google Authenticator.
        Paste the base32 key, an <code>otpauth://</code> URI (from a QR), or upload
        <code>otp_secret.txt</code>. Saving also writes
        <code>{html_escape(otp_secret_path())}</code> — copy that file to another
        PC and upload it there. RPA fills OTP fields via <code>RPA_OTP()</code>.
      </p>
      {otp_live}
      <form method="post" enctype="multipart/form-data" style="margin-top:12px">
        <input type="hidden" name="section" value="otp">
        <div class="form-row">
          <label for="otp_secret">Secret or otpauth:// URI</label>
          <textarea id="otp_secret" name="otp_secret" rows="3"
                    placeholder="JBSWY3DPEHPK3PXP  or  otpauth://totp/...?secret=..."
                    autocomplete="off" style="width:100%;font-family:ui-monospace,monospace"></textarea>
        </div>
        <div class="form-row">
          <label for="otp_file">Or upload otp_secret.txt</label>
          <input type="file" id="otp_file" name="otp_file" accept=".txt,text/plain,*/*">
        </div>
        <button type="submit" class="btn-run">Save MFA secret</button>
      </form>
      <form method="post" style="margin-top:12px"
            onsubmit="return confirm('Clear the saved MFA secret?');">
        <input type="hidden" name="section" value="otp_clear">
        <button type="submit">Clear MFA secret</button>
      </form>
      <script>
      (function () {{
        var codeEl = document.getElementById("otp-code");
        var remEl = document.getElementById("otp-remaining");
        if (!codeEl || !remEl) return;
        function tick() {{
          fetch("/settings/otp/code").then(function (r) {{ return r.json(); }})
            .then(function (d) {{
              if (d.code) codeEl.textContent = d.code;
              if (typeof d.remaining === "number") remEl.textContent = d.remaining;
            }}).catch(function () {{}});
        }}
        setInterval(tick, 1000);
      }})();
      </script>
    </div>
    <div class="panel">
      <h2>Agent (mail) API</h2>
      <p class="{status_cls}">{status}</p>
      <form method="post">
        <input type="hidden" name="section" value="agent">
        {''.join(rows)}
        <button type="submit" class="btn-run">Save API settings</button>
      </form>
    </div>
    <div class="panel">
      <h2>Stuck-session alerts</h2>
      <p class="muted" style="margin-bottom:14px;line-height:1.5">
        If a Live mail or RPA session is still running after this many minutes
        (overnight hang, SAP dialog, dead click), send one email with screenshots
        and logs, then close that session and clean its upload/PDF files.
        When an RPA worker fails, a short email goes out with a picture of the
        screen. Other parallel workers keep running.
        <b>To</b> and optional <b>Cc</b> are the <u>only</u> recipients — hang/fail
        alerts never go to the original W1 order sender (that address is noted
        in the email body only).
      </p>
      <form method="post">
        <input type="hidden" name="section" value="alerts">
        <div class="grid-2">
          <div class="form-row">
            <label for="alert_emails">Alert to (comma-separated)</label>
            <input type="text" id="alert_emails" name="alert_emails"
                   value="{alert_to}" placeholder="you@samsung.com">
          </div>
          <div class="form-row">
            <label for="stuck_minutes">Minutes before alert</label>
            <input type="number" id="stuck_minutes" name="stuck_minutes"
                   min="5" max="1440" value="{stuck}">
          </div>
        </div>
        <div class="form-row">
          <label for="alert_cc_emails">Alert Cc (optional — comma or semicolon separated)</label>
          <input type="text" id="alert_cc_emails" name="alert_cc_emails"
                 value="{alert_cc}" placeholder="manager@samsung.com; team@samsung.com">
        </div>
        <button type="submit" class="btn-run">Save alerts</button>
      </form>
      <form method="post" style="margin-top:12px">
        <input type="hidden" name="section" value="alert_test">
        <button type="submit">Send test alert</button>
        <span class="muted"> Needs Agent API + alert address above.</span>
      </form>
    </div>
    <div class="panel">
      <h2>Order Creation daily digest</h2>
      <p class="muted" style="margin-bottom:14px;line-height:1.5">
        Once a day, email the order-creation team what was actually created:
        sales order numbers, sold-to, sales org (7101/7104), whether the P/I
        went out, and anything that still needs a look (missing P/I, mixed
        org on the Excel, request that did not finish). Recipients default to
        <b>Alert to</b> above if the digest list is blank.
      </p>
      <form method="post">
        <input type="hidden" name="section" value="digest">
        <div class="form-row">
          <label>
            <input type="checkbox" name="digest_enabled" value="1"
                   {"checked" if digest_on else ""}>
            Send a daily Order Creation digest
          </label>
        </div>
        <div class="grid-2">
          <div class="form-row">
            <label for="digest_time">Send at (local time)</label>
            <input type="time" id="digest_time" name="digest_time"
                   value="{digest_time}">
          </div>
          <div class="form-row">
            <label for="digest_emails">Digest to (optional — defaults to Alert to)</label>
            <input type="text" id="digest_emails" name="digest_emails"
                   value="{digest_emails}" placeholder="team@samsung.com">
          </div>
        </div>
        <div class="form-row">
          <label>
            <input type="checkbox" name="digest_skip_empty" value="1"
                   {"checked" if digest_skip else ""}>
            Skip the email when no orders were created since the last digest
          </label>
        </div>
        <button type="submit" class="btn-run">Save digest</button>
      </form>
      <form method="post" style="margin-top:12px">
        <input type="hidden" name="section" value="digest_test">
        <button type="submit">Send digest now</button>
        <span class="muted"> Uses the same Agent mail path as hang alerts.</span>
      </form>
    </div>
    """
    return _shell("Settings", "settings", body)


# ── Email jobs ────────────────────────────────────────────────────────────

def _list_rpa_ids() -> list[dict]:
    try:
        from rpa.jobs_db import list_rpa_jobs
        return list_rpa_jobs()
    except Exception as e:
        import traceback
        print(f"[email_web] Failed to load RPA list: {e}")
        traceback.print_exc()
        return []


@email_bp.route("/email-jobs")
def email_jobs_page():
    jobs = list_email_jobs()
    msg = request.args.get("msg", "")
    ok = request.args.get("err", "0") != "1"

    if not jobs:
        table_html = '<p class="muted">No email jobs yet. Add one below.</p>'
    else:
        rows_html = []
        for j in jobs:
            enabled_pill = ('<span class="pill ok">on</span>'
                           if j["enabled"] else '<span class="pill">off</span>')
            last_status = j.get("last_status") or "—"
            last_status_cls = "ok" if last_status == "ok" else ("err" if last_status == "error" else "muted")
            last_when = j["last_sent_at"].strftime("%Y-%m-%d %H:%M") if j.get("last_sent_at") else "—"
            attach_note = (
                "all files" if int(j.get("attach_count") or 0) == 0
                else f"latest {j['attach_count']}"
            )
            attach_folder = _fh(j.get("attach_folder") or "") or '<span class="muted">auto (RPA folder)</span>'
            rows_html.append(f"""
            <tr>
              <td><b>{_fh(j['rpa_id'])}</b> {enabled_pill}</td>
              <td>
                <div><span class="muted">To</span> {_fh(j['to_emails'])}</div>
                <div><span class="muted">Cc</span> {_fh(j['cc_emails'] or '—')}</div>
              </td>
              <td>{_fh(j['subject'] or '—')}</td>
              <td>{attach_folder}<br>
                  <span class="muted">{attach_note}</span></td>
              <td><span class="{last_status_cls}">{_fh(last_status)}</span><br>
                  <span class="muted">{last_when}</span></td>
              <td>
                <form method="post" action="/email-jobs/{_fh(j['rpa_id'])}/send-now" style="display:inline">
                  <button type="submit" class="btn-run btn-sm">Send now</button>
                </form>
                <a href="/email-jobs/{_fh(j['rpa_id'])}/edit"><button class="btn-sm">Edit</button></a>
                <form method="post" action="/email-jobs/{_fh(j['rpa_id'])}/delete" style="display:inline"
                      onsubmit="return confirm('Delete email job for {_fh(j['rpa_id'])}?');">
                  <button type="submit" class="btn-danger btn-sm">Delete</button>
                </form>
              </td>
            </tr>
            """)
        table_html = f"""
        <table>
          <thead><tr>
            <th>RPA</th><th>Recipients</th><th>Subject</th>
            <th>Attach folder</th><th>Last send</th><th></th>
          </tr></thead>
          <tbody>{''.join(rows_html)}</tbody>
        </table>
        """

    warn = ""
    if not is_agent_configured():
        warn = _flash(
            'Agent API is not configured. <a href="/settings" style="color:inherit;text-decoration:underline">Open Settings</a> to set credentials.',
            ok=False,
        )

    body = f"""
    <h1>Email jobs</h1>
    <div class="sub">Send an email with attachments — manually, or from any RPA script via
      <code>send_for_rpa("rpa_id")</code>. Subject and body support tokens such as
      <code>{{original_file}}</code> so each send names the Excel that produced it.</div>
    {warn}
    {_flash(msg, ok)}
    <div class="panel">
      <h2>Configured jobs</h2>
      {table_html}
      <div style="margin-top:14px">
        <a href="/email-jobs/new"><button class="btn-run">+ New email job</button></a>
      </div>
    </div>
    """
    return _shell("Email Jobs", "email", body)


def _fh(value) -> str:
    """Escape user text for HTML attributes / table cells."""
    return html_escape(str(value or ""), quote=True)


def _rpa_selector(selected: str = "") -> str:
    rpa_jobs = _list_rpa_ids()
    if not rpa_jobs:
        return (
            '<select name="rpa_id" required disabled>'
            '<option value="">No RPA jobs configured — create one on the RPA Tools page first</option>'
            '</select>'
        )
    opts = ['<option value="">-- select an RPA --</option>']
    for r in rpa_jobs:
        rid = r.get("rpa_id", "")
        sel = " selected" if rid == selected else ""
        opts.append(f'<option value="{_fh(rid)}"{sel}>{_fh(rid)} — {_fh(r.get("name", ""))}</option>')
    return f'<select name="rpa_id" required>{"".join(opts)}</select>'


_PLACEHOLDER_CHIPS = [
    ("{original_file}", "Inbound Excel filename"),
    ("{original_stem}", "Excel name without extension"),
    ("{mail_subject}", "Original inbound email subject"),
    ("{mail_from}", "Original sender address (if captured)"),
    ("{file}", "First attached PDF"),
    ("{files}", "All attached PDF names"),
    ("{file_list}", "Attached PDFs, one per line"),
    ("{file_count}", "Number of attachments"),
    ("{rpa_name}", "RPA job name"),
    ("{mail_job_name}", "Linked mail job name"),
    ("{date}", "Send date YYYY-MM-DD"),
    ("{time}", "Send time HH:MM"),
    ("{datetime}", "Send timestamp"),
]


def _placeholder_help() -> str:
    chips = "".join(
        f'<button type="button" class="token" data-token="{html_escape(token, quote=True)}" '
        f'title="{html_escape(hint, quote=True)}">{html_escape(token)}</button>'
        for token, hint in _PLACEHOLDER_CHIPS
    )
    return f"""
    <div class="token-help">
      <div class="muted" style="margin-bottom:8px;line-height:1.5">
        Click a token to insert it into the subject or body. At send time it is
        replaced with the real value for that run — so recipients can match the
        email to the original Excel / inbound mail.
      </div>
      <div class="tokens">{chips}</div>
      <div class="muted" style="margin-top:8px">
        Example subject: <code>P/I — {{original_file}}</code>
        &nbsp;·&nbsp; Example body: <code>Please find the print for {{original_file}}.
        Attached: {{file_list}}</code>
      </div>
    </div>
    <script>
    (function() {{
      var last = null;
      document.querySelectorAll('input[name=subject], textarea[name=body]').forEach(function(el) {{
        el.addEventListener('focus', function() {{ last = el; }});
      }});
      document.querySelectorAll('[data-token]').forEach(function(btn) {{
        btn.addEventListener('click', function() {{
          var t = btn.getAttribute('data-token');
          var el = last || document.querySelector('input[name=subject]');
          if (!el) return;
          var start = el.selectionStart, end = el.selectionEnd, v = el.value;
          el.value = v.slice(0, start) + t + v.slice(end);
          el.focus();
          var pos = start + t.length;
          try {{ el.setSelectionRange(pos, pos); }} catch (e) {{}}
        }});
      }});
    }})();
    </script>
    """


def _render_form(job=None, is_edit=False) -> str:
    j = job or {}
    rpa_id = j.get("rpa_id", "")
    rpa_input = (f'<input type="text" name="rpa_id" value="{_fh(rpa_id)}" readonly>'
                 if is_edit else _rpa_selector(rpa_id))
    checked = "checked" if j.get("enabled", True) else ""
    return f"""
    <div class="form-row">
      <label>Linked RPA job</label>
      {rpa_input}
    </div>
    <div class="grid-2">
      <div class="form-row">
        <label>To (comma or semicolon separated)</label>
        <input type="text" name="to_emails" value="{_fh(j.get('to_emails', ''))}" required
               placeholder="alice@samsung.com, bob@samsung.com">
        <p class="muted" style="margin-top:6px">If W1 From was captured, the P/I goes to that sender. This list is the fallback.</p>
      </div>
      <div class="form-row">
        <label>Cc (optional — same separators)</label>
        <input type="text" name="cc_emails" value="{_fh(j.get('cc_emails', ''))}"
               placeholder="manager@samsung.com; team@samsung.com">
      </div>
    </div>
    <div class="form-row">
      <label>Subject — use {{tokens}} for per-file details</label>
      <input type="text" name="subject" value="{_fh(j.get('subject', ''))}"
             placeholder="P/I — {{original_file}}">
    </div>
    <div class="form-row">
      <label>Body (plain text or HTML — detected automatically)</label>
      <textarea name="body" placeholder="Please find the P/I for {{original_file}}.

Attached:
{{file_list}}">{_fh(j.get('body', ''))}</textarea>
      {_placeholder_help()}
    </div>
    <div class="grid-2">
      <div class="form-row">
        <label>Attach folder (blank = auto-pick from RPA download folder)</label>
        <input type="text" name="attach_folder" value="{_fh(j.get('attach_folder', ''))}"
               placeholder="C:/Users/you/Desktop/Reports">
      </div>
      <div class="form-row">
        <label>How many latest files to attach (0 = all files in folder)</label>
        <input type="number" name="attach_count" min="0" value="{int(j.get('attach_count') or 0)}">
      </div>
    </div>
    <div class="form-row">
      <label><input type="checkbox" name="enabled" {checked}> Enabled</label>
    </div>
    """


@email_bp.route("/email-jobs/new", methods=["GET", "POST"])
def email_job_new():
    msg = ""
    ok = True
    form = {}
    if request.method == "POST":
        try:
            form = request.form.to_dict()
            upsert_email_job(
                rpa_id=form.get("rpa_id", "").strip(),
                to_emails=form.get("to_emails", ""),
                cc_emails=form.get("cc_emails", ""),
                subject=form.get("subject", ""),
                body=form.get("body", ""),
                attach_folder=form.get("attach_folder", ""),
                attach_count=int(form.get("attach_count") if form.get("attach_count") not in (None, "") else 0),
                enabled=("enabled" in form),
            )
            return redirect(url_for("email_bp.email_jobs_page",
                                    msg=f"Saved email job for {form.get('rpa_id')}"))
        except Exception as e:
            ok = False
            msg = f"Failed to save: {e}"

    body = f"""
    <h1>New email job</h1>
    <div class="sub">Link a recipient list + template to an RPA. Use tokens like
      <code>{{original_file}}</code> in the subject/body so each send names the Excel
      that produced it. Trigger via the dashboard or
      <code>from mail.sender import send_for_rpa</code>.</div>
    {_flash(msg, ok)}
    <div class="panel">
      <form method="post">
        {_render_form(form)}
        <button type="submit" class="btn-run">Save</button>
        <a href="/email-jobs"><button type="button">Cancel</button></a>
      </form>
    </div>
    """
    return _shell("New email job", "email", body)


@email_bp.route("/email-jobs/<rpa_id>/edit", methods=["GET", "POST"])
def email_job_edit(rpa_id):
    job = get_email_job_for_rpa(rpa_id)
    if not job:
        return redirect(url_for("email_bp.email_jobs_page",
                                msg=f"No email job for {rpa_id}", err="1"))
    msg = ""
    ok = True
    if request.method == "POST":
        try:
            form = request.form
            upsert_email_job(
                rpa_id=rpa_id,
                to_emails=form.get("to_emails", ""),
                cc_emails=form.get("cc_emails", ""),
                subject=form.get("subject", ""),
                body=form.get("body", ""),
                attach_folder=form.get("attach_folder", ""),
                attach_count=int(form.get("attach_count") if form.get("attach_count") not in (None, "") else 0),
                enabled=("enabled" in form),
            )
            return redirect(url_for("email_bp.email_jobs_page",
                                    msg=f"Updated {rpa_id}"))
        except Exception as e:
            ok = False
            msg = f"Failed to save: {e}"
            job = {**job, **request.form.to_dict()}

    body = f"""
    <h1>Edit email job — <code>{rpa_id}</code></h1>
    {_flash(msg, ok)}
    <div class="panel">
      <form method="post">
        {_render_form(job, is_edit=True)}
        <button type="submit" class="btn-run">Save</button>
        <a href="/email-jobs"><button type="button">Cancel</button></a>
      </form>
    </div>
    """
    return _shell("Edit email job", "email", body)


@email_bp.route("/email-jobs/<rpa_id>/send-now", methods=["POST"])
def email_job_send_now(rpa_id):
    from pipeline_progress import (
        begin_step, finish_run, finish_step, skip_step, start_run,
    )

    start_run(
        "email",
        rpa_id,
        f"Email · {rpa_id}",
        [
            ("email", "Send email"),
            ("cleanup", "Clean up files"),
        ],
    )
    begin_step("email", f"Sending for {rpa_id}")
    try:
        result = send_for_rpa(rpa_id)
        mark_send_finished(rpa_id, "ok", "Sent via dashboard.")
        cleaned = (result or {}).get("cleaned_files") or []
        finish_step("email", "ok", f"Sent for {rpa_id}")
        finish_step(
            "cleanup", "ok",
            f"Removed {len(cleaned)} file(s)" if cleaned else "Folder already empty",
        )
        finish_run("ok")
        extra = f" · cleaned {len(cleaned)} file(s)" if cleaned else ""
        return redirect(url_for("email_bp.email_jobs_page",
                                msg=f"Sent email for {rpa_id}{extra}"))
    except SendError as e:
        mark_send_finished(rpa_id, "error", str(e))
        finish_step("email", "error", str(e))
        skip_step("cleanup", "Skipped — send failed")
        finish_run("error", str(e))
        return redirect(url_for("email_bp.email_jobs_page",
                                msg=f"Send failed for {rpa_id}: {e}", err="1"))
    except Exception as e:
        mark_send_finished(rpa_id, "error", str(e))
        finish_step("email", "error", str(e))
        skip_step("cleanup", "Skipped — send failed")
        finish_run("error", str(e))
        return redirect(url_for("email_bp.email_jobs_page",
                                msg=f"Unexpected error for {rpa_id}: {e}", err="1"))


@email_bp.route("/email-jobs/<rpa_id>/delete", methods=["POST"])
def email_job_delete(rpa_id):
    delete_email_job(rpa_id)
    return redirect(url_for("email_bp.email_jobs_page",
                            msg=f"Deleted email job for {rpa_id}"))
