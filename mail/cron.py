"""
Cron scheduler for mail jobs — runs only when due, never on startup.
"""
import functools
import os
import sys
import threading
import time
import traceback

# Unbuffered prints so dashboard-launched scheduler logs stream live on Windows.
print = functools.partial(print, flush=True)  # noqa: A001
try:
    sys.stdout.reconfigure(line_buffering=True)
except (AttributeError, OSError):
    pass

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("NO_PROXY", "*")
os.environ.setdefault("no_proxy", "*")

from datetime import datetime

import config
from db import record_monitor_run, init_db
from mail.jobs_db import get_due_jobs, get_job, job_as_filter, mark_job_finished, seed_from_config


def run_mail_check(filters=None, on_download=None):
    """Pick the mail backend at call time based on Settings → POP3 toggle.

    POP3 dodges the W1 web portal and its single-session kick. The toggle
    lives in the DB so turning it on/off is one dashboard click; the env
    var USE_POP3_MAIL is still honored as a fallback for headless setups.
    """
    use_pop3 = False
    try:
        from mail.settings_db import get_setting
        flag = (get_setting("pop3_enabled", "") or "").strip().lower()
        use_pop3 = flag in ("1", "true", "yes", "on")
    except Exception:
        use_pop3 = False
    if not use_pop3:
        env_flag = (os.environ.get("USE_POP3_MAIL", "") or "").strip().lower()
        use_pop3 = env_flag in ("1", "true", "yes", "on")
    if use_pop3:
        from mail.pop3_reader import run_mail_check as _runner
    else:
        from mail.reader import run_mail_check as _runner
    return _runner(filters=filters, on_download=on_download)
from parse_to_db import ingest_download
from win_awake import (
    clear_profile_locks,
    is_session_locked,
    nudge_input,
    prevent_sleep,
)

_lock = threading.Lock()
_running = False


def _ingest_item(item):
    if not item.get("table"):
        print(f"  No SQL table set for {item['filter_id']} — download only, skipping parse")
        return

    from parse_to_db import file_hash, get_last_ingest_hash_for_filter, ingest_download

    h = file_hash(item["path"])
    fid = item["filter_id"]
    if get_last_ingest_hash_for_filter(fid) == h:
        print(f"  Unchanged file for {fid}, skipping SQL load")
        return

    ingest_download(
        item["path"],
        table=item["table"],
        filter_id=fid,
        mail_subject=item["subject"],
        ingest_mode=item.get("ingest_mode", "replace"),
        extract_zip=item.get("extract_zip", False),
    )


def run_job(job_id: str) -> dict:
    """Download mail for one job and parse attachments into SQL."""
    from pipeline_progress import (
        PipelineCancelled, begin_step, check_cancelled, finish_run, finish_step,
        skip_step, start_run,
    )

    job = get_job(job_id)
    if not job:
        raise ValueError(f"Unknown job: {job_id}")

    print(f"\n[{datetime.now():%Y-%m-%d %H:%M:%S}] Running job: {job_id}")

    run_id = start_run(
        "mail",
        job_id,
        f"Mail · {job.get('name') or job_id}",
        [
            ("mail", "Check mailbox & download"),
            ("parse", "Parse into SQL"),
            ("rpa", "Run linked RPA"),
            ("email", "Send email"),
            ("cleanup", "Clean up files"),
        ],
    )

    with _lock:
        summary = {"downloads": [], "errors": [], "job_id": job_id}
        try:
            begin_step("mail", f"Opening mailbox for {job_id}")
            check_cancelled()
            summary = run_mail_check(
                filters=[job_as_filter(job)],
                on_download=_ingest_item,
            )
            summary["job_id"] = job_id
            n_dl = len(summary.get("downloads") or [])
            check_cancelled()

            if summary["errors"]:
                finish_step("mail", "error", "; ".join(summary["errors"]))
                mark_job_finished(job_id, "error", "; ".join(summary["errors"]))
                finish_run("error", "; ".join(summary["errors"]), run_id=run_id)
            else:
                finish_step(
                    "mail", "ok",
                    f"{n_dl} file(s) downloaded" if n_dl else "No new mail",
                )
                if n_dl and job.get("target_table"):
                    finish_step("parse", "ok", f"Loaded into {job['target_table']}")
                elif n_dl:
                    skip_step("parse", "No SQL table configured")
                else:
                    skip_step("parse", "Nothing to parse")

                mark_job_finished(job_id, "ok")
                if not summary.get("downloads"):
                    skip_step("rpa", "No downloads")
                    skip_step("email", "No downloads")
                    skip_step("cleanup", "No downloads")
                    finish_run("ok", "No new mail", run_id=run_id)
                    try:
                        from mail.oc_digest import record_idle_check
                        record_idle_check(job_id, 0)
                    except Exception:
                        pass

            record_monitor_run(summary, job_id=job_id)
        except PipelineCancelled as e:
            finish_step("mail", "error", str(e))
            finish_run("cancelled", str(e), run_id=run_id)
            mark_job_finished(job_id, "error", str(e))
            print(f"Job {job_id} cancelled: {e}")
            return summary
        except Exception as e:
            finish_step("mail", "error", str(e))
            finish_run("error", str(e), run_id=run_id)
            raise

    # RPA runs OUTSIDE the mail lock so parallel Chromium workers are not blocked.
    if summary.get("downloads") and not summary.get("errors"):
        from rpa.runner import trigger_for_mail_job
        paths = [d.get("path") for d in summary["downloads"] if d.get("path")]
        print(
            f"[RPA] Mail downloaded {len(paths)} Excel file(s) — "
            f"starting RPA workers (cap {getattr(config, 'RPA_PARALLEL_WORKERS', 4)})",
            flush=True,
        )
        begin_step(
            "rpa",
            f"Starting RPA for {len(paths)} file(s) "
            f"(up to {getattr(config, 'RPA_PARALLEL_WORKERS', 4)} browser windows)",
        )
        check_cancelled()
        try:
            results = trigger_for_mail_job(
                job_id, upload_files=paths, pipeline_run_id=run_id,
            )
            errs = [r for r in (results or []) if r.get("status") == "error"]
            skips = [
                r for r in (results or [])
                if r.get("status") == "skipped_duplicate"
            ]
            if errs:
                messages = [e.get("message", "error") for e in errs]
                summary.setdefault("errors", []).extend(messages)
                finish_step(
                    "rpa", "error",
                    "; ".join(messages),
                )
                finish_run("error", "RPA failed", run_id=run_id)
            elif not results:
                skip_step("rpa", "No linked RPA tools")
                skip_step("email", "No RPA → no email")
                skip_step("cleanup", "Nothing to clean")
                finish_run("ok", "Mail done — no RPA", run_id=run_id)
            elif skips and len(skips) == len(results):
                finish_step(
                    "rpa", "ok",
                    f"All {len(skips)} file(s) skipped as duplicates",
                )
                skip_step("email", "Duplicates — no new RPA")
                skip_step("cleanup", "Nothing to clean")
                finish_run("ok", "All RPA work skipped (duplicates)", run_id=run_id)
            else:
                from pipeline_progress import get_run
                snap = get_run(run_id) or {}
                for s in snap.get("steps") or []:
                    if s["key"] in ("email", "cleanup") and s["status"] == "pending":
                        skip_step(s["key"], "Not configured for this run")
                msg = ""
                if skips:
                    msg = f"{len(skips)} duplicate(s) skipped"
                finish_run("ok", msg, run_id=run_id)
        except PipelineCancelled:
            finish_run("cancelled", "Stopped by user", run_id=run_id)
            raise
        except Exception as e:
            finish_step("rpa", "error", str(e))
            finish_run("error", str(e), run_id=run_id)

    print(
        f"Job {job_id} done — {len(summary.get('downloads') or [])} file(s), "
        f"{len(summary.get('errors') or [])} error(s)"
    )
    return summary


def _reclaim_stale_rpa_work():
    """Fail work items whose claim/running lease expired (orphaned Chrome)."""
    try:
        from rpa.work_queue import reclaim_stale_work
        n = reclaim_stale_work()
        if n:
            print(f"[RPA] Reclaimed {n} orphaned work item(s) (lease expired)", flush=True)
    except Exception as e:
        print(f"[RPA] Work reclaim skipped: {e}", flush=True)


def _run_due_scheduled_rpas():
    """Daily-clock RPA jobs (BI Traffic, etc.) — claim next_run then run in a thread."""
    try:
        from rpa.jobs_db import claim_scheduled_rpa, get_due_scheduled_rpas
        due = get_due_scheduled_rpas()
    except Exception as e:
        print(f"[RPA] Scheduled RPA check failed: {e}", flush=True)
        return
    if not due:
        return
    for job in due:
        rpa_id = job["rpa_id"]
        try:
            if not claim_scheduled_rpa(rpa_id):
                continue
            print(
                f"[RPA] Scheduled run due: {rpa_id} "
                f"(daily {job.get('schedule_time')})",
                flush=True,
            )

            def _bg(rid=rpa_id):
                try:
                    from rpa.runner import run_rpa
                    run_rpa(rid)
                except Exception:
                    print(f"[RPA] Scheduled {rid} failed:\n{traceback.format_exc()[-500:]}", flush=True)

            threading.Thread(
                target=_bg, daemon=True, name=f"rpa-sched-{rpa_id}"
            ).start()
        except Exception:
            print(
                f"[RPA] Could not start scheduled {rpa_id}:\n"
                f"{traceback.format_exc()[-400:]}",
                flush=True,
            )


def tick():
    """Run all jobs that are due right now."""
    # Keep Windows from locking the session between ticks — SendKeys to the
    # native Save As dialog needs an unlocked desktop.
    nudge_input()
    _reclaim_stale_rpa_work()
    due = get_due_jobs()
    locked = is_session_locked() if due else False
    for job in due:
        if locked:
            msg = (
                "Windows session is locked — mail job skipped. "
                "Unlock the machine (or let the nudge_input/prevent_sleep "
                "guards keep it awake)."
            )
            print(f"Job {job['job_id']} skipped: {msg}")
            mark_job_finished(job["job_id"], "error", msg)
            record_monitor_run({
                "checked_at": datetime.now(),
                "downloads": [],
                "errors": [msg],
                "job_id": job["job_id"],
            })
            continue
        try:
            run_job(job["job_id"])
        except Exception:
            err = traceback.format_exc()[-500:]
            print(f"Job {job['job_id']} failed:\n{err}")
            mark_job_finished(job["job_id"], "error", err)
            record_monitor_run({
                "checked_at": datetime.now(),
                "downloads": [],
                "errors": [err],
                "job_id": job["job_id"],
            })
    _run_due_scheduled_rpas()
    try:
        from mail.oc_digest import maybe_send_daily_digest
        maybe_send_daily_digest()
    except Exception as e:
        print(f"OC digest tick skipped: {e}", flush=True)


def scheduler_loop():
    """Background loop — checks every minute, does NOT run jobs on startup."""
    global _running
    if _running:
        return
    _running = True

    init_db()
    seed_from_config()
    # Keep display + system awake for as long as the scheduler process lives.
    if prevent_sleep():
        print("Awake guard: Windows sleep / display-off disabled for this process.")
    # A Chrome killed by a lock-mid-run leaves SingletonLock behind and the
    # next persistent_context launch hangs. Clear stale locks at startup.
    try:
        n = clear_profile_locks(config.PROFILE_DIR)
        if n:
            print(f"Cleared {n} stale Chrome profile lock file(s) in {config.PROFILE_DIR}")
    except Exception as e:
        print(f"Profile lock cleanup skipped: {e}", flush=True)
    from rpa.jobs_db import seed_from_config as seed_rpa
    seed_rpa()
    try:
        from rpa.work_queue import init_work_queue
        init_work_queue()
    except Exception as e:
        print(f"RPA work queue init failed: {e}", flush=True)
    _reclaim_stale_rpa_work()
    try:
        from rpa.hang_alert import start_watchdog
        start_watchdog()
    except Exception as e:
        print(f"Hang watchdog failed to start: {e}", flush=True)
    tick_seconds = getattr(config, "SCHEDULER_TICK_SECONDS", 60)

    print(
        f"Mail scheduler started — checking every {tick_seconds}s for due jobs.\n"
        "Jobs will NOT run immediately on startup; manage them from the dashboard.\n"
    )

    while True:
        try:
            tick()
        except Exception:
            print("Scheduler tick failed:")
            traceback.print_exc()
        time.sleep(tick_seconds)


def start_background():
    """Start the cron loop in a daemon thread (used by dashboard)."""
    try:
        from rpa.hang_alert import start_watchdog
        start_watchdog()
    except Exception as e:
        print(f"Hang watchdog failed to start: {e}", flush=True)
    t = threading.Thread(target=scheduler_loop, daemon=True, name="mail-cron")
    t.start()
    return t


if __name__ == "__main__":
    scheduler_loop()
