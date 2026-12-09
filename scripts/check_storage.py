"""
Check the configured file storage end to end: save, list, read back and delete one small file.

    python scripts/check_storage.py

With FILE_STORAGE=supabase this proves the URL, the secret key and the bucket
work before you deploy. It prints timings, never the key.
"""

from __future__ import annotations

import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def main() -> int:
    from agentic_chatbot.core.settings import get_settings
    from agentic_chatbot.services.file_storage import get_file_storage

    try:
        storage = get_file_storage()
    except Exception as exc:  # noqa: BLE001
        print("Storage isn't configured:", getattr(exc, "public_message", None) or exc)
        return 1
    where = f"bucket '{get_settings().supabase_bucket}'" if storage.backend == "supabase" else "workspace folder"
    print(f"Backend: {storage.backend} ({where})")
    key = f"healthcheck/probe-{uuid.uuid4().hex[:8]}.txt"
    payload = b"reittia storage check"
    steps: list[tuple[str, float]] = []

    def timed(name: str, fn, *args):
        started = time.monotonic()
        result = fn(*args)
        steps.append((name, time.monotonic() - started))
        return result

    try:
        timed("save", storage.put, key, payload, "text/plain")
        listed = timed("list", storage.list, "healthcheck")
        back = timed("read", storage.get, key)
        timed("delete", storage.delete, [key])
    except Exception as exc:  # noqa: BLE001
        print("FAILED:", exc)
        return 1
    ok = key in listed and back == payload and storage.get(key) is None
    print("  " + "  ".join(f"{name} {secs * 1000:.0f} ms" for name, secs in steps))
    print("OK: saved, listed, read back and deleted a test file." if ok else "FAILED: the file didn't round-trip.")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
