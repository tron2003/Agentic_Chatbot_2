"""
Rotate USER_KEYS_SECRET: re-encrypt every saved API key (and the stored connections) with a new secret.

Users don't have to add their keys again. Steps:

    1. In .env (or Render's environment):
         USER_KEYS_SECRET_PREVIOUS=<the old secret>
         USER_KEYS_SECRET=<a new long random string>
    2. python scripts/rotate_keys.py --dry-run      # count what would change
       python scripts/rotate_keys.py                # re-encrypt
    3. Remove USER_KEYS_SECRET_PREVIOUS once it reports 0 left on the old secret.

The app also re-encrypts a key the first time it's used after step 1, so skipping
step 2 only means waiting until every user has chatted once. Never prints a key.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


async def run(dry_run: bool) -> int:
    from agentic_chatbot.services import app_settings, user_keys
    from agentic_chatbot.services.store import get_store, init_store

    ok, why = user_keys.available()
    if not ok:
        print(why)
        return 2
    await init_store()
    store = get_store()
    rows = await store.all_user_keys()
    counts = {"current": 0, "rotated": 0, "unreadable": 0}
    for row in rows:
        plain, stale = user_keys.decrypt_with_status(row["ciphertext"])
        if plain is None:
            counts["unreadable"] += 1
            print(f"  {row['user_id']} / {row['provider']}: no secret can read it (the user must add it again)")
            continue
        if not stale:
            counts["current"] += 1
            continue
        counts["rotated"] += 1
        if not dry_run:
            await store.set_user_key(row["user_id"], row["provider"], user_keys.encrypt(plain), plain[-4:],
                                     row.get("model") or "")
    verb = "would re-encrypt" if dry_run else "re-encrypted"
    print(f"Saved keys: {len(rows)} in all; {verb} {counts['rotated']}; already on the new secret {counts['current']}; "
          f"unreadable {counts['unreadable']}.")

    if app_settings.uses_database():
        status = "skipped (dry run)" if dry_run else await asyncio.to_thread(app_settings.reseal, "connections")
        print(f"Stored connections: {status}.")
    await store.close()
    left = 0 if not dry_run else counts["rotated"]
    print(f"Left on the old secret: {left}." + (" You can remove USER_KEYS_SECRET_PREVIOUS." if left == 0 else ""))
    return 1 if counts["unreadable"] else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Re-encrypt saved API keys with the current USER_KEYS_SECRET.")
    parser.add_argument("--dry-run", action="store_true", help="only count what would change")
    args = parser.parse_args(argv)
    if sys.platform == "win32":  # psycopg's async mode needs the selector loop on Windows
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())  # type: ignore[attr-defined]
    return asyncio.run(run(args.dry_run))


if __name__ == "__main__":
    raise SystemExit(main())
