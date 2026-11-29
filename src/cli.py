"""
The one command line for the whole tool.

    python -m src run CONFIG-FLAGS...      one site (every flag of src.main still works)
    python -m src run-all FOLDER-OR-FILES  every client site, one summary
    python -m src validate FOLDER-OR-FILES check configs without scraping anything
    python -m src history CONFIG           what the notebook remembers, run by run
    python -m src test-alert CONFIG        send a test message through the webhook

The older `python -m src.main --config ...` keeps working unchanged.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

from src.alerts import Alert, format_alert
from src.config import load_config
from src.fleet import (
    EXIT_FLEET_ATTENTION, FleetError, check_fleet, discover_configs, explain_error,
    format_summary, overall_code, run_fleet,
)
from src.main import EXIT_ALERT_ERROR, EXIT_CONFIG_ERROR, EXIT_OK, EXIT_STORE_ERROR, main as run_one
from src.notifier import NotifyError, load_signing_secret, load_webhook_url, send_webhook
from src.store import Store, StoreError

EXIT_INTERRUPTED = 130


# ---------------------------------------------------------------- validate

def cmd_validate(args) -> int:
    try:
        fleet = check_fleet(discover_configs(args.paths))
    except FleetError as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    for check in fleet.checks:
        if check.ok:
            print(f"OK        {check.path}  ({check.name})")
        else:
            print(f"INVALID   {check.path}")
            for error in check.errors:
                print(f"            - {error}")
        for warning in check.warnings:
            print(f"            warning: {warning}")
    for conflict in fleet.conflicts:
        print(f"CLASH     {conflict}")

    bad = sum(1 for c in fleet.checks if not c.ok)
    print(f"\nChecked {len(fleet.checks)} config(s): {len(fleet.checks) - bad} valid, {bad} invalid"
          f"{', ' + str(len(fleet.conflicts)) + ' clash(es) between configs' if fleet.conflicts else ''}.")
    return EXIT_OK if fleet.ok else EXIT_CONFIG_ERROR


# ----------------------------------------------------------------- run-all

def cmd_run_all(args) -> int:
    extra = [flag for flag, wanted in (("--no-alerts", args.no_alerts), ("--show-alert", args.show_alert),
                                       ("--no-track", args.no_track)) if wanted]
    started = time.monotonic()
    try:
        results = run_fleet(discover_configs(args.paths), output_dir=args.output_dir, extra_args=extra,
                            only=args.only or (), skip=args.skip or (), delay=args.delay)
    except FleetError as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    except KeyboardInterrupt:
        print("\nInterrupted. Sites that already finished keep their results.", file=sys.stderr)
        return EXIT_INTERRUPTED
    print("\n" + format_summary(results, time.monotonic() - started))
    return overall_code(results)


# ----------------------------------------------------------------- history

def _when(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return str(iso)


def _run_news(run: dict) -> str:
    if run["baseline"]:
        news = f"first run: {run['records_seen']} item(s) remembered"
    else:
        parts = [f"{run[k]} {k}" for k in ("changed", "new", "removed", "returned") if run[k]]
        news = " · ".join(parts) if parts else "no changes"
    return news if run["complete"] else f"{news} · incomplete or suspicious"


def cmd_history(args) -> int:
    try:
        model = load_config(args.config)
    except Exception as e:
        print(f"Config error: {explain_error(e)[0]}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    if model.tracking is None:
        print("This config has no tracking: block, so no history is kept.", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    database = Path(model.tracking.database)
    if not database.exists():
        print(f"No history yet: the notebook {database} does not exist. Run the tool once first.")
        return EXIT_OK
    try:
        with Store(database) as store:
            runs = store.list_runs(model.name, args.limit)
    except (StoreError, sqlite3.Error) as e:
        print(f"Notebook error: {e}", file=sys.stderr)
        return EXIT_STORE_ERROR
    if not runs:
        print(f"No runs recorded for '{model.name}' yet.")
        return EXIT_OK

    print(f"History for '{model.name}' (notebook {database}), newest first")
    print(f"  {'run':>4}  {'started (UTC)':<16}  {'pages':>5}  {'items':>5}  what happened")
    for run in runs:
        print(f"  {run['id']:>4}  {_when(run['started_at']):<16}  {run['pages_scraped']:>5}  "
              f"{run['records_seen']:>5}  {_run_news(run)}")
    return EXIT_OK


# -------------------------------------------------------------- test-alert

def cmd_test_alert(args) -> int:
    try:
        model = load_config(args.config)
    except Exception as e:
        print(f"Config error: {explain_error(e)[0]}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    settings = model.to_alert_settings()
    if settings is None:
        print("This config has no alerts: block, so there is nothing to test.", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    try:
        url = load_webhook_url(settings.url_env)
        secret = load_signing_secret(settings.secret_env)
    except NotifyError as e:
        print(f"Alert configuration error: {e}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    alert = Alert(
        kind="baseline", site=model.name, run_id=0,
        title=f"🔔 {model.name}: test alert",
        summary=("This is a test message from the monitoring robot. If you can read it, alerts "
                 "are working. Nothing has changed on the site."),
        problems=(), sections=(),
        counts={"new": 0, "changed": 0, "removed": 0, "returned": 0, "held_back_removals": 0},
    )
    payload = format_alert(alert, settings.format)
    if settings.format == "generic":                # receivers must be able to tell a test from a real run
        payload["event"], payload["kind"] = "monitor.test", "test"

    result = send_webhook(url, payload, secret=secret, timeout=settings.timeout_seconds,
                          max_attempts=settings.max_attempts)
    if result.sent:
        print(f"Test alert sent ({settings.format}, HTTP {result.status}). Look for it in the channel.")
        return EXIT_OK
    print(f"Test alert failed: {result.error}", file=sys.stderr)
    return EXIT_ALERT_ERROR


# ------------------------------------------------------------------ parser

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src",
        description="Monitor client websites: extract, remember, export, alert.",
        epilog=("Exit codes of one run: 0 ok, 1 config, 2 aborted, 3 partial, 4 suspicious, "
                f"5 notebook, 6 export, 7 alert. run-all returns {EXIT_FLEET_ATTENTION} if any site "
                "needs attention."),
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="command")

    sub.add_parser("run", add_help=False,
                   help="run one site (takes every flag of the single-site command; try: run --help)")

    run_all = sub.add_parser("run-all", help="run every client site and print one summary")
    run_all.add_argument("paths", nargs="+", metavar="PATH", help="config files and/or folders of configs")
    run_all.add_argument("--output-dir", default="data", help="where each site's JSON goes (default: data)")
    run_all.add_argument("--only", action="append", metavar="NAME",
                         help="run only this site (file name or site name); repeatable")
    run_all.add_argument("--skip", action="append", metavar="NAME", help="leave this site out; repeatable")
    run_all.add_argument("--delay", type=float, default=0.0, metavar="SECONDS",
                         help="pause between sites (default: 0)")
    run_all.add_argument("--no-alerts", action="store_true", help="send no alerts for any site")
    run_all.add_argument("--show-alert", action="store_true", help="preview alerts, send none")
    run_all.add_argument("--no-track", action="store_true", help="scrape only, do not touch any notebook")
    run_all.set_defaults(func=cmd_run_all)

    validate = sub.add_parser("validate", help="check configs without scraping or sending anything")
    validate.add_argument("paths", nargs="+", metavar="PATH", help="config files and/or folders of configs")
    validate.set_defaults(func=cmd_validate)

    history = sub.add_parser("history", help="show the notebook's run history for one site")
    history.add_argument("config", help="the site's YAML config")
    history.add_argument("--limit", type=int, default=10, help="how many runs to show (default: 10)")
    history.set_defaults(func=cmd_history)

    test_alert = sub.add_parser("test-alert", help="send a test message through the configured webhook")
    test_alert.add_argument("config", help="the site's YAML config")
    test_alert.set_defaults(func=cmd_test_alert)
    return parser


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["run"]:                         # hand over untouched: src.main has its own flags and help
        return run_one(argv[1:])
    args = build_parser().parse_args(argv)
    if getattr(args, "limit", 1) < 1:
        print("Error: --limit must be at least 1", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    if getattr(args, "delay", 0) < 0:
        print("Error: --delay cannot be negative", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    return args.func(args)