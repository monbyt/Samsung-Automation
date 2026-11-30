"""
Tableau Traffic Raw download (d2cbi).

Credentials come from Settings (NERP/RPA login + MFA OTP). Never hardcode
passwords or one-time codes here — Run injects RPA_USERNAME / RPA_PASSWORD /
RPA_OTP() at fill time.

Clones (traffic_sales_raw, traffic_mx, …) reuse this file; only TRAFFIC_VIEW /
start_url is rewritten per job.
"""
import re
from datetime import datetime, timedelta

from playwright.sync_api import Playwright, sync_playwright

TRAFFIC_VIEW = (
    "https://d2cbi.sec.samsung.net/#/views/03_ALLDIV/03-7_TrafficRaw"
    "?:embed=n&:iid=1&:origin=card_share_link"
)


def _goto(page, url: str, attempts: int = 4) -> None:
    """Navigate with soft wait + retries — d2cbi often hits ERR_CONNECTION_RESET."""
    last = None
    for i in range(1, attempts + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=120_000)
            return
        except Exception as exc:
            last = exc
            msg = str(exc)
            transient = any(
                h in msg
                for h in (
                    "ERR_CONNECTION_RESET",
                    "ERR_CONNECTION_CLOSED",
                    "ERR_CONNECTION_ABORTED",
                    "ERR_NETWORK_CHANGED",
                    "ERR_TIMED_OUT",
                    "ERR_EMPTY_RESPONSE",
                    "net::ERR_",
                    "Timeout",
                    "Target closed",
                    "has been closed",
                )
            )
            closed = any(
                h in msg
                for h in ("Target closed", "has been closed", "Browser closed")
            )
            if closed or not transient or i >= attempts:
                raise
            wait_ms = min(8000, 1500 * i)
            print(f"[RPA] goto failed {i}/{attempts}: {exc} — retry in {wait_ms}ms", flush=True)
            try:
                page.wait_for_timeout(wait_ms)
            except Exception:
                raise last
    if last:
        raise last


def _login_if_needed(page) -> None:
    """Fill Tableau SSO when the login form is present; skip if already signed in."""
    user = page.get_by_role("textbox", name="Username")
    try:
        user.wait_for(state="visible", timeout=15_000)
    except Exception:
        print("[RPA] No login form — already authenticated (or view loaded)", flush=True)
        return

    pw = page.get_by_role("textbox", name="Password")
    pw.wait_for(state="visible", timeout=30_000)

    if not (RPA_USERNAME or "").strip() or not (RPA_PASSWORD or "").strip():
        raise RuntimeError(
            "RPA username/password empty — set them under "
            "Settings → Tableau / d2cbi login before Run."
        )

    user.click()
    user.fill("")
    user.fill(RPA_USERNAME)
    # Do not press Enter here — wait until password is in.
    page.wait_for_timeout(300)

    pw.click()
    pw.fill("")
    pw.fill(RPA_PASSWORD)
    page.wait_for_timeout(300)

    # Confirm the password box actually has text before submitting.
    pw_len = pw.evaluate("el => (el.value || '').length")
    print(f"[RPA] Login fields ready — user={len(RPA_USERNAME)} chars, password={pw_len} chars")
    if not pw_len:
        raise RuntimeError("Password field is still empty — not clicking Sign In")

    page.get_by_role("button", name="Sign In").click()

    # Fresh TOTP from Settings → MFA OTP (same secret as Google Auth).
    otp = page.get_by_role("textbox", name="One-time code")
    otp.wait_for(state="visible", timeout=60_000)
    otp.fill(RPA_OTP())
    page.get_by_role("button", name="Sign In").click()

    page.wait_for_url(re.compile(r"d2cbi\.sec\.samsung\.net"), timeout=120_000)


def _viz(page):
    frame = page.locator('iframe[title="Data Visualization"]')
    frame.wait_for(state="attached", timeout=120_000)
    return frame.content_frame


def _fmt_tableau_date(d: datetime) -> str:
    """Tableau Global BI date inputs use M/D/YYYY (no leading zeros)."""
    return f"{d.month}/{d.day}/{d.year}"


def _first_visible(locator):
    """Return the first visible match (MX/VD/DA sometimes duplicate filter widgets)."""
    n = locator.count()
    if n == 0:
        return None
    for i in range(n):
        el = locator.nth(i)
        try:
            if el.is_visible():
                return el
        except Exception:
            continue
    return locator.first


def _date_box(viz, field_name: str):
    """Locate From/To — role name first, then looser label match."""
    exact = viz.get_by_role("textbox", name=re.compile(rf"^{re.escape(field_name)}$", re.I))
    box = _first_visible(exact)
    if box is not None:
        return box
    loose = viz.get_by_role("textbox", name=re.compile(re.escape(field_name), re.I))
    box = _first_visible(loose)
    if box is not None:
        return box
    # Some sheets expose the control without an accessible name — near the label.
    labeled = viz.locator(
        f'xpath=//*[normalize-space()="{field_name}"]'
        f'/following::input[1] | //*[normalize-space()="{field_name}"]/..//input'
    )
    box = _first_visible(labeled)
    if box is not None:
        return box
    raise RuntimeError(
        f"Could not find date field {field_name!r} in the viz "
        "(MX/VD/DA filters may still be loading)."
    )


def _log_textbox_names(viz) -> None:
    """Debug aid — MX/VD/DA filter chrome differs from ALLDIV."""
    try:
        names = viz.locator('input[type="text"], [role="textbox"]').evaluate_all(
            """els => els.map(el => ({
                name: el.getAttribute('aria-label')
                    || el.getAttribute('name')
                    || el.getAttribute('title')
                    || el.getAttribute('placeholder')
                    || '',
                value: (el.value || '').slice(0, 40),
                visible: !!(el.offsetParent || el.getClientRects().length)
            }))"""
        )
        print(f"[RPA] Viz textboxes: {names!r}", flush=True)
    except Exception as exc:
        print(f"[RPA] Could not list textboxes: {exc}", flush=True)


def _click_apply_if_present(viz, page) -> None:
    """Some sheets keep the new range until Apply/OK is pressed."""
    for name in ("Apply", "OK", "Done"):
        btn = viz.get_by_role("button", name=re.compile(rf"^{name}$", re.I))
        try:
            target = _first_visible(btn)
            if target is None:
                continue
            target.click(timeout=5_000)
            print(f"[RPA] Clicked filter button {name!r}", flush=True)
            page.wait_for_timeout(500)
            return
        except Exception:
            continue


def _set_one_date(viz, page, field_name: str, when: datetime) -> None:
    """Double-click From/To to edit, type M/D/YYYY with the keyboard, Enter."""
    value = _fmt_tableau_date(when)
    box = _date_box(viz, field_name)
    box.wait_for(state="visible", timeout=120_000)
    try:
        box.scroll_into_view_if_needed(timeout=10_000)
    except Exception:
        pass
    # Tableau needs a double-click before the field becomes editable.
    # .fill() is flaky on these widgets — Ctrl+A + keyboard type is reliable.
    box.click(timeout=30_000)
    page.wait_for_timeout(200)
    box.dblclick(timeout=30_000)
    page.wait_for_timeout(350)
    page.keyboard.press("Control+A")
    page.wait_for_timeout(100)
    page.keyboard.press("Backspace")
    page.keyboard.type(value, delay=40)
    page.keyboard.press("Enter")
    page.wait_for_timeout(300)
    page.keyboard.press("Tab")
    page.wait_for_timeout(400)

    try:
        current = (box.input_value() or "").strip()
    except Exception:
        current = ""
    expect = f"{when.month}/{when.day}/"
    if expect not in current.replace(" ", ""):
        # Last resort: set the DOM value and fire input/change (MX/VD/DA).
        print(
            f"[RPA] {field_name} still {current!r} after type — forcing DOM value",
            flush=True,
        )
        try:
            box.evaluate(
                """(el, v) => {
                    el.focus();
                    el.value = v;
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                    el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
                    el.dispatchEvent(new KeyboardEvent('keyup', { key: 'Enter', bubbles: true }));
                }""",
                value,
            )
            page.keyboard.press("Enter")
            page.wait_for_timeout(400)
            current = (box.input_value() or "").strip()
        except Exception as exc:
            print(f"[RPA] DOM force failed for {field_name}: {exc}", flush=True)
    print(f"[RPA] {field_name} → typed {value!r} (field now {current!r})", flush=True)


def _set_date_range_yesterday_to_today(page) -> None:
    """Global BI date pickers: From = yesterday, To = today (local date)."""
    # MX / VD / DA paint filters later than ALLDIV — wait for the viz + To field.
    page.locator('iframe[title="Data Visualization"]').wait_for(
        state="attached", timeout=120_000
    )
    print("[RPA] Waiting for viz filters to render…", flush=True)
    page.wait_for_timeout(5_000)
    viz = _viz(page)
    _log_textbox_names(viz)
    # Poll until To appears (up to ~60s) so we don't race the sheet.
    deadline = datetime.now().timestamp() + 60
    last_err = None
    while datetime.now().timestamp() < deadline:
        try:
            _date_box(viz, "To").wait_for(state="visible", timeout=3_000)
            break
        except Exception as exc:
            last_err = exc
            page.wait_for_timeout(1_500)
            viz = _viz(page)
    else:
        _log_textbox_names(viz)
        raise RuntimeError(f"Date filters never appeared: {last_err}")

    today = datetime.now()
    yesterday = today - timedelta(days=1)
    print(
        f"[RPA] Setting date range From {_fmt_tableau_date(yesterday)} "
        f"→ To {_fmt_tableau_date(today)}",
        flush=True,
    )
    # Same order as your codegen: To first, then From.
    _set_one_date(viz, page, "To", today)
    _set_one_date(viz, page, "From", yesterday)
    _click_apply_if_present(viz, page)
    # Give Tableau time to re-query after the date filter changes.
    print("[RPA] Waiting for viz to refresh after date change…", flush=True)
    page.wait_for_timeout(8_000)


def _download_crosstab_csv(page) -> None:
    viz = _viz(page)
    download_btn = viz.get_by_role("button", name="Download")
    download_btn.wait_for(state="visible", timeout=120_000)
    # Extra beat so the toolbar is ready (not mid-refresh) before opening the menu.
    page.wait_for_timeout(2_000)
    download_btn.click()
    page.wait_for_timeout(500)
    viz.get_by_text("Crosstab").click()
    viz.locator("label").filter(has_text="CSV").click()
    with page.expect_download(timeout=180_000) as download_info:
        viz.get_by_label("Download Crosstab").get_by_role(
            "button", name="Download"
        ).click()
    download = download_info.value
    print(f"[RPA] Downloaded: {download.suggested_filename}", flush=True)


def run(playwright: Playwright) -> None:
    browser = playwright.chromium.launch(channel="chrome", headless=False)
    context = browser.new_context()
    page = context.new_page()

    # Start at the Tableau view — SSO/MFA redirects here when needed.
    # Do NOT use a one-time mfa-d2cbi .../auth?state=... URL from codegen.
    _goto(page, TRAFFIC_VIEW)
    _login_if_needed(page)
    _goto(page, TRAFFIC_VIEW)
    _set_date_range_yesterday_to_today(page)
    _download_crosstab_csv(page)

    context.close()
    browser.close()


with sync_playwright() as playwright:
    run(playwright)
