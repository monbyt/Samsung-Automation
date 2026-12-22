"""Personal POP3S email monitor: downloads new emails into data/my_inbox/ every 5 minutes.

Same server settings as "reading emails.py" (pop3.w1.samsung.net:995, POP3 over SSL), but
standalone: it needs nothing outside this file and the Python standard library.

How it avoids re-downloading everything
---------------------------------------
* Every check asks the server only for the list of message UIDs (one small UIDL request),
  not the messages themselves.
* A message is identified by its POP3 UID, which the server keeps stable and unique per
  message. The subject is never used to identify or de-duplicate anything: two emails
  with the same subject get their own UIDs and their own folders.
* UIDs already downloaded are kept in a state file, so only new ones are fetched.
* At most MAX_EMAILS_PER_CHECK messages are downloaded per check (newest first). A large
  backlog is worked through over the following checks, and new mail always comes first.
* Messages are never deleted from the server.

Output, one folder per email:
  data/my_inbox/<YYYY-MM-DD>/<HHMMSS>_<uid-tag>_<short subject>/
      email.eml          the raw message exactly as the server sent it
      email_body.txt     plain-text body (or email_body.html when there is only HTML)
      metadata.json      uid, Message-ID, from, to, cc, subject, date, attachment names
      <attachments>

Usage (PowerShell):
  $env:POP3_USER = "your.user"
  $env:POP3_PASSWORD = "your-password"
  python read_my_emails.py            # keep monitoring (Ctrl+C to stop)
  python read_my_emails.py --once     # one check, then exit

Optional environment variables:
  POP3_POLL_SECONDS        seconds between checks (default 300 = 5 minutes)
  POP3_MAX_PER_CHECK       most emails downloaded per check (default 50)
  POP3_FIRST_RUN           "backlog" (default): also download mail already in the mailbox,
                           MAX_PER_CHECK at a time; "new_only": on the very first run, mark
                           everything already there as seen and only download mail that
                           arrives afterwards
  POP3_INBOX_DIR           where emails are saved (default: data/my_inbox next to this file)
"""
from __future__ import annotations

import argparse
import email
import hashlib
import json
import os
import poplib
import re
import sys
import time
from datetime import datetime
from email import policy
from email.header import decode_header, make_header
from email.message import Message
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
USER = os.environ.get("POP3_USER", "")  # <-- set POP3_USER, or put your user name here
INBOX_DIR = Path(os.environ.get("POP3_INBOX_DIR", BASE_DIR / "data" / "my_inbox"))

cfg = {
    "host": "pop3.w1.samsung.net",
    "port": 995,
    "user": USER,
    "password": os.environ.get("POP3_PASSWORD"),
    "poll_interval_seconds": int(os.environ.get("POP3_POLL_SECONDS", "300")),
    "max_emails_per_check": int(os.environ.get("POP3_MAX_PER_CHECK", "50")),
    "first_run": os.environ.get("POP3_FIRST_RUN", "backlog").strip().lower(),
    "inbox_dir": INBOX_DIR,
    "timeout_seconds": 60,
    "max_attempts_per_email": 3,  # a message that fails this many times is skipped for good
}

LOCK_FILE = Path(os.environ.get("TEMP", "/tmp")) / "read_my_emails.lock"


def log(text: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {text}", flush=True)


# ---------------------------------------------------------------------------
# One copy at a time (so two monitors never download the same mail twice)
# ---------------------------------------------------------------------------
def acquire_lock(path: Path):
    """Return an open, locked file, or None when another copy already holds the lock.

    The operating system releases the lock by itself when this process ends, even if it crashes."""
    handle = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def release_lock(handle) -> None:
    if handle is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    handle.close()


# ---------------------------------------------------------------------------
# State: which UIDs were already downloaded
# ---------------------------------------------------------------------------
def state_path(user: str) -> Path:
    safe_user = re.sub(r"[^A-Za-z0-9_.-]", "_", user) or "unknown"
    return cfg["inbox_dir"] / f"email_state_{safe_user}.json"


def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"initialized": False, "done": set(), "failures": {}}
    except (json.JSONDecodeError, OSError) as exc:
        raise SystemExit(
            f"The state file {path} could not be read ({exc}). Fix or remove it; "
            "removing it means every email in the mailbox is downloaded again."
        )
    return {
        "initialized": True,
        "done": set(data.get("done_uids", [])),
        "failures": dict(data.get("failures", {})),
    }


def save_state(path: Path, state: dict) -> None:
    """Write to a temporary file first, then swap it in, so a crash never leaves a half-written state."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(
            {
                "mailbox": cfg["user"],
                "updated": datetime.now().isoformat(timespec="seconds"),
                "done_uids": sorted(state["done"]),
                "failures": state["failures"],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Helpers for saving one email
# ---------------------------------------------------------------------------
def decoded_header(msg: Message, name: str) -> str:
    raw = msg.get(name)
    if raw is None:
        return ""
    try:
        return str(make_header(decode_header(str(raw)))).strip()
    except Exception:
        return str(raw).strip()


def safe_name(value: str, max_len: int) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", value)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(". ")
    return cleaned[:max_len].rstrip(". ") or "no_subject"


def message_datetime(msg: Message) -> datetime | None:
    try:
        return parsedate_to_datetime(msg.get("Date"))
    except (TypeError, ValueError, OverflowError, IndexError):
        return None


def email_folder(msg: Message, uid: str) -> Path:
    """Folder name built from date, time and the UID; the subject is only there to make it readable."""
    when = message_datetime(msg)
    day = when.date().isoformat() if when else "unknown_date"
    clock = when.strftime("%H%M%S") if when else "000000"
    uid_tag = hashlib.sha1(uid.encode("utf-8")).hexdigest()[:10]
    subject = safe_name(decoded_header(msg, "Subject"), 40)
    folder = cfg["inbox_dir"] / day / f"{clock}_{uid_tag}_{subject}"
    # The UID tag already makes the name unique; this only guards against a re-download
    # of a UID whose state was lost, so nothing is ever overwritten.
    candidate, n = folder, 1
    while candidate.exists():
        candidate = folder.with_name(f"{folder.name}_{n}")
        n += 1
    return candidate


def unique_file(directory: Path, filename: str) -> Path:
    path = directory / filename
    n = 1
    while path.exists():
        path = directory / f"{Path(filename).stem}_{n}{Path(filename).suffix}"
        n += 1
    return path


def decode_part(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def save_body(msg: Message, folder: Path) -> str:
    plain, html = [], []
    for part in msg.walk():
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        if part.get_content_type() == "text/plain":
            plain.append(decode_part(part))
        elif part.get_content_type() == "text/html":
            html.append(decode_part(part))
    if plain:
        name, text = "email_body.txt", "\n\n".join(plain)
    elif html:
        name, text = "email_body.html", "\n\n".join(html)
    else:
        name, text = "email_body.txt", "No text or HTML body was found."
    (folder / name).write_text(text, encoding="utf-8")
    return name


def save_attachments(msg: Message, folder: Path) -> list[str]:
    saved = []
    for part in msg.walk():
        if part.get_content_disposition() != "attachment":
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        raw_name = part.get_filename() or "attachment.bin"
        try:
            raw_name = str(make_header(decode_header(raw_name)))
        except Exception:
            pass
        name = safe_name(Path(raw_name).name, 150)
        path = unique_file(folder, name)
        try:
            path.write_bytes(payload)
        except OSError as exc:
            log(f"  could not save attachment {name}: {exc}")
            continue
        saved.append(path.name)
    return saved


def addresses(msg: Message, name: str) -> list[str]:
    values = [decoded_header(msg, name)] if msg.get(name) else []
    return [f"{n} <{a}>" if n else a for n, a in getaddresses(values) if a]


def save_email(raw: bytes, uid: str) -> Path:
    msg = email.message_from_bytes(raw, policy=policy.compat32)
    folder = email_folder(msg, uid)
    folder.mkdir(parents=True)
    (folder / "email.eml").write_bytes(raw)
    body_file = save_body(msg, folder)
    attachments = save_attachments(msg, folder)
    when = message_datetime(msg)
    metadata = {
        "pop3_uid": uid,
        "message_id": decoded_header(msg, "Message-ID"),
        "subject": decoded_header(msg, "Subject"),
        "from": addresses(msg, "From"),
        "to": addresses(msg, "To"),
        "cc": addresses(msg, "Cc"),
        "date": when.isoformat() if when else decoded_header(msg, "Date"),
        "downloaded_at": datetime.now().isoformat(timespec="seconds"),
        "body_file": body_file,
        "attachments": attachments,
    }
    (folder / "metadata.json").write_text(json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8")
    return folder


# ---------------------------------------------------------------------------
# POP3
# ---------------------------------------------------------------------------
class LoginError(Exception):
    pass


def connect() -> poplib.POP3_SSL:
    conn = poplib.POP3_SSL(cfg["host"], cfg["port"], timeout=cfg["timeout_seconds"])
    try:
        conn.user(cfg["user"])
        conn.pass_(cfg["password"])
    except poplib.error_proto as exc:
        conn.close()
        raise LoginError(exc) from exc
    return conn


def list_uids(conn: poplib.POP3_SSL) -> dict[str, int]:
    """UID -> current message number, for the whole mailbox, in one request (IDs only, no content)."""
    _, lines, _ = conn.uidl()
    uids: dict[str, int] = {}
    for line in lines:
        parts = line.decode("ascii", errors="replace").split()
        if len(parts) == 2 and parts[0].isdigit():
            uids[parts[1]] = int(parts[0])
    return uids


def check_mailbox(state: dict, path: Path) -> int:
    """One check: list UIDs, download up to the limit of new ones (newest first). Returns how many were saved."""
    conn = connect()
    try:
        uids = list_uids(conn)

        if not state["initialized"]:
            state["initialized"] = True
            if cfg["first_run"] == "new_only":
                state["done"].update(uids)
                save_state(path, state)
                log(f"First run (new_only): {len(uids)} existing email(s) marked as seen; only new mail will be downloaded.")
                return 0
            log(f"First run (backlog): {len(uids)} email(s) in the mailbox, downloaded {cfg['max_emails_per_check']} per check.")

        # Forget UIDs that are no longer on the server, so the state file does not grow forever.
        state["done"].intersection_update(uids)
        for uid in list(state["failures"]):
            if uid not in uids:
                del state["failures"][uid]

        skipped = {u for u, n in state["failures"].items() if n >= cfg["max_attempts_per_email"]}
        new = [u for u in uids if u not in state["done"] and u not in skipped]
        # Newest first (higher message number = arrived later); emails that failed before go last.
        new.sort(key=lambda u: (u in state["failures"], -uids[u]))
        batch = new[: cfg["max_emails_per_check"]]
        log(f"Mailbox has {len(uids)} email(s); {len(new)} not downloaded yet; downloading {len(batch)} now.")

        saved = 0
        for uid in batch:
            try:
                _, lines, _ = conn.retr(uids[uid])
                folder = save_email(b"\r\n".join(lines), uid)
                state["done"].add(uid)
                state["failures"].pop(uid, None)
                saved += 1
                log(f"  saved {folder.relative_to(cfg['inbox_dir'])}")
            except (OSError, EOFError):
                raise  # connection lost: stop this check; the next one carries on from here
            except Exception as exc:  # a problem with this one email: count it and move on
                state["failures"][uid] = state["failures"].get(uid, 0) + 1
                log(f"  failed on email {uid} (attempt {state['failures'][uid]}): {exc}")
            finally:
                save_state(path, state)

        remaining = len(new) - len(batch)
        if remaining > 0:
            log(f"{remaining} email(s) left for the next check(s).")
        return saved
    finally:
        try:
            conn.quit()
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Download new POP3 emails every few minutes.")
    parser.add_argument("--once", action="store_true", help="run a single check and exit")
    args = parser.parse_args()

    if not cfg["user"]:
        print("Set POP3_USER (or USER at the top of this file) to your mailbox user name.")
        return 2
    if not cfg["password"]:
        print("Set the POP3_PASSWORD environment variable before running this script.")
        return 2
    if cfg["first_run"] not in {"backlog", "new_only"}:
        print('POP3_FIRST_RUN must be "backlog" or "new_only".')
        return 2

    cfg["inbox_dir"].mkdir(parents=True, exist_ok=True)
    lock = acquire_lock(LOCK_FILE)
    if lock is None:
        print(f"Another copy of this monitor is already running (lock: {LOCK_FILE}). Exiting.")
        return 3

    path = state_path(cfg["user"])
    state = load_state(path)
    log(
        f"Monitoring {cfg['user']}@{cfg['host']} every {cfg['poll_interval_seconds']}s, "
        f"up to {cfg['max_emails_per_check']} email(s) per check. Saving to {cfg['inbox_dir']}. Ctrl+C to stop."
    )
    try:
        while True:
            try:
                saved = check_mailbox(state, path)
                log(f"Check done: {saved} email(s) saved.")
            except LoginError as exc:
                log(f"Login failed for {cfg['user']}: {exc}. Check POP3_USER / POP3_PASSWORD.")
                return 1  # stop: retrying a wrong password every 5 minutes could lock the account
            except poplib.error_proto as exc:
                log(f"Server refused the request: {exc}. Trying again at the next check.")
            except (OSError, EOFError) as exc:
                log(f"Connection problem: {exc}. Trying again at the next check.")
            if args.once:
                return 0
            time.sleep(cfg["poll_interval_seconds"])
    except KeyboardInterrupt:
        log("Stopped.")
        return 0
    finally:
        release_lock(lock)


if __name__ == "__main__":
    sys.exit(main())
