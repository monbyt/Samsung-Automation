"""
Run RPA tools — manually or after a mail job finishes.
"""
import json
import os
import shutil
import socket
import sys
import time
import traceback
from datetime import datetime
from typing import Optional, Tuple

import config
from rpa.jobs_db import get_rpa_job, list_for_mail_job, mark_rpa_finished, get_next_rpa


# Transient failures a worker subprocess can recover from with a fresh browser.
_WORKER_RETRY_HINTS = (
    "bind()",
    "Only one usage of each socket address",
    "WinError 10048",
    "0x2740",
    "Address already in use",
    "Cannot start http server for devtools",
    "Target page, context or browser has been closed",
    "Target closed",
    "has been closed",
    "Browser closed",
    "ProfileInUseError",
    "SingletonLock",
    "ProcessSingleton",
    "Chrome failed to start",
    "net::ERR_CONNECTION_RESET",
    "net::ERR_CONNECTION_CLOSED",
    "ECONNREFUSED",
    "ECONNRESET",
    "Protocol error",
    "chromium browser ended before an event loop iteration",
    # Hard-crash signature when Python / Chrome died before writing results.
    "no result file",
)


def _pick_free_port_runner() -> int:
    """Kernel-assigned loopback port — same trick as codegen, used by the parent."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        try:
            s.close()
        except Exception:
            pass


def _worker_max_attempts() -> int:
    try:
        return max(1, int(getattr(config, "RPA_WORKER_MAX_ATTEMPTS", 0) or
                           os.environ.get("RPA_WORKER_MAX_ATTEMPTS", "3")))
    except (TypeError, ValueError):
        return 3


def _looks_transient(message: str) -> bool:
    msg = message or ""
    return any(h in msg for h in _WORKER_RETRY_HINTS)


def _kill_leftover_chrome_for_profile(profile_dir: str) -> None:
    """Best-effort: close any Chromium that still holds this profile dir.

    Called before a retry so the stale SingletonLock cleanup is not undone by
    an undead process. Never raises — a failed kill just means the next launch
    retries port/profile and probably still works.
    """
    if not profile_dir:
        return
    try:
        import subprocess as _sp
    except Exception:
        return
    try:
        if sys.platform == "win32":
            # Match chrome / chromium whose command line references the profile dir.
            # /F forces. Silence output; a non-match exit code is fine.
            cmd = (
                'wmic process where '
                f'"CommandLine like \'%%{profile_dir}%%\' and '
                '(Name=\'chrome.exe\' or Name=\'chromium.exe\')" delete'
            )
            _sp.run(cmd, shell=True, timeout=10, check=False,
                    capture_output=True)
        else:
            _sp.run(
                ["pkill", "-f", profile_dir],
                timeout=10, check=False, capture_output=True,
            )
    except Exception:
        pass

_UPLOAD_EXT = (".xlsx", ".xls", ".xlsm", ".csv")


def _log(msg: str) -> None:
    print(f"[RPA {datetime.now():%H:%M:%S}] {msg}", flush=True)


def _dirs_for_mail_job(mail_job_id: Optional[str]):
    from mail.jobs_db import get_job, list_jobs, resolve_download_dir

    dirs = []
    if mail_job_id:
        job = get_job(mail_job_id)
        if job:
            dirs.append(job.get("download_dir") or resolve_download_dir(job))
    else:
        for j in list_jobs():
            d = j.get("download_dir") or resolve_download_dir(j)
            if d:
                dirs.append(d)
    dirs.append(config.DOWNLOAD_DIR)
    # unique, preserve order
    seen = set()
    out = []
    for d in dirs:
        if d and d not in seen:
            seen.add(d)
            out.append(d)
    return out


def _file_recency_key(path: str) -> float:
    """Return the most recent timestamp for a file.

    On Windows, getctime is the actual creation time (when the file landed on disk),
    which is more reliable than mtime for downloaded/copied files that can preserve
    the original modification date from the source server or email attachment.
    """
    try:
        return max(os.path.getmtime(path), os.path.getctime(path))
    except OSError:
        return 0.0


def _find_latest_in_dir(directory: str) -> Optional[str]:
    """Most recently created/modified spreadsheet in one folder.

    Skip SAP *RESULT* workbooks — those are outputs from a previous run and
    must not be re-uploaded (sales org will not match the screen).
    """
    if not os.path.isdir(directory):
        return None
    candidates = []
    for name in os.listdir(directory):
        if not name.lower().endswith(_UPLOAD_EXT):
            continue
        if "result" in name.lower():
            continue
        path = os.path.join(directory, name)
        if os.path.isfile(path):
            candidates.append(path)
    if not candidates:
        return None
    best = max(candidates, key=_file_recency_key)
    _log(
        f"Latest file in {directory!r}: {os.path.basename(best)}"
        f" (mtime={os.path.getmtime(best):.0f}"
        f" ctime={os.path.getctime(best):.0f})"
    )
    return best


def _find_latest_spreadsheet(mail_job_id: Optional[str] = None) -> Optional[str]:
    """Most recently created/modified spreadsheet across job folders."""
    candidates = []
    for folder in _dirs_for_mail_job(mail_job_id):
        if not os.path.isdir(folder):
            continue
        for name in os.listdir(folder):
            if not name.lower().endswith(_UPLOAD_EXT):
                continue
            path = os.path.join(folder, name)
            if os.path.isfile(path):
                candidates.append(path)
    if not candidates:
        return None
    return max(candidates, key=_file_recency_key)


def _resolve_spreadsheet(path: str) -> str:
    """Turn a download path (.xlsx, .xls, .zip) into a readable file for upload."""
    if path.lower().endswith(_UPLOAD_EXT):
        return path
    if path.lower().endswith(".zip"):
        from parse_to_db import extract_zip_if_needed
        return extract_zip_if_needed(path, extract_zip=True)
    raise FileNotFoundError(f"Not an Excel or zip file: {path}")


def _normalize_folder_path(path: str) -> str:
    """Folder path for Windows dialogs — if user pasted a file path, use its parent."""
    path = (path or "").strip()
    if not path:
        return ""
    path = os.path.normpath(path)
    if os.path.isfile(path):
        return os.path.dirname(path)
    return path


def _resolve_rpa_folders(rpa_job: dict) -> Tuple[str, str]:
    """Upload/download Windows folders for an RPA job."""
    from mail.jobs_db import get_job, resolve_download_dir

    upload = _normalize_folder_path(rpa_job.get("upload_folder") or "")
    download = _normalize_folder_path(rpa_job.get("download_folder") or "")
    mail_id = rpa_job.get("trigger_mail_job") or ""

    if mail_id:
        mail_job = get_job(mail_id)
        if mail_job:
            mail_dir = mail_job.get("download_dir") or resolve_download_dir(mail_job)
            if not upload:
                upload = mail_dir
            if not download:
                download = mail_dir

    if not upload:
        upload = config.DOWNLOAD_DIR
    if not download:
        download = upload
    return os.path.normpath(upload), os.path.normpath(download)


def _prepare_upload_file(upload_file: Optional[str], rpa_job: dict) -> str:
    """Pick the Excel to upload.

    A file passed from the mail job always wins. Otherwise a previous run's
    RESULT in the upload folder is newer and SAP errors with
    "upload sales org differs from input sales org".
    """
    from rpa.debug_log import debug_log

    mail_job_id = rpa_job.get("trigger_mail_job") or None
    configured = (rpa_job.get("upload_folder") or "").strip()
    debug_log(
        "H1",
        "runner.py:_prepare_upload_file:entry",
        "upload resolution start",
        {
            "rpa_id": rpa_job.get("rpa_id"),
            "configured_upload_folder": configured,
            "trigger_upload_file": upload_file,
        },
    )

    # 1. Mail-triggered spreadsheet (each unread email's attachment)
    if upload_file:
        if os.path.isfile(upload_file):
            try:
                resolved = _resolve_spreadsheet(upload_file)
                _log(f"Using file from mail trigger: {resolved}")
                debug_log(
                    "H1",
                    "runner.py:_prepare_upload_file",
                    "resolved mail trigger file",
                    {"path": resolved, "exists": os.path.isfile(resolved)},
                )
                return resolved
            except Exception as e:
                _log(f"Mail trigger file unusable ({e}), falling back")
        else:
            print(f"  Warning: upload path missing or unusable: {upload_file!r}")

    # 2. Upload folder on RPA edit page (manual runs / no mail file)
    if configured:
        if os.path.isfile(configured):
            _log(f"Using configured upload file: {configured}")
            resolved = _resolve_spreadsheet(configured)
            debug_log("H1", "runner.py:_prepare_upload_file", "resolved configured file", {"path": resolved, "exists": os.path.isfile(resolved)})
            return resolved
        if os.path.isdir(configured):
            latest = _find_latest_in_dir(configured)
            if latest:
                import datetime as _dt
                ctime = os.path.getctime(latest)
                mtime = os.path.getmtime(latest)
                _log(
                    f"Selected file: {os.path.basename(latest)}"
                    f" | size={os.path.getsize(latest)} bytes"
                    f" | created={_dt.datetime.fromtimestamp(ctime):%Y-%m-%d %H:%M:%S}"
                    f" | modified={_dt.datetime.fromtimestamp(mtime):%Y-%m-%d %H:%M:%S}"
                )
                debug_log("H1", "runner.py:_prepare_upload_file", "resolved latest in folder", {
                    "path": latest, "folder": configured,
                    "size": os.path.getsize(latest),
                    "ctime": ctime, "mtime": mtime,
                })
                return latest
            raise FileNotFoundError(f"No spreadsheet in upload folder: {configured}")
        raise FileNotFoundError(f"Upload path not found: {configured}")

    # 3. Latest from linked mail job folder
    latest = _find_latest_spreadsheet(mail_job_id)
    if latest:
        print(f"  Using latest file from mail folder: {os.path.basename(latest)}")
        return latest

    if not mail_job_id:
        latest = _find_latest_spreadsheet()
        if latest:
            print(f"  Using latest file from any mail folder: {os.path.basename(latest)}")
            return latest

    if os.path.isfile(config.NERP_UPLOAD_FILE):
        return config.NERP_UPLOAD_FILE

    folders = ", ".join(_dirs_for_mail_job(mail_job_id))
    # region agent log
    debug_log(
        "H1",
        "runner.py:_prepare_upload_file:fail",
        "no upload file resolved",
        {"mail_job_id": mail_job_id, "checked_folders": folders},
    )
    # endregion
    raise FileNotFoundError(
        f"No Excel file found for NERP. Run the linked mail job first "
        f"(checked: {folders}) or place a file at {config.NERP_UPLOAD_FILE}"
    )


def run_rpa(
    rpa_id: str,
    upload_file: Optional[str] = None,
    _visited: Optional[set] = None,
    send_email: bool = True,
    upload_dir: Optional[str] = None,
    download_dir: Optional[str] = None,
    run_label: Optional[str] = None,
    work_id: Optional[str] = None,
    mail_job_id: Optional[str] = None,
    pipeline_run_id: Optional[str] = None,
) -> dict:
    """Run one RPA tool by id. Chains to next_rpa on success.

    send_email — if False, skip the post-RPA mail send.
    upload_dir / download_dir — optional isolated folders for parallel workers.
    run_label — optional Live-execution card title.
    work_id — durable work-queue id (created automatically for manual runs).
    """
    from pipeline_progress import (
        PipelineCancelled, begin_step, check_cancelled, current_run_id,
        finish_run, finish_step, start_run,
    )
    from rpa.work_queue import (
        attach_pipeline_run, claim_work, enqueue_or_skip, finish_work,
        mark_running,
    )

    if _visited is None:
        _visited = set()
    if rpa_id in _visited:
        _log(f"Cycle detected — skipping already-visited job: {rpa_id}")
        return {"rpa_id": rpa_id, "status": "skipped", "message": "cycle detected"}
    _visited.add(rpa_id)

    job = get_rpa_job(rpa_id)
    if not job:
        raise ValueError(f"Unknown RPA job: {rpa_id}")

    # Manual / chained runs without a pre-enqueued work item.
    if not work_id:
        enq = enqueue_or_skip(
            rpa_id,
            source_file=upload_file,
            mail_job_id=mail_job_id or job.get("trigger_mail_job"),
            pipeline_run_id=pipeline_run_id,
        )
        work_id = enq.get("work_id")
        if enq.get("skipped"):
            _log(f"Work queue skip: {enq.get('message')}")
            return {
                "rpa_id": rpa_id,
                "status": "skipped_duplicate",
                "message": enq.get("message") or "duplicate",
                "work_id": work_id,
                "upload_file": upload_file,
            }
        claim_work(work_id, worker_pid=os.getpid())

    mark_running(work_id)
    result = {"rpa_id": rpa_id, "status": "ok", "message": "", "work_id": work_id}

    owns_run = current_run_id() is None
    if owns_run:
        start_run(
            "rpa",
            rpa_id,
            run_label or f"RPA · {job.get('name') or rpa_id}",
            [
                ("prepare", "Prepare upload file"),
                ("rpa", f"Run {job.get('name') or rpa_id}"),
                ("email", "Send email"),
                ("cleanup", "Clean up files"),
            ],
        )
        try:
            attach_pipeline_run(work_id, current_run_id() or "")
        except Exception:
            pass

    print(f"\n[RPA] Running {job['name']} ({rpa_id})...")
    _log(f"Tool type: {job['tool']}")
    _log(f"Work item: {(work_id or '')[:8]}")
    if job.get("trigger_mail_job"):
        _log(f"Linked mail job: {job['trigger_mail_job']}")
    try:
        from mail.settings_db import get_nerp_env, get_nerp_url
        _log(f"NERP environment: {get_nerp_env()} → {get_nerp_url()}")
    except Exception as e:
        _log(f"NERP environment lookup failed: {e}")
    if job.get("start_url"):
        _log(f"Job start_url (ignored for NERP gotos; env switch wins): {job['start_url']}")
    used_path = None
    resolved_upload_dir = ""
    resolved_download_dir = ""

    try:
        check_cancelled()
        begin_step("prepare" if owns_run else "rpa", f"Preparing {rpa_id}")
        if job["tool"] == "nerp":
            from nerp.rpa import run as nerp_run

            # NOTE: NERP_UPLOAD_FILE is a shared path — unsafe if two nerp
            # runs overlap. Prefer codegen + isolated worker folders for parallel.
            path = _prepare_upload_file(upload_file, job)
            used_path = path
            if owns_run:
                finish_step("prepare", "ok", os.path.basename(path))
                begin_step("rpa", f"Running {job['name']}")
            check_cancelled()
            os.makedirs(os.path.dirname(config.NERP_UPLOAD_FILE), exist_ok=True)
            if os.path.abspath(path) != os.path.abspath(config.NERP_UPLOAD_FILE):
                shutil.copy2(path, config.NERP_UPLOAD_FILE)
                print(f"  Copied to {config.NERP_UPLOAD_FILE}")
            nerp_run(upload_file=config.NERP_UPLOAD_FILE)
        elif job["tool"] == "codegen":
            from rpa.codegen import run_recorded_script

            base_upload, base_download = _resolve_rpa_folders(job)
            resolved_upload_dir = _normalize_folder_path(upload_dir) or base_upload
            resolved_download_dir = _normalize_folder_path(download_dir) or base_download
            os.makedirs(resolved_upload_dir, exist_ok=True)
            os.makedirs(resolved_download_dir, exist_ok=True)
            # Isolated worker folders must start empty — old PDFs here get emailed
            # as the "wrong SO printout" when attach picks everything in the folder.
            if os.path.basename(resolved_download_dir).startswith("_worker_"):
                from mail.sender import wipe_folder_attachables
                wiped = wipe_folder_attachables(resolved_download_dir)
                if wiped:
                    _log(f"Wiped {len(wiped)} leftover file(s) from PDF folder before run")
            if os.path.basename(resolved_upload_dir).startswith("_worker_"):
                from mail.sender import wipe_folder_attachables
                wipe_folder_attachables(
                    resolved_upload_dir, keep_name_contains=("layout", "template")
                )
            _log(f"Upload folder: {resolved_upload_dir}")
            _log(f"Download folder: {resolved_download_dir}")
            try:
                path = _prepare_upload_file(upload_file, job)
                used_path = path
                _log(f"Resolved upload file: {path}")
                if owns_run:
                    finish_step("prepare", "ok", os.path.basename(path))
            except FileNotFoundError as e:
                path = None
                _log(f"No upload file: {e}")
                if owns_run:
                    finish_step("prepare", "ok", "No upload file (script may not need one)")
            if owns_run:
                begin_step("rpa", f"Running {job['name']}")
            check_cancelled()
            run_recorded_script(
                rpa_id,
                upload_file=path,
                upload_dir=resolved_upload_dir,
                download_dir=resolved_download_dir,
            )
        else:
            raise ValueError(f"Unsupported RPA tool: {job['tool']}")

        check_cancelled()
        mark_rpa_finished(rpa_id, "ok")
        finish_work(
            work_id,
            "succeeded",
            message=f"{job['name']} complete",
            upload_file=used_path,
        )
        print(f"[RPA] {job['name']} complete.")
        finish_step("rpa", "ok", f"{job['name']} finished")

        digest_facts = _collect_oc_facts(
            rpa_id,
            job,
            upload_file=used_path or upload_file,
            upload_dir=resolved_upload_dir,
            download_dir=resolved_download_dir,
        )
        email_info = None
        if send_email:
            email_info = _maybe_send_email(
                rpa_id,
                upload_dir=resolved_upload_dir,
                attach_dir=resolved_download_dir,
                source_upload_file=used_path or upload_file,
            )
        else:
            email_info = {"skipped": "Email deferred until remaining files are processed"}
            _log("Deferring email send until remaining download files are processed.")
        _record_oc_digest(
            rpa_id,
            job,
            status="ok",
            upload_file=used_path or upload_file,
            upload_dir=resolved_upload_dir,
            download_dir=resolved_download_dir,
            email_info=email_info,
            facts=digest_facts,
        )

        # Chain to next step if configured
        next_id = job.get("next_rpa") or ""
        if next_id:
            check_cancelled()
            _log(f"Chaining to next step: {next_id}")
            try:
                run_rpa(
                    next_id,
                    upload_file=used_path,
                    _visited=_visited,
                    mail_job_id=mail_job_id or job.get("trigger_mail_job"),
                    pipeline_run_id=pipeline_run_id,
                )
            except PipelineCancelled:
                raise
            except Exception as chain_err:
                _log(f"Chained step {next_id!r} failed: {chain_err}")
                result["chain_error"] = str(chain_err)

        if owns_run:
            finish_run("ok" if not result.get("chain_error") else "error",
                       result.get("chain_error") or "")

    except PipelineCancelled as e:
        result["status"] = "cancelled"
        result["message"] = str(e)
        mark_rpa_finished(rpa_id, "error", str(e))
        finish_work(
            work_id,
            "cancelled",
            message=str(e),
            error=str(e),
            upload_file=used_path or upload_file,
        )
        finish_step("rpa", "error", str(e))
        if owns_run:
            finish_run("cancelled", str(e))
        print(f"[RPA] {job['name']} cancelled: {e}")
        _record_oc_digest(
            rpa_id,
            job,
            status="cancelled",
            message=str(e),
            upload_file=used_path or upload_file,
            upload_dir=resolved_upload_dir,
            download_dir=resolved_download_dir,
        )
        raise

    except Exception as e:
        err = traceback.format_exc()[-500:]
        result["status"] = "error"
        result["message"] = str(e)
        mark_rpa_finished(rpa_id, "error", err)
        finish_work(
            work_id,
            "failed",
            message=str(e),
            error=err,
            upload_file=used_path or upload_file,
        )
        print(f"[RPA] {job['name']} failed: {e}")
        finish_step("rpa", "error", str(e))
        if owns_run:
            finish_run("error", str(e))
        _record_oc_digest(
            rpa_id,
            job,
            status="error",
            message=str(e),
            upload_file=used_path or upload_file,
            upload_dir=resolved_upload_dir,
            download_dir=resolved_download_dir,
        )
        try:
            from rpa.hang_alert import send_error_alert
            send_error_alert(
                str(e),
                worker={
                    "pid": os.getpid(),
                    "chrome_port": os.environ.get("RPA_CHROME_DEBUG_PORT") or "",
                    "log_path": getattr(sys.stdout, "path", "") or "",
                    "label": job.get("name") or rpa_id,
                    "rpa_id": rpa_id,
                    "upload_file": used_path or upload_file,
                    "upload_dir": resolved_upload_dir,
                    "download_dir": resolved_download_dir,
                    "work_id": work_id,
                },
            )
        except Exception as alert_err:
            _log(f"Error alert skipped: {alert_err}")
        raise

    finally:
        _drop_worker_slot_dirs(resolved_upload_dir, resolved_download_dir)

    return result


def _collect_oc_facts(
    rpa_id: str,
    job: dict,
    *,
    upload_file: Optional[str] = None,
    upload_dir: str = "",
    download_dir: str = "",
) -> Optional[dict]:
    try:
        from mail.oc_digest import collect_oc_facts, is_oc_rpa
        if not is_oc_rpa(rpa_id, job.get("name") or ""):
            return None
        return collect_oc_facts(
            rpa_id=rpa_id,
            job=job,
            upload_file=upload_file or "",
            upload_dir=upload_dir or "",
            download_dir=download_dir or "",
        )
    except Exception as e:
        _log(f"OC digest snapshot skipped: {e}")
        return None


def _record_oc_digest(
    rpa_id: str,
    job: dict,
    *,
    status: str,
    message: str = "",
    upload_file: Optional[str] = None,
    upload_dir: str = "",
    download_dir: str = "",
    email_info: Optional[dict] = None,
    facts: Optional[dict] = None,
) -> None:
    try:
        from mail.oc_digest import record_rpa_run_event
        record_rpa_run_event(
            rpa_id=rpa_id,
            job=job,
            status=status,
            message=message,
            upload_file=upload_file or "",
            upload_dir=upload_dir or "",
            download_dir=download_dir or "",
            email_info=email_info,
            facts=facts,
        )
    except Exception as e:
        _log(f"OC digest capture skipped: {e}")


def _maybe_send_email(
    rpa_id: str,
    upload_dir: str = "",
    attach_dir: str = "",
    source_upload_file: str = "",
) -> dict:
    """If an enabled email job is configured for this RPA, send it."""
    from pipeline_progress import begin_step, check_cancelled, finish_step, skip_step

    try:
        from mail.email_jobs_db import get_email_job_for_rpa, mark_send_finished
    except Exception as e:
        _log(f"Email module unavailable, skipping send: {e}")
        skip_step("email", f"Unavailable: {e}")
        skip_step("cleanup", "No email send")
        return {"skipped": f"Email module unavailable: {e}"}

    job = get_email_job_for_rpa(rpa_id)
    if not job:
        skip_step("email", "No email job linked")
        skip_step("cleanup", "No email send")
        return {"skipped": "No email job linked"}
    if not job.get("enabled"):
        _log(f"Email job for {rpa_id} is disabled, skipping.")
        skip_step("email", "Email job disabled")
        skip_step("cleanup", "No email send")
        return {"skipped": "Email job disabled"}

    check_cancelled()
    _log(f"Sending email for {rpa_id} to {job.get('to_emails')}"
         + (f" cc={job.get('cc_emails')}" if job.get("cc_emails") else ""))
    cc_note = f" · cc {job.get('cc_emails')}" if job.get("cc_emails") else ""
    begin_step("email", f"To {job.get('to_emails')}{cc_note}")
    try:
        from mail.sender import send_for_rpa
        result = send_for_rpa(
            rpa_id,
            upload_dir=upload_dir or None,
            attach_dir=attach_dir or None,
            source_upload_file=source_upload_file or None,
        )
        mark_send_finished(rpa_id, "ok")
        cleaned = (result or {}).get("cleaned_files") or []
        finish_step("email", "ok", f"Sent to {job.get('to_emails')}{cc_note}")
        begin_step("cleanup", result.get("cleaned_upload_dir") or result.get("cleaned_dir") or "")
        finish_step(
            "cleanup", "ok",
            f"Removed {len(cleaned)} file(s)" if cleaned else "Folder already empty",
        )
        _log(f"Email sent for {rpa_id}. Cleaned: {cleaned}")
        return result if isinstance(result, dict) else {"status": "ok"}
    except Exception as e:
        from pipeline_progress import PipelineCancelled
        if isinstance(e, PipelineCancelled):
            raise
        err = traceback.format_exc()[-500:]
        _log(f"Email send failed for {rpa_id}: {e}")
        finish_step("email", "error", str(e))
        skip_step("cleanup", "Skipped — send failed")
        try:
            mark_send_finished(rpa_id, "error", err)
        except Exception:
            pass
        return {"skipped": f"Email send failed: {e}"}


def _worker_slot_dirs(base_upload: str, base_download: str, index: int, token: str) -> Tuple[str, str]:
    """Isolated upload/PDF folders so parallel workers cannot clobber each other."""
    name = f"_worker_{index:02d}_{token}"
    upload = os.path.join(base_upload, name)
    download = os.path.join(base_download, name)
    os.makedirs(upload, exist_ok=True)
    os.makedirs(download, exist_ok=True)
    # Guarantee empty PDF slot even if a previous crash reused a name.
    try:
        from mail.sender import wipe_folder_attachables
        wipe_folder_attachables(download)
        wipe_folder_attachables(upload, keep_name_contains=("layout", "template"))
    except Exception as e:
        _log(f"Worker slot wipe skipped: {e}")
    return upload, download


def _drop_worker_slot_dirs(*dirs: str) -> None:
    """Remove isolated _worker_* folders (HTML leftovers, JSON stubs, PDFs)."""
    try:
        from mail.sender import remove_worker_dir
    except Exception as e:
        _log(f"Worker folder cleanup unavailable: {e}")
        return
    seen = set()
    for directory in dirs:
        path = os.path.normpath(directory or "")
        if not path or path in seen:
            continue
        seen.add(path)
        try:
            if remove_worker_dir(path):
                _log(f"Removed worker folder: {path}")
        except Exception as e:
            _log(f"Could not remove worker folder {path}: {e}")


def _purge_stale_worker_dirs(
    base_upload: str,
    base_download: str,
    *,
    token: str = "",
    min_age_s: float = 600,
) -> None:
    """Remove leftover _worker_* folders (HTML + files + directory).

    token — if set, only this batch's slots (…_HHMMSS).
    min_age_s — skip folders newer than this (avoids killing an overlapping job).
    """
    import time

    now = time.time()
    seen = set()
    for base in (base_upload, base_download):
        if not base or not os.path.isdir(base):
            continue
        norm = os.path.normpath(base)
        if norm in seen:
            continue
        seen.add(norm)
        for name in os.listdir(base):
            if not name.startswith("_worker_"):
                continue
            if token and token not in name:
                continue
            path = os.path.join(base, name)
            if not os.path.isdir(path):
                continue
            if min_age_s > 0:
                try:
                    age = now - os.path.getmtime(path)
                except OSError:
                    age = min_age_s + 1
                if age < min_age_s:
                    continue
            _drop_worker_slot_dirs(path)


def _wipe_leftover_html(*directories: str) -> None:
    """SAP/Chrome sometimes dumps .html next to PDFs; those were never cleaned."""
    seen = set()
    for directory in directories:
        if not directory or not os.path.isdir(directory):
            continue
        norm = os.path.normpath(directory)
        if norm in seen:
            continue
        seen.add(norm)
        for name in os.listdir(directory):
            if not name.lower().endswith((".html", ".htm")):
                continue
            path = os.path.join(directory, name)
            if not os.path.isfile(path):
                continue
            try:
                os.remove(path)
                _log(f"Removed leftover HTML: {path}")
            except OSError as e:
                _log(f"Could not remove HTML {path}: {e}")


def _parallel_worker(payload: dict) -> dict:
    """Child-process entry: one inbox Excel → RPA → email (isolated folders)."""
    os.environ.setdefault("NO_PROXY", "*")
    os.environ.setdefault("no_proxy", "*")
    # Detach from parent mail-run context so this worker owns its Live card
    # (needed when we run in-process for a single file).
    from pipeline_progress import set_current_run
    set_current_run(None)

    from rpa.work_queue import claim_work

    rpa_id = payload["rpa_id"]
    path = payload.get("upload_file")
    label = payload.get("label") or f"RPA · {rpa_id}"
    work_id = payload.get("work_id")
    if work_id:
        claim_work(
            work_id,
            worker_pid=os.getpid(),
            chrome_port=payload.get("chrome_port"),
        )
    try:
        return run_rpa(
            rpa_id,
            upload_file=path,
            send_email=True,
            upload_dir=payload.get("upload_dir"),
            download_dir=payload.get("download_dir"),
            run_label=label,
            work_id=work_id,
            mail_job_id=payload.get("mail_job_id"),
            pipeline_run_id=payload.get("pipeline_run_id"),
        )
    except Exception as e:
        return {
            "rpa_id": rpa_id,
            "status": "error",
            "message": str(e),
            "upload_file": path,
            "work_id": work_id,
        }


def _chrome_profile_dir(index: int, token: str) -> str:
    root = os.path.join(config.BASE_DIR, "chrome-profile-rpa")
    path = os.path.join(root, f"w{index:02d}_{token}")
    os.makedirs(path, exist_ok=True)
    return path


def _read_worker_result(result_path: str, payload: dict, exit_code: int) -> dict:
    if result_path and os.path.isfile(result_path):
        try:
            with open(result_path, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {
        "rpa_id": payload.get("rpa_id"),
        "status": "error",
        "message": f"Worker exited {exit_code} with no result file",
        "upload_file": payload.get("upload_file"),
    }


def _start_worker_process(payload: dict):
    import subprocess
    import sys

    from rpa.hang_alert import register_worker, worker_log_path

    payload = dict(payload)
    upload_dir = payload.get("upload_dir") or config.BASE_DIR
    os.makedirs(upload_dir, exist_ok=True)
    result_path = os.path.join(upload_dir, "_worker_result.json")
    payload_path = os.path.join(upload_dir, "_worker_payload.json")
    payload["result_path"] = result_path
    payload["log_path"] = payload.get("log_path") or worker_log_path(
        payload.get("label") or "",
        payload.get("upload_file") or "",
    )
    with open(payload_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    env = os.environ.copy()
    env.setdefault("NO_PROXY", "*")
    env.setdefault("no_proxy", "*")
    env["PYTHONPATH"] = config.BASE_DIR + os.pathsep + env.get("PYTHONPATH", "")
    if payload.get("chrome_profile"):
        env["RPA_CHROME_PROFILE"] = payload["chrome_profile"]
    if payload.get("chrome_port"):
        env["RPA_CHROME_DEBUG_PORT"] = str(payload["chrome_port"])
    worker_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker.py")
    _log(f"Opening Chrome · {payload.get('label')}")
    popen_kwargs = {
        "cwd": config.BASE_DIR,
        "env": env,
    }
    if sys.platform == "win32":
        # Break away from the dashboard job object so a second browser is allowed.
        popen_kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        )
    proc = subprocess.Popen(
        [sys.executable, worker_py, "--payload-file", payload_path],
        **popen_kwargs,
    )
    register_worker({
        "pid": proc.pid,
        "chrome_port": payload.get("chrome_port"),
        "log_path": payload.get("log_path"),
        "label": payload.get("label"),
        "rpa_id": payload.get("rpa_id"),
        "upload_file": payload.get("upload_file"),
        "upload_dir": payload.get("upload_dir"),
        "download_dir": payload.get("download_dir"),
    })
    _log(
        f"Spawned worker PID {proc.pid} · chrome_port={payload.get('chrome_port')} · "
        f"profile={os.path.basename(payload.get('chrome_profile') or '-')} · "
        f"log={os.path.basename(payload.get('log_path') or '-')}"
    )
    return proc, payload, result_path


def trigger_for_mail_job(
    mail_job_id: str,
    upload_file: Optional[str] = None,
    upload_files: Optional[list] = None,
    pipeline_run_id: Optional[str] = None,
):
    """Run linked RPA tools for each downloaded mail Excel.

    Multiple inbox Excels run as separate Chrome processes (capped by
    config.RPA_PARALLEL_WORKERS, default 4). Each worker has its own Chrome
    profile + upload/PDF folders and Live card.

    One Excel with several SOs still becomes multiple PDFs on that worker's
    outgoing email.

    Each (rpa_id × file) is enqueued in rpa_work_items first — duplicates of
    an already succeeded/in-flight file are skipped without spawning Chrome.
    """
    import time

    from pipeline_progress import PipelineCancelled, check_cancelled, request_stop
    from rpa.work_queue import enqueue_or_skip

    linked = list_for_mail_job(mail_job_id)
    if not linked:
        return []

    files = [p for p in (upload_files or []) if p]
    if not files and upload_file:
        files = [upload_file]
    if not files:
        files = [None]

    workers = max(1, int(getattr(config, "RPA_PARALLEL_WORKERS", 4) or 4))
    results = []

    for rpa in linked:
        rpa_id = rpa["rpa_id"]
        base_upload, base_download = _resolve_rpa_folders(rpa)
        token = datetime.now().strftime("%H%M%S")
        _purge_stale_worker_dirs(base_upload, base_download)
        payloads = []
        for i, path in enumerate(files):
            enq = enqueue_or_skip(
                rpa_id,
                source_file=path,
                mail_job_id=mail_job_id,
                pipeline_run_id=pipeline_run_id,
            )
            if enq.get("skipped"):
                _log(
                    f"Skip duplicate {os.path.basename(path or '') or '(no file)'} "
                    f"for {rpa_id}: {enq.get('message')}"
                )
                results.append({
                    "rpa_id": rpa_id,
                    "status": "skipped_duplicate",
                    "message": enq.get("message") or "duplicate",
                    "work_id": enq.get("work_id"),
                    "upload_file": path,
                })
                continue

            chrome_profile = _chrome_profile_dir(i + 1, token)
            if path:
                w_upload, w_download = _worker_slot_dirs(base_upload, base_download, i + 1, token)
                label = (
                    f"RPA · {rpa.get('name') or rpa_id} · "
                    f"mail {i + 1}/{len(files)} · {os.path.basename(path)}"
                )
                _log(f"Queue mail file {i + 1}/{len(files)}: {os.path.basename(path)}")
            else:
                w_upload, w_download = base_upload, base_download
                label = f"RPA · {rpa.get('name') or rpa_id}"
            payloads.append({
                "rpa_id": rpa_id,
                "upload_file": path,
                "upload_dir": w_upload,
                "download_dir": w_download,
                "chrome_profile": chrome_profile,
                # Hardcoding 9330+i caused the parallel-run bind() errors —
                # two parallel RPAs (traffic_mx + traffic_da) collided on the
                # same port. The child also re-picks a free port on each
                # Chrome launch attempt, so this value is a starting hint.
                "chrome_port": _pick_free_port_runner(),
                "label": label,
                "work_id": enq.get("work_id"),
                "mail_job_id": mail_job_id,
                "pipeline_run_id": pipeline_run_id,
                "attempt": 1,
                "max_attempts": _worker_max_attempts(),
            })

        if not payloads:
            continue

        _log(
            f"===== RPA BATCH: {len(payloads)} Excel file(s) → "
            f"up to {workers} Chrome windows ====="
        )
        if len(payloads) == 1:
            _log(
                "Only 1 file was downloaded, so only 1 SAP Chrome will open. "
                "Need 2+ unread mail Excels for parallel windows."
            )

        if workers <= 1:
            serial_queue = list(payloads)
            while serial_queue:
                payload = serial_queue.pop(0)
                check_cancelled()
                if payload.get("chrome_profile"):
                    os.environ["RPA_CHROME_PROFILE"] = payload["chrome_profile"]
                # Let the child pick a fresh free port on each Chrome launch.
                os.environ.pop("RPA_CHROME_DEBUG_PORT", None)
                try:
                    result = _parallel_worker(payload)
                except PipelineCancelled as e:
                    results.append({
                        "rpa_id": rpa_id,
                        "status": "error",
                        "message": str(e),
                    })
                    raise
                except Exception as e:
                    result = {
                        "rpa_id": rpa_id,
                        "status": "error",
                        "message": str(e),
                        "trace": traceback.format_exc()[-500:],
                    }
                attempt = int(payload.get("attempt") or 1)
                max_attempts = int(payload.get("max_attempts")
                                   or _worker_max_attempts())
                msg = (
                    str(result.get("message") or "") + " "
                    + str(result.get("trace") or "")
                )
                if (
                    (result.get("status") or "").lower() in ("error", "failed")
                    and attempt < max_attempts
                    and _looks_transient(msg)
                ):
                    _log(
                        f"Serial worker attempt {attempt}/{max_attempts} "
                        f"failed transiently — retrying: "
                        f"{(result.get('message') or '').strip()[:200]}"
                    )
                    _kill_leftover_chrome_for_profile(
                        payload.get("chrome_profile") or ""
                    )
                    retry = dict(payload)
                    retry["attempt"] = attempt + 1
                    retry["chrome_port"] = _pick_free_port_runner()
                    retry["chrome_profile"] = _chrome_profile_dir(
                        attempt + 1,
                        datetime.now().strftime("%H%M%S_r"),
                    )
                    try:
                        from rpa.work_queue import requeue_for_retry
                        requeue_for_retry(
                            retry.get("work_id") or "",
                            attempt=retry["attempt"],
                            reason=(result.get("message") or "")[:400],
                        )
                    except Exception as e:
                        _log(f"Could not re-queue serial work item: {e}")
                    serial_queue.insert(0, retry)
                    continue
                results.append(result)
            _purge_stale_worker_dirs(
                base_upload, base_download, token=token, min_age_s=0
            )
            _wipe_leftover_html(base_upload, base_download)
            continue
        queue = list(payloads)
        active = []
        last_heartbeat = 0.0
        try:
            while queue or active:
                check_cancelled()
                while queue and len(active) < workers:
                    proc, payload, result_path = _start_worker_process(queue.pop(0))
                    active.append((proc, payload, result_path))
                    _log(f"Live workers now: {len(active)} / cap {workers}")
                still = []
                for proc, payload, result_path in active:
                    rc = proc.poll()
                    if rc is None:
                        still.append((proc, payload, result_path))
                        continue
                    result = _read_worker_result(result_path, payload, rc)
                    try:
                        from rpa.hang_alert import unregister_worker
                        unregister_worker(proc.pid)
                    except Exception:
                        pass
                    _log(
                        f"Worker PID {proc.pid} finished ({rc}) · "
                        f"{os.path.basename(payload.get('upload_file') or '')}"
                    )
                    attempt = int(payload.get("attempt") or 1)
                    max_attempts = int(payload.get("max_attempts")
                                       or _worker_max_attempts())
                    status = (result.get("status") or "").lower()
                    msg = str(result.get("message") or "") + " " + str(
                        result.get("trace") or ""
                    )
                    if (
                        status in ("error", "failed")
                        and attempt < max_attempts
                        and _looks_transient(msg)
                    ):
                        _log(
                            f"Worker attempt {attempt}/{max_attempts} failed "
                            f"transiently — retrying "
                            f"({os.path.basename(payload.get('upload_file') or '')}): "
                            f"{(result.get('message') or '').strip()[:200]}"
                        )
                        _kill_leftover_chrome_for_profile(
                            payload.get("chrome_profile") or ""
                        )
                        from rpa.work_queue import requeue_for_retry
                        retry_payload = dict(payload)
                        retry_payload["attempt"] = attempt + 1
                        retry_payload["chrome_port"] = _pick_free_port_runner()
                        # Fresh profile avoids any lingering lock files.
                        retry_payload["chrome_profile"] = _chrome_profile_dir(
                            attempt + 1,
                            datetime.now().strftime("%H%M%S_r"),
                        )
                        try:
                            requeue_for_retry(
                                retry_payload.get("work_id") or "",
                                attempt=retry_payload["attempt"],
                                reason=(result.get("message") or "")[:400],
                            )
                        except Exception as e:
                            _log(f"Could not re-queue work item: {e}")
                        queue.append(retry_payload)
                        continue
                    results.append(result)
                active = still
                now = time.time()
                if active and now - last_heartbeat >= 8:
                    last_heartbeat = now
                    _log(
                        "Still running in parallel: "
                        + ", ".join(
                            f"PID {p.pid}/{os.path.basename(pl.get('upload_file') or '')}"
                            for p, pl, _r in active
                        )
                    )
                if queue or active:
                    time.sleep(0.4)
        except PipelineCancelled:
            _log("Stop requested — closing remaining Chrome workers")
            request_stop("Stopped by user")
            for proc, payload, _result_path in active:
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    from rpa.hang_alert import unregister_worker
                    unregister_worker(proc.pid)
                except Exception:
                    pass
            raise
        finally:
            _purge_stale_worker_dirs(
                base_upload, base_download, token=token, min_age_s=0
            )
            _wipe_leftover_html(base_upload, base_download)
    return results
