"""
W1 mail reader — navigate mailboxes, click unread emails, download attachments.

Find subject rows with the original Playwright locator, then click only
rows that are unread (bold / unread class). Read mail is skipped.
"""
import json
import os
import re
import time
from datetime import datetime

os.environ.setdefault("NO_PROXY", "*")
os.environ.setdefault("no_proxy", "*")

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

import config

MAIL_IFRAME = 'iframe[title="Mail"]'
MAX_MAILS_PER_TICK = 20
# W1 only renders visible rows. Scan a few screens, not the whole mailbox.
MAX_LIST_SCROLLS = 5
# Subject column. Codegen and live logs click this cell to open a message.
# Do not use frame-wide get_by_text: a mailbox button named like the subject
# (e.g. "Recon File") is bold when selected and gets clicked instead of the mail.
_SUBJECT_CELL = ".inner-cell.col03-01"
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def _configure_downloads(profile_dir, download_dir):
    default_dir = os.path.join(profile_dir, "Default")
    os.makedirs(default_dir, exist_ok=True)
    prefs_path = os.path.join(default_dir, "Preferences")

    prefs = {}
    if os.path.exists(prefs_path):
        try:
            with open(prefs_path, "r", encoding="utf-8") as f:
                prefs = json.load(f)
        except Exception:
            prefs = {}

    prefs.setdefault("download", {})
    prefs["download"]["prompt_for_download"] = False
    prefs["download"]["default_directory"] = download_dir
    prefs["download"]["directory_upgrade"] = True

    with open(prefs_path, "w", encoding="utf-8") as f:
        json.dump(prefs, f)


def _set_cdp_download(page, download_dir):
    try:
        cdp = page.context.new_cdp_session(page)
        cdp.send("Browser.setDownloadBehavior", {
            "behavior": "allow",
            "downloadPath": download_dir,
            "eventsEnabled": True,
        })
    except Exception:
        pass


def _click_ok_popups(page):
    for _ in range(4):
        try:
            page.get_by_role("button", name="OK", exact=True).first.click(timeout=1_000)
        except PlaywrightTimeout:
            break


def _mail(page):
    return page.locator(MAIL_IFRAME).content_frame


def _has_expired_session(page) -> bool:
    """W1 / SSO 'User session expired' / 'Expired session' dialog or page text."""
    try:
        body = (page.locator("body").inner_text(timeout=1_500) or "").lower()
    except Exception:
        body = ""
    if "session expired" in body or (
        "user session" in body and "expir" in body
    ):
        return True
    try:
        if page.get_by_text(re.compile(r"session\s+expired", re.I)).count() > 0:
            return True
    except Exception:
        pass
    return False


def _mail_button_visible(page) -> bool:
    try:
        mail = page.get_by_role("button", name="Mail", exact=True)
        return mail.count() > 0 and mail.first.is_visible()
    except Exception:
        return False


def _maybe_sso_login(page):
    """If W1 shows a login form, fill W1 credentials from Settings (not NERP).

    Two login forms exist in the wild:
      - W1 SSO form: textboxes named "User Account" / "Password".
      - Knox portal form: textboxes named "ID input" / "PW input" (the
        placeholders — the inputs have no label).
    Try each in turn so the auto-fill works on either.
    """
    try:
        user_box = page.get_by_role("textbox", name="User Account")
        if user_box.count() == 0:
            user_box = page.get_by_role("textbox", name="ID input")
        if user_box.count() == 0:
            return False
        from mail.settings_db import get_w1_password, get_w1_username
        username = get_w1_username() or config.NERP_USERNAME
        password = get_w1_password() or config.NERP_PASSWORD
        if not username or not password:
            print(
                "  W1 login form detected but username/password not set. "
                "Open dashboard → Settings → W1 mail login (not Mail Jobs)."
            )
            return False
        print(f"  W1 login as {username}…")
        user_box.first.click(timeout=3_000)
        user_box.first.fill(username)
        pw = page.get_by_role("textbox", name="Password")
        if pw.count() == 0:
            pw = page.get_by_role("textbox", name="PW input")
        if pw.count() == 0:
            pw = page.locator('#password, input[type="password"]')
        pw.first.click(timeout=3_000)
        pw.first.fill(password)
        pw.first.press("Enter")
        page.wait_for_timeout(2_000)
        _click_ok_popups(page)
        return True
    except Exception as e:
        print(f"  SSO auto-login skipped: {e}")
        return False


def _recover_expired_session(page) -> None:
    """Acknowledge expired-session UI, then sign in again via Settings credentials."""
    print("  W1 session expired — signing in again…")
    _click_ok_popups(page)
    time.sleep(0.5)
    if _mail_button_visible(page):
        return
    if _on_broken_w1_login(page) or not _w1_shell_visible(page):
        page.goto(config.W1_URL)
        _wait_for_w1_shell(page)
    _click_ok_popups(page)
    if not _maybe_sso_login(page):
        # Wait briefly for manual login in the headed Chrome window.
        deadline = time.time() + 90
        print("  Waiting up to 90s for W1 login (Mail button)…")
        while time.time() < deadline:
            if _mail_button_visible(page):
                return
            _click_ok_popups(page)
            _maybe_sso_login(page)
            page.wait_for_timeout(500)
    _wait_for_w1_shell(page, timeout_s=12)


def _on_broken_w1_login(page) -> bool:
    # Bounced to loginapp or abnormal-logout from the bare host means the
    # session died — the recovery path must re-auth, not treat it as the shell.
    url = (page.url or "").lower()
    return "abnormal-logout" in url or "loginapp" in url


def _w1_shell_visible(page) -> bool:
    """Mail button (already in) or any known login form (W1 SSO or Knox)."""
    if _mail_button_visible(page):
        return True
    try:
        user = page.get_by_role("textbox", name="User Account")
        if user.count() > 0 and user.first.is_visible():
            return True
    except Exception:
        pass
    try:
        knox = page.get_by_role("textbox", name="ID input")
        if knox.count() > 0 and knox.first.is_visible():
            return True
    except Exception:
        pass
    return False


def _wait_for_w1_shell(page, timeout_s: float = 8) -> bool:
    """First navigation often stops on a dead login URL. A reload then loads W1."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if _has_expired_session(page):
            return False
        if _on_broken_w1_login(page):
            return False
        if _w1_shell_visible(page):
            return True
        page.wait_for_timeout(400)
    return _w1_shell_visible(page)


def _goto_w1(page):
    # Bare host — same as when mail jobs worked. Portal home can force expired session.
    page.goto(config.W1_URL)
    if _has_expired_session(page) or _on_broken_w1_login(page):
        _recover_expired_session(page)
    if not _wait_for_w1_shell(page):
        print(f"  W1 did not load on first open ({page.url}) — reloading…")
        try:
            page.reload()
        except Exception as e:
            print(f"  W1 reload failed ({e}); opening {config.W1_URL} again…")
            page.goto(config.W1_URL)
        if _has_expired_session(page) or _on_broken_w1_login(page):
            _recover_expired_session(page)
        if not _wait_for_w1_shell(page):
            raise RuntimeError(
                f"W1 still did not load after refresh ({page.url})"
            )
    if _has_expired_session(page):
        _recover_expired_session(page)
    else:
        _click_ok_popups(page)
        _maybe_sso_login(page)


def _reload_mail_app(page):
    """Refresh W1 and open Mail again. Call this when a control never appears."""
    print("  Component did not open — refreshing…")
    try:
        page.reload()
    except Exception as e:
        print(f"  Reload failed ({e}); opening {config.W1_URL} again…")
        page.goto(config.W1_URL)
    if _has_expired_session(page) or _on_broken_w1_login(page):
        _recover_expired_session(page)
    if not _wait_for_w1_shell(page):
        print(f"  W1 still not up after refresh ({page.url}) — opening again…")
        page.goto(config.W1_URL)
        if _has_expired_session(page) or _on_broken_w1_login(page):
            _recover_expired_session(page)
        if not _wait_for_w1_shell(page):
            raise RuntimeError(
                f"W1 still did not load after refresh ({page.url})"
            )
    _click_ok_popups(page)
    _maybe_sso_login(page)
    page.get_by_role("button", name="Mail", exact=True).click(timeout=8_000)
    page.locator(MAIL_IFRAME).wait_for(state="visible", timeout=10_000)
    time.sleep(0.8)


def _open_mail(page):
    _goto_w1(page)
    try:
        page.get_by_role("button", name="Mail", exact=True).click(timeout=8_000)
        page.locator(MAIL_IFRAME).wait_for(state="visible", timeout=10_000)
    except Exception as e:
        print(f"  Mail did not open ({e})")
        if _has_expired_session(page) or _on_broken_w1_login(page):
            _recover_expired_session(page)
        _reload_mail_app(page)


def _subject_pattern(subject: str):
    """Case-insensitive substring match against the W1 subject line.

    The mail-job field is the text to find inside the title, not an exact
    title and not a regex. 'Order Creation' matches 'FW: Order Creation — AE'.
    """
    text = (subject or "").strip()
    if not text:
        return re.compile(r"(?!)")
    return re.compile(re.escape(text), re.IGNORECASE)


def _download_attachment(page, mail, download_dir):
    """Click Download → handle Save As dialog if it appears → locate file."""
    from win_save_as import dismiss_save_as_dialog, snapshot_folder, wait_for_new_file

    before = snapshot_folder(download_dir)
    started = time.time()

    print("  Clicking Download...")
    mail.get_by_role("button", name="Download").first.click(timeout=10_000)
    time.sleep(1.5)

    print(f"  Handling Save As dialog → {download_dir}")
    dismiss_save_as_dialog(timeout=20, directory=download_dir)

    try:
        mail.get_by_role("button", name="OK").first.click(timeout=3_000)
    except Exception:
        pass

    save_path = wait_for_new_file(
        download_dir, timeout=20, before=before, started_ts=started,
    )
    return save_path


def _open_mailbox(mail, mailbox):
    """Navigate to the given mailbox inside the mail iframe.

    After a mail is opened, W1 adds a tab whose aria-label is the mailbox name,
    so get_by_role("button", name=mailbox) can match both the sidebar and the tab.
    Prefer the sidebar entry (exclude tab-links).
    """
    candidates = mail.get_by_role("button", name=mailbox, exact=True)
    count = candidates.count()
    target = None
    for i in range(count):
        btn = candidates.nth(i)
        cls = (btn.get_attribute("class") or "").lower()
        if "tab-link" in cls:
            continue
        target = btn
        break
    if target is None:
        target = candidates.first
    target.click(timeout=8_000)
    time.sleep(1.5)


def _apply_unread_filter(mail) -> None:
    """Open the mailbox Filter popover and select Unread (W1 codegen)."""
    mail.get_by_role("button", name="Filter").click(timeout=8_000)
    time.sleep(0.4)
    popover = mail.locator("#FilterPopover")
    popover.wait_for(state="visible", timeout=4_000)
    popover.get_by_role("button", name="Unread").click(timeout=8_000)
    time.sleep(1.0)
    print("  Filter → Unread applied")


def _prepare_mailbox(page, mailbox: str) -> None:
    """Open the mailbox and Unread filter. Refresh once if those controls do not appear."""
    last = None
    for attempt in range(2):
        try:
            page.locator(MAIL_IFRAME).wait_for(state="visible", timeout=8_000)
            mail = _mail(page)
            _open_mailbox(mail, mailbox)
            _apply_unread_filter(mail)
            return
        except Exception as e:
            last = e
            if attempt == 0:
                print(f"  Mailbox {mailbox!r} did not open ({e})")
                _reload_mail_app(page)
                continue
    raise RuntimeError(f"Mailbox {mailbox!r} did not open: {last}") from last


_IS_UNREAD_JS = """
(el) => {
  const nodes = [el, ...el.querySelectorAll('a, span, div, b, strong, td, li')];
  let fw = '';
  let cls = (el.className || '').toString().slice(0, 80);
  for (const n of nodes) {
    const c = (n.className || '').toString().toLowerCase();
    if (/\\bunread\\b|\\bnot-read\\b|\\bis-unread\\b|\\bmail-unread\\b/.test(c)) {
      return { unread: true, fw: getComputedStyle(n).fontWeight, cls };
    }
    const w = getComputedStyle(n).fontWeight;
    if (!fw) fw = w;
    if (w === 'bold' || w === 'bolder' || parseInt(w, 10) >= 600) {
      return { unread: true, fw: w, cls };
    }
  }
  return { unread: false, fw, cls };
}
"""


def _click_unread_email_text(mail, subject: str) -> bool:
    """Original click: first unread text match. Used by Order Creation."""
    pattern = _subject_pattern(subject)
    rows = mail.get_by_text(pattern)
    n = rows.count()
    print(f"  Subject rows containing {subject!r}: {n}")
    if n == 0:
        rows = mail.locator("div").filter(has_text=pattern)
        n = rows.count()
        print(f"  div rows containing {subject!r}: {n}")

    limit = min(n, MAX_MAILS_PER_TICK)
    for i in range(limit):
        row = rows.nth(i)
        try:
            info = row.evaluate(_IS_UNREAD_JS)
        except Exception as e:
            print(f"    [{i}] unread check failed: {e}")
            continue
        if not isinstance(info, dict):
            info = {"unread": bool(info)}
        flag = "UNREAD" if info.get("unread") else "read"
        print(
            f"    [{i}] [{flag}] fw={info.get('fw')!r} cls={info.get('cls')!r}"
        )
        if not info.get("unread"):
            continue
        row.scroll_into_view_if_needed()
        row.click(timeout=10_000)
        print(f"  Clicked unread email containing {subject!r}")
        return True

    print("  No unread email whose subject contains that text.")
    return False


def _subject_is_inside_mailbox(mailbox: str, subject: str) -> bool:
    """True when the folder button itself contains the subject search text."""
    box = (mailbox or "").strip().lower()
    sub = (subject or "").strip().lower()
    return bool(box and sub and sub in box)


# Bold/unread is often on the row or the subject cell, not on the text node.
_ROW_UNREAD_JS = """
(el) => {
  const row = el.closest('.tbl-row') || el;
  const cell = row.querySelector('.inner-cell.col03-01') || el;
  const text = (cell.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 140);
  const cls = (cell.className || '').toString().slice(0, 80);
  let fw = '';
  let n = cell;
  for (let i = 0; i < 8 && n; i++, n = n.parentElement) {
    const c = (n.className || '').toString().toLowerCase();
    const w = getComputedStyle(n).fontWeight;
    if (!fw) fw = w;
    if (/\\bunread\\b|\\bnot-read\\b|\\bis-unread\\b|\\bmail-unread\\b/.test(c)) {
      return { unread: true, fw: w, cls, text };
    }
    if (w === 'bold' || w === 'bolder' || parseInt(w, 10) >= 600) {
      return { unread: true, fw: w, cls, text };
    }
  }
  return { unread: false, fw, cls, text };
}
"""

_MARK_LIST_SCROLLER_JS = """
(body) => {
  const doc = body.ownerDocument;
  const prev = doc.querySelector('[data-w1-mail-scroller="1"]');
  if (prev) prev.removeAttribute('data-w1-mail-scroller');
  let best = null;
  let bestScore = 0;
  for (const n of doc.querySelectorAll('div, ul, table, tbody, section')) {
    const extra = n.scrollHeight - n.clientHeight;
    if (extra < 40 || n.clientHeight < 80 || n.clientWidth < 120) continue;
    const st = getComputedStyle(n);
    if (!/(auto|scroll|overlay|hidden)/.test(st.overflowY)) continue;
    if (!n.querySelector('.inner-cell.col03-01')) continue;
    const score = extra + n.querySelectorAll('.inner-cell.col03-01').length * 80;
    if (score > bestScore) {
      best = n;
      bestScore = score;
    }
  }
  if (!best) return { found: false };
  best.setAttribute('data-w1-mail-scroller', '1');
  best.scrollTop = 0;
  return { found: true, extra: best.scrollHeight - best.clientHeight };
}
"""

_SCROLL_LIST_DOWN_JS = """
(body) => {
  const el = body.ownerDocument.querySelector('[data-w1-mail-scroller="1"]');
  if (!el) return { moved: false, atEnd: true };
  const before = el.scrollTop;
  const step = Math.max(Math.floor(el.clientHeight * 0.8), 120);
  el.scrollTop = Math.min(el.scrollHeight, el.scrollTop + step);
  const moved = el.scrollTop > before + 1;
  const atEnd = el.scrollTop + el.clientHeight >= el.scrollHeight - 4;
  return { moved, atEnd };
}
"""


def _click_subject_cell(cell, index: int) -> bool:
    """Click one subject cell when its row is unread. False if read or hidden."""
    try:
        if not cell.is_visible():
            return False
    except Exception:
        return False
    try:
        info = cell.evaluate(_ROW_UNREAD_JS)
    except Exception as e:
        print(f"    [{index}] unread check failed: {e}")
        return False
    if not isinstance(info, dict):
        info = {"unread": bool(info)}
    flag = "UNREAD" if info.get("unread") else "read"
    print(
        f"    [{index}] [{flag}] fw={info.get('fw')!r} "
        f"cls={info.get('cls')!r} text={info.get('text')!r}"
    )
    if not info.get("unread"):
        return False
    cell.scroll_into_view_if_needed()
    cell.click(timeout=10_000)
    print(f"  Clicked unread email: {info.get('text')!r}")
    return True


def _click_unread_on_screen(mail, subject: str, pattern) -> bool:
    """Click the first visible unread subject cell that contains *subject*."""
    cells = mail.locator(_SUBJECT_CELL).filter(has_text=pattern)
    n = cells.count()
    print(f"  Subject cells containing {subject!r}: {n}")
    if _click_first_visible(cells, n):
        return True
    if n:
        return False

    # Filename on the row (attachment column) rather than the subject text.
    rows = mail.locator(".tbl-row").filter(has_text=pattern)
    rn = rows.count()
    print(f"  Mail rows containing {subject!r} (not in subject cell): {rn}")
    visible = 0
    for i in range(rn):
        cell = rows.nth(i).locator(_SUBJECT_CELL).first
        try:
            if not cell.is_visible():
                continue
        except Exception:
            continue
        visible += 1
        if _click_subject_cell(cell, i):
            return True
        if visible >= MAX_MAILS_PER_TICK:
            break
    return False


def _click_first_visible(cells, n: int) -> bool:
    """Try subject cells, skipping hidden copies, until one unread row opens."""
    visible = 0
    for i in range(n):
        cell = cells.nth(i)
        try:
            if not cell.is_visible():
                continue
        except Exception:
            continue
        visible += 1
        if _click_subject_cell(cell, i):
            return True
        if visible >= MAX_MAILS_PER_TICK:
            break
    return False


def _click_unread_subject_cell(mail, subject: str) -> bool:
    """Open via the subject cell when the folder name contains the subject text.

    Order Creation does not use this. Its folder is OC, so the original
    text click still runs for that job.
    """
    pattern = _subject_pattern(subject)
    try:
        scroller = mail.locator("body").evaluate(_MARK_LIST_SCROLLER_JS)
    except Exception as e:
        print(f"  Mail list scroller skipped: {e}")
        scroller = {"found": False}
    if isinstance(scroller, dict) and scroller.get("found"):
        print(f"  Mail list is scrollable — scanning at most {MAX_LIST_SCROLLS} screens.")

    for screen in range(MAX_LIST_SCROLLS + 1):
        if screen:
            print(f"  Scanning mail list screen {screen}")
        if _click_unread_on_screen(mail, subject, pattern):
            return True
        if screen >= MAX_LIST_SCROLLS:
            break
        try:
            info = mail.locator("body").evaluate(_SCROLL_LIST_DOWN_JS)
        except Exception:
            break
        if not isinstance(info, dict) or not info.get("moved"):
            break
        time.sleep(0.4)

    print("  No unread email whose subject contains that text.")
    return False


def _click_unread_email(mail, subject: str, mailbox: str = "", filter_id: str = "") -> bool:
    """Order Creation keeps the original text click. Recon-style jobs do not."""
    fid = (filter_id or "").strip().lower()
    if fid in ("order_creation", "oc") or "order_creation" in fid:
        return _click_unread_email_text(mail, subject)
    if _subject_is_inside_mailbox(mailbox, subject):
        print(
            f"  Mailbox {mailbox!r} contains {subject!r} — "
            "clicking the subject cell, not the folder button"
        )
        return _click_unread_subject_cell(mail, subject)
    return _click_unread_email_text(mail, subject)


def _read_email_from_user_info_modal(mail) -> str:
    """Read <dt>E-mail</dt> → <span class="text"> in the emp-tab-panel. Do not click the <a>."""
    panel = mail.locator("div.emp-tab-panel, #profileDetailTab, div.emp-profile").first
    try:
        panel.wait_for(state="visible", timeout=5000)
    except Exception as e:
        print(f"  User info panel not visible: {e}")
        return ""
    row = mail.locator("dl").filter(
        has=mail.locator("dt", has_text=re.compile(r"^E-mail$", re.I))
    )
    text = ""
    try:
        text = (row.locator("dd span.text").first.inner_text(timeout=3000) or "").strip()
    except Exception:
        try:
            text = (row.locator("dd").first.inner_text(timeout=2000) or "").strip()
        except Exception as e:
            print(f"  E-mail row not read: {e}")
            return ""
    m = _EMAIL_RE.search(text)
    return m.group(0).lower() if m else ""


def _close_user_info_modal(mail, page) -> None:
    """Click the modal X (button.pt-btn with i.ic-close). Not the Mail toolbar."""
    close_btn = mail.locator("div.btn-set.al-right button.pt-btn").filter(
        has=mail.locator("i.ic-close")
    )
    try:
        n = min(close_btn.count(), 8)
    except Exception:
        n = 0
    for i in range(n - 1, -1, -1):
        btn = close_btn.nth(i)
        try:
            if not btn.is_visible():
                continue
            btn.click(timeout=2000)
            print("  Closed user info modal (ic-close)")
            time.sleep(0.3)
            return
        except Exception:
            continue
    try:
        page.keyboard.press("Escape")
        print("  Closed user info with Escape")
        time.sleep(0.3)
    except Exception:
        pass


def _capture_open_mail_sender(mail, page) -> str:
    """From chip → View User Info → read E-mail in the modal → close."""
    chip = mail.locator("div.sender-info button.btn-sender-info").first
    try:
        chip.wait_for(state="visible", timeout=5000)
        name = ""
        try:
            name = (chip.locator(".sender-name").inner_text(timeout=1000) or "").strip()
        except Exception:
            pass
        print(f"  Clicking From chip button.btn-sender-info: {name!r}")
        chip.click(timeout=4000)
        time.sleep(0.4)
    except Exception as e:
        print(f"  From chip button.btn-sender-info not clicked: {e}")
        return ""

    try:
        mail.locator("a").filter(has_text="View User Info").click(timeout=5000)
        print("  Clicked View User Info")
        time.sleep(0.5)
    except Exception as e:
        print(f"  View User Info click failed: {e}")
        _close_user_info_modal(mail, page)
        return ""

    sender = _read_email_from_user_info_modal(mail)
    _close_user_info_modal(mail, page)
    if sender:
        print(f"  Sender from View User Info: {sender}")
    else:
        print("  View User Info had no E-mail row")
    return sender


def check_filter(page, mail_filter, processed_subjects, on_download=None):
    """Open the mailbox and download unread matching emails only."""
    filter_id = mail_filter["id"]
    mailbox = mail_filter["mailbox"]
    subject = mail_filter["subject"]
    download_dir = mail_filter.get("download_dir") or config.DOWNLOAD_DIR

    os.makedirs(download_dir, exist_ok=True)
    _configure_downloads(config.PROFILE_DIR, download_dir)
    _set_cdp_download(page, download_dir)

    downloaded = []
    print(f"[{filter_id}] Mailbox '{mailbox}' → subject contains {subject!r}")
    print(f"[{filter_id}] Saving to: {download_dir}")

    _prepare_mailbox(page, mailbox)

    for i in range(MAX_MAILS_PER_TICK):
        mail = _mail(page)
        if not _click_unread_email(mail, subject, mailbox=mailbox, filter_id=filter_id):
            if i == 0:
                print(f"[{filter_id}] No unread mail — skipping download.")
            else:
                print(f"[{filter_id}] No more unread mail.")
            break

        print(f"[{filter_id}] Processing unread mail {i + 1}/{MAX_MAILS_PER_TICK}")
        time.sleep(1.0)

        from_email = ""
        try:
            from_email = _capture_open_mail_sender(mail, page)
        except Exception as e:
            print(f"[{filter_id}] Sender capture failed (download continues): {e}")

        save_path = _download_attachment(page, mail, download_dir)

        try:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            base, ext = os.path.splitext(os.path.basename(save_path))
            unique_name = f"{base}_{stamp}_{i}{ext}"
            unique_path = os.path.join(os.path.dirname(save_path), unique_name)
            os.rename(save_path, unique_path)
            save_path = unique_path
            print(f"[{filter_id}] Renamed to {unique_name}")
        except OSError as e:
            print(f"[{filter_id}] Could not rename download uniquely: {e}")

        item = {
            "path": save_path,
            "filter_id": filter_id,
            "table": mail_filter["table"],
            "subject": subject,
            "ingest_mode": mail_filter.get("ingest_mode", "replace"),
            "extract_zip": mail_filter.get("extract_zip", False),
        }
        downloaded.append(item)
        print(f"[{filter_id}] Saved to {save_path}")
        if from_email:
            try:
                from mail.mail_meta import write_mail_meta
                write_mail_meta(save_path, from_email=from_email, subject=subject)
                print(f"[{filter_id}] Sender saved: {from_email}")
            except Exception as e:
                print(f"[{filter_id}] Could not write sender sidecar: {e}")

        if on_download:
            try:
                on_download(item)
            except Exception as e:
                print(f"[{filter_id}] on_download failed for {save_path}: {e}")

        # Back to the mailbox list — re-apply Filter → Unread each time,
        # because opening a mail clears the filter in W1.
        _prepare_mailbox(page, mailbox)

    return downloaded


def run_mail_check(filters=None, on_download=None):
    if filters is None:
        from mail.jobs_db import list_jobs, job_as_filter
        filters = [job_as_filter(j) for j in list_jobs() if j["enabled"]]
    if not filters:
        return {"checked_at": datetime.now(), "downloads": [], "errors": ["No enabled mail jobs."]}

    os.makedirs(config.PROFILE_DIR, exist_ok=True)

    summary = {
        "checked_at": datetime.now(),
        "downloads": [],
        "errors": [],
    }
    processed_subjects = set()

    with sync_playwright() as pw:
        page, cleanup = _open_mail_browser(pw)
        _open_mail(page)

        for i, mail_filter in enumerate(filters):
            try:
                if i > 0:
                    _open_mail(page)
                items = check_filter(
                    page, mail_filter, processed_subjects,
                    on_download=on_download,
                )
                summary["downloads"].extend(items)
            except Exception as e:
                msg = f"{mail_filter['id']}: {e}"
                print(f"ERROR {msg}")
                summary["errors"].append(msg)

        cleanup()

    return summary


def _open_mail_browser(pw):
    """Return (page, cleanup).

    If MAIL_CDP_ATTACH_URL is set and reachable, attach to the user's
    already-running Chrome and open a fresh tab there — same browser,
    same Samsung SSO session as the rest of the user's apps, so no
    single-session collision with Teams/Windows SSO. Fall back to
    launching our own Chrome if the attach fails.
    """
    attach_url = (getattr(config, "MAIL_CDP_ATTACH_URL", "") or "").strip()
    if attach_url:
        try:
            browser = pw.chromium.connect_over_cdp(attach_url)
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = context.new_page()
            print(f"  Attached to existing Chrome at {attach_url}")

            def cleanup():
                try:
                    page.close()
                except Exception:
                    pass
                try:
                    browser.close()  # disconnects CDP, user's Chrome keeps running
                except Exception:
                    pass

            return page, cleanup
        except Exception as e:
            print(
                f"  CDP attach to {attach_url} failed ({e}); "
                f"launching own Chrome instead"
            )

    mail_port = int(getattr(config, "MAIL_CDP_PORT", 9222) or 9222)
    context = pw.chromium.launch_persistent_context(
        config.PROFILE_DIR,
        channel="chrome",
        headless=config.HEADLESS,
        accept_downloads=True,
        ignore_default_args=["--enable-automation"],
        args=[
            "--disable-popup-blocking",
            "--no-first-run",
            "--allow-running-insecure-content",
            "--disable-features=MixedContentAutoupgrade,AutoupgradeMixedContent",
            "--disable-blink-features=AutomationControlled",
            f"--remote-debugging-port={mail_port}",
        ],
    )
    try:
        context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
    except Exception:
        pass
    page = context.pages[0] if context.pages else context.new_page()

    def cleanup():
        try:
            context.close()
        except Exception:
            pass

    return page, cleanup


def download_latest():
    result = None
    from mail.jobs_db import list_jobs, job_as_filter
    jobs = list_jobs()
    if not jobs:
        from mail.jobs_db import seed_from_config
        seed_from_config()
        jobs = list_jobs()
    filters = [job_as_filter(jobs[0])] if jobs else []

    def _capture(item):
        nonlocal result
        result = item["path"]

    summary = run_mail_check(filters=filters, on_download=_capture)
    if result:
        return result
    if summary["downloads"]:
        return summary["downloads"][-1]["path"]
    raise RuntimeError("No matching email found to download.")
