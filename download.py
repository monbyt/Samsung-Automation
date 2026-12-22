"""
Downloads the latest matching email attachment from W1 mail.
Thin wrapper around mail.reader for backward compatibility.
"""
import os

os.environ["NO_PROXY"] = "*"
os.environ["no_proxy"] = "*"

def _use_pop3() -> bool:
    try:
        from mail.settings_db import get_setting
        if (get_setting("pop3_enabled", "") or "").strip().lower() in ("1", "true", "yes", "on"):
            return True
    except Exception:
        pass
    return (os.environ.get("USE_POP3_MAIL", "") or "").strip().lower() in ("1", "true", "yes", "on")


if _use_pop3():
    from mail.pop3_reader import download_latest
else:
    from mail.reader import download_latest

if __name__ == "__main__":
    path = download_latest()
    print(f"Saved: {path}")
