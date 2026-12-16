"""
Run the load test in stages (5, 10 and 20 users by default) and summarise them in one table.

    pip install -r requirements-load.txt
    $env:REITTIA_EMAIL = "loadtest@example.com"          # asked for the password once
    python scripts/loadtest/run_stages.py --host https://reittia.onrender.com
    python scripts/loadtest/run_stages.py --users 5 10 --minutes 2

Each stage is a separate headless Locust run with its own throwaway project; there's a pause between stages
so the per-minute limits start fresh. Locust's CSVs go to ``workspace/loadtest/<time>/stage_<users>_*.csv``
and the summary to ``summary.md`` next to them.

Watch the service's memory in the Render dashboard (Metrics) while it runs: Locust can't see it.

A normal account gets 100 messages a day (``QUOTA_MESSAGES_PER_DAY``); the default stages send about 105, so
the last minutes of the 20-user stage may be refused with "quota". Those show as LIMIT rows, not as slowness.
"""

from __future__ import annotations

import argparse
import csv
import getpass
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent))

from live_session import EMAIL_ENV, KEY_ENV, PASSWORD_ENV, _dotenv  # noqa: E402


def _ms(row: dict[str, str], col: str) -> float | None:
    value = row.get(col, "")
    try:
        return float(value) / 1000 if value not in ("", "N/A") else None
    except ValueError:
        return None


def summarise(rows: list[dict[str, str]]) -> dict[str, Any]:
    """One stage, from Locust's ``*_stats.csv`` rows (Type, Name, Request Count, Failure Count, 50%, 95%)."""
    out: dict[str, Any] = {"turns": 0, "failed": 0, "ttft": {}, "full": {}, "fallbacks": {}, "limits": {},
                           "routes": {}, "rps": None}
    for row in rows:
        kind, name = row.get("Type", ""), row.get("Name", "")
        count, failed = int(row.get("Request Count") or 0), int(row.get("Failure Count") or 0)
        if kind == "POST" and name.startswith("chat:"):
            out["turns"] += count
            out["failed"] += failed
        elif kind == "TTFT":
            out["ttft"][name] = (_ms(row, "50%"), _ms(row, "95%"), count)
        elif kind == "FULL":
            out["full"][name] = (_ms(row, "50%"), _ms(row, "95%"), count - failed)
        elif kind == "FALLBACK":
            out["fallbacks"][name] = count
        elif kind == "LIMIT":
            out["limits"][name] = count
        elif kind == "ROUTE":
            out["routes"][name] = count
        elif name == "Aggregated":
            try:
                out["rps"] = round(float(row.get("Requests/s") or 0), 3)
            except ValueError:
                pass
    return out


def _fmt(pair: tuple[float | None, float | None, int] | None) -> str:
    if not pair or pair[0] is None:
        return "-"
    p50, p95, _ = pair
    return f"{p50:.2f} / {p95:.2f} s"


def render(host: str, stages: dict[int, dict[str, Any]], minutes: float) -> str:
    lines = [f"# Load test: {host}", "", f"{time.strftime('%Y-%m-%d %H:%M')}, {minutes:g} min per stage, "
             "one turn per user every 45-75 s (chat 6 : documents 3 : web 1).", "",
             "| users | turns | failed | 429 | first token p50 / p95 | full answer p50 / p95 | "
             "documents full p50 / p95 | fallbacks |",
             "|---|---|---|---|---|---|---|---|"]
    for users, s in sorted(stages.items()):
        limits = sum(s["limits"].values())
        fallbacks = ", ".join(f"{k} {v}" for k, v in sorted(s["fallbacks"].items())) or "0"
        lines.append(f"| {users} | {s['turns']} | {s['failed']} | {limits} | {_fmt(s['ttft'].get('chat'))} | "
                     f"{_fmt(s['full'].get('chat'))} | {_fmt(s['full'].get('rag'))} | {fallbacks} |")
    lines += ["", "Routing (asked -> routed):", ""]
    for users, s in sorted(stages.items()):
        routes = ", ".join(f"{k} {v}" for k, v in sorted(s["routes"].items())) or "-"
        lines.append(f"- {users} users: {routes}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Locust load test at several user counts.")
    parser.add_argument("--host", default="https://reittia.onrender.com")
    parser.add_argument("--users", type=int, nargs="+", default=[5, 10, 20])
    parser.add_argument("--minutes", type=float, default=3)
    parser.add_argument("--pause", type=int, default=75, help="seconds between stages")
    parser.add_argument("--out", default="", help="folder for the CSVs (default workspace/loadtest/<time>)")
    args = parser.parse_args(argv)

    env = dict(os.environ)
    for name, value in _dotenv().items():  # REITTIA_* from .env when not set in the shell
        if value and not env.get(name):
            env[name] = value
    if not env.get(KEY_ENV):
        if not env.get(EMAIL_ENV):
            print(f"Set {EMAIL_ENV} (a test account) or {KEY_ENV} first.", file=sys.stderr)
            return 2
        if not env.get(PASSWORD_ENV):
            env[PASSWORD_ENV] = getpass.getpass(f"Password for {env[EMAIL_ENV]}: ")

    out = Path(args.out) if args.out else ROOT / "workspace" / "loadtest" / time.strftime("%Y%m%d-%H%M")
    out.mkdir(parents=True, exist_ok=True)
    stages: dict[int, dict[str, Any]] = {}
    for i, users in enumerate(args.users):
        if i:
            print(f"Pausing {args.pause} s so the per-minute limits start fresh…", flush=True)
            time.sleep(args.pause)
        prefix = out / f"stage_{users}"
        print(f"Stage {i + 1}/{len(args.users)}: {users} users for {args.minutes:g} min…", flush=True)
        cmd = [sys.executable, "-m", "locust", "-f", str(HERE / "locustfile.py"), "--host", args.host,
               "--headless", "-u", str(users), "-r", str(users), "--run-time", f"{int(args.minutes * 60)}s",
               "--stop-timeout", "120", "--csv", str(prefix), "--only-summary"]
        subprocess.run(cmd, env=env, check=False)
        stats = prefix.with_name(prefix.name + "_stats.csv")
        if stats.exists():
            with stats.open(newline="", encoding="utf-8") as fh:
                stages[users] = summarise(list(csv.DictReader(fh)))
        else:
            print(f"  no results ({stats.name} missing)", file=sys.stderr)

    report = render(args.host, stages, args.minutes)
    (out / "summary.md").write_text(report, encoding="utf-8")
    print("\n" + report)
    print(f"CSV files and summary.md are in {out}")
    return 0 if stages else 1


if __name__ == "__main__":
    raise SystemExit(main())
