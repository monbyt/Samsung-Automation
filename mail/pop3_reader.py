"""POP3S mail reader — drop-in replacement for the Playwright W1 reader.

Pulls new messages from pop3.w1.samsung.net:995, matches each one's subject
against the enabled mail_jobs' subject patterns, and saves matching
attachments into the matching job's download folder with a timestamped
filename. Calls ``on_download`` for every saved attachment so the existing
ingestion pipeline runs unchanged.

POP3 auth is its own channel, independent of the W1 web portal, so it does
not trigger the Samsung single-session kick that the browser flow does.

State: UIDs that have been processed are kept in data/pop3_state.json so
the same email is never saved twice. On the very first run we mark every
UID in the mailbox as seen so the inbox backlog is not re-downloaded.
"""
from __future__ import annotations

import email
import functools
import json
import os
import poplib
import re
import ssl
import sys
import time
from datetime import datetime

# Flush every print — Windows stdout buffers hard when not attached to a tty,
# so without this the scheduler looks hung between ticks.
print = functools.partial(print, flush=True)  # noqa: A001 — intentional shadow
try:
    sys.stdout.reconfigure(line_buffering=True)
except (AttributeError, OSError):
    pass
from email import policy
from email.header import decode_header, make_header
from email.message import Message
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path

import config

_DEFAULT_HOST = "pop3.w1.samsung.net"
_DEFAULT_PORT = 995
_TIMEOUT_S = 60
_STATE_PATH = Path(config.BASE_DIR) / "data" / "pop3_state.json"
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def _decoded_header(msg: Message, name: str) -> str:
    raw = msg.get(name)
    if raw is None:
        return ""
    try:
        return str(make_header(decode_header(str(raw)))).strip()
    except Exception:
        return str(raw).strip()


def _first_sender_email(msg: Message) -> str:
    raw = msg.get("From")
    if not raw:
        return ""
    for _, addr in getaddresses([str(raw)]):
        m = _EMAIL_RE.search(addr or "")
        if m:
            return m.group(0).lower()
    m = _EMAIL_RE.search(str(raw))
    return m.group(0).lower() if m else ""


def _load_state() -> dict:
    try:
        data = json.loads(_STATE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"initialized": False, "done": set()}
    except (json.JSONDecodeError, OSError):
        return {"initialized": False, "done": set()}
    return {
        "initialized": bool(data.get("initialized")),
        "done": set(data.get("done_uids", [])),
    }


def _save_state(state: dict) -> None:
    """Atomic state write with a Windows-safe retry.

    Windows Defender and OneDrive briefly open freshly-written files, which
    makes os.replace fail with PermissionError. We use a per-pid tmp name so
    parallel writes never collide, and retry the swap a few times before
    giving up. A failed save is logged but never raised — the next tick will
    try again, and losing a save at worst re-processes one email.
    """
    _STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = _STATE_PATH.with_name(f"{_STATE_PATH.stem}.{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps(
                {
                    "updated": datetime.now().isoformat(timespec="seconds"),
                    "initialized": state.get("initialized", False),
                    "done_uids": sorted(state.get("done", set())),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    except OSError as exc:
        print(f"  POP3 state tmp write failed ({exc}); skipping save.")
        return

    last_exc = None
    for attempt in range(5):
        try:
            os.replace(tmp, _STATE_PATH)
            return
        except PermissionError as exc:
            last_exc = exc
            time.sleep(0.15 * (attempt + 1))
    print(f"  POP3 state swap failed after retries ({last_exc}); progress not persisted this tick.")
    try:
        if tmp.exists():
            tmp.unlink()
    except OSError:
        pass


def _credentials() -> tuple[str, str]:
    """POP3 creds: Settings override → env → W1 login fallback."""
    user = ""
    password = ""
    try:
        from mail.settings_db import get_setting
        user = (get_setting("pop3_username", "") or "").strip()
        password = (get_setting("pop3_password", "") or "").strip()
    except Exception:
        pass
    if not user:
        user = (os.environ.get("POP3_USER") or "").strip()
    if not password:
        password = (os.environ.get("POP3_PASSWORD") or "").strip()
    if user and password:
        return user, password
    try:
        from mail.settings_db import get_w1_password, get_w1_username
        user = user or (get_w1_username() or "").strip()
        password = password or (get_w1_password() or "").strip()
    except Exception:
        pass
    return user, password


def _host_and_port() -> tuple[str, int]:
    """POP3 host/port: Settings override → env → default."""
    host = ""
    port_str = ""
    try:
        from mail.settings_db import get_setting
        host = (get_setting("pop3_host", "") or "").strip()
        port_str = (get_setting("pop3_port", "") or "").strip()
    except Exception:
        pass
    host = host or os.environ.get("POP3_HOST", _DEFAULT_HOST)
    try:
        port = int(port_str or os.environ.get("POP3_PORT", str(_DEFAULT_PORT)))
    except ValueError:
        port = _DEFAULT_PORT
    return host, port


def _connect() -> poplib.POP3_SSL:
    host, port = _host_and_port()
    user, password = _credentials()
    if not user or not password:
        raise RuntimeError(
            "POP3 credentials not set — fill W1 mail login in Settings "
            "or set POP3_USER / POP3_PASSWORD in .env."
        )
    conn = poplib.POP3_SSL(host, port, timeout=_TIMEOUT_S)
    try:
        conn.user(user)
        conn.pass_(password)
    except poplib.error_proto as exc:
        try:
            conn.close()
        except Exception:
            pass
        raise RuntimeError(f"POP3 login failed for {user}: {exc}") from exc
    return conn


def _list_uids(conn: poplib.POP3_SSL) -> dict[str, int]:
    _, lines, _ = conn.uidl()
    uids: dict[str, int] = {}
    for line in lines:
        parts = line.decode("ascii", errors="replace").split()
        if len(parts) == 2 and parts[0].isdigit():
            uids[parts[1]] = int(parts[0])
    return uids


def _subject_matches(subject: str, pattern: str) -> bool:
    p = (pattern or "").strip().lower()
    return bool(p) and p in (subject or "").lower()


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", name or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(". ")
    return cleaned[:150].rstrip(". ") or "attachment.bin"


def _iter_attachments(msg: Message):
    for part in msg.walk():
        if part.is_multipart():
            continue
        if part.get_content_disposition() != "attachment":
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        raw_name = part.get_filename() or "attachment.bin"
        try:
            raw_name = str(make_header(decode_header(raw_name)))
        except Exception:
            pass
        yield _safe_filename(Path(raw_name).name), payload


def _save_attachment(download_dir: str, filename: str, payload: bytes, filter_id: str, index: int) -> str:
    os.makedirs(download_dir, exist_ok=True)
    stem, ext = os.path.splitext(filename)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    unique = f"{stem}_{stamp}_{index}{ext}"
    path = os.path.join(download_dir, unique)
    with open(path, "wb") as f:
        f.write(payload)
    return path


def _process_message(
    raw: bytes,
    filters: list[dict],
    on_download,
    summary: dict,
) -> int:
    """Dispatch one email to every matching filter. Returns attachments saved."""
    msg = email.message_from_bytes(raw, policy=policy.compat32)
    subject = _decoded_header(msg, "Subject")
    sender = _first_sender_email(msg)
    saved_total = 0

    for mail_filter in filters:
        pattern = mail_filter.get("subject", "")
        if not _subject_matches(subject, pattern):
            continue
        download_dir = mail_filter.get("download_dir") or config.DOWNLOAD_DIR
        attachments = list(_iter_attachments(msg))
        if not attachments:
            print(
                f"[{mail_filter['id']}] subject matched {subject!r} but no attachments — skipping."
            )
            continue
        for i, (name, payload) in enumerate(attachments):
            try:
                save_path = _save_attachment(download_dir, name, payload, mail_filter["id"], i)
            except OSError as exc:
                summary["errors"].append(f"{mail_filter['id']}: save failed for {name}: {exc}")
                continue
            print(
                f"[{mail_filter['id']}] matched {subject!r} — saved {os.path.basename(save_path)}"
            )
            item = {
                "path": save_path,
                "filter_id": mail_filter["id"],
                "table": mail_filter.get("table", ""),
                "subject": pattern,
                "ingest_mode": mail_filter.get("ingest_mode", "replace"),
                "extract_zip": mail_filter.get("extract_zip", False),
            }
            summary["downloads"].append(item)
            saved_total += 1

            if sender:
                try:
                    from mail.mail_meta import write_mail_meta
                    write_mail_meta(save_path, from_email=sender, subject=pattern)
                except Exception as exc:
                    print(f"[{mail_filter['id']}] sender sidecar skipped: {exc}")

            if on_download:
                try:
                    on_download(item)
                except Exception as exc:
                    summary["errors"].append(
                        f"{mail_filter['id']}: on_download failed for {save_path}: {exc}"
                    )
    return saved_total


def run_mail_check(filters=None, on_download=None):
    """POP3 drop-in for mail.reader.run_mail_check.

    - On the first run, every UID in the mailbox is marked as seen so we do
      not re-ingest the backlog.
    - On later runs, only new UIDs are fetched. Every enabled mail job gets
      a chance to match each new message, even when the scheduler fires a
      single job — otherwise one job's tick would mark a UID as seen before
      the others have looked at it.
    """
    from mail.jobs_db import job_as_filter, list_jobs

    requested_ids = {f["id"] for f in filters} if filters else set()
    all_enabled = [job_as_filter(j) for j in list_jobs() if j["enabled"]]
    filters = all_enabled

    summary = {
        "checked_at": datetime.now(),
        "downloads": [],
        "errors": [],
    }

    if not filters:
        summary["errors"].append("No enabled mail jobs.")
        return summary

    try:
        conn = _connect()
    except Exception as exc:
        summary["errors"].append(str(exc))
        return summary

    state = _load_state()
    try:
        uids = _list_uids(conn)

        if not state.get("initialized"):
            state["initialized"] = True
            state["done"] = set(uids.keys())
            _save_state(state)
            print(
                f"POP3 first run — {len(uids)} existing email(s) marked as seen. "
                "Only new mail will be processed."
            )
            return summary

        # Drop UIDs that are no longer on the server so the state does not grow forever.
        state["done"].intersection_update(uids)

        new_uids = [u for u in uids if u not in state["done"]]
        # Newest first (higher server message number = more recently delivered).
        new_uids.sort(key=lambda u: -uids[u])
        print(f"POP3: {len(uids)} email(s) in mailbox, {len(new_uids)} new.")

        for uid in new_uids:
            try:
                _, lines, _ = conn.retr(uids[uid])
            except (OSError, EOFError) as exc:
                summary["errors"].append(f"POP3 retr failed on {uid}: {exc}")
                break
            except Exception as exc:
                summary["errors"].append(f"POP3 retr failed on {uid}: {exc}")
                continue
            raw = b"\r\n".join(lines)
            try:
                _process_message(raw, filters, on_download, summary)
            except Exception as exc:
                summary["errors"].append(f"Processing {uid} failed: {exc}")
            # Mark done whether or not any filter matched — we've looked at it.
            state["done"].add(uid)
            _save_state(state)
    finally:
        try:
            conn.quit()
        except Exception:
            pass

    # When the scheduler asked for a specific job, scope the summary to its
    # downloads so its status line is accurate. Other matching jobs still had
    # their on_download fired, so they ingest fine.
    if requested_ids:
        summary["downloads"] = [
            item for item in summary["downloads"]
            if item.get("filter_id") in requested_ids
        ]
    return summary


def download_latest():
    """Mirror of mail.reader.download_latest — returns the newest matching file path."""
    from mail.jobs_db import job_as_filter, list_jobs, seed_from_config
    jobs = list_jobs()
    if not jobs:
        seed_from_config()
        jobs = list_jobs()
    filters = [job_as_filter(jobs[0])] if jobs else []

    result = [None]

    def _capture(item):
        result[0] = item["path"]

    summary = run_mail_check(filters=filters, on_download=_capture)
    if result[0]:
        return result[0]
    if summary["downloads"]:
        return summary["downloads"][-1]["path"]
    raise RuntimeError("No matching email found to download.")
