"""
The one command line for the whole tool.

    python -m src run CONFIG-FLAGS...      one site (every flag of src.main still works)
    python -m src run-all FOLDER-OR-FILES  every client site, one summary
    python -m src validate FOLDER-OR-FILES check configs without scraping anything
    python -m src status FOLDER-OR-FILES   is every site running on time? (reads the run log)
    python -m src history CONFIG           what the notebook remembers, run by run
    python -m src ci-env / state-check     helpers for scheduled runs on a fresh machine (see deploy/)
    python -m src test-alert CONFIG        send a test message through the webhook
    python -m src save-session CONFIG      log in once, by hand, so later runs can reuse that login (authorized accounts only)

The older `python -m src.main --config ...` keeps working unchanged.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.alerts import Alert, format_alert
from src.browser import capture_session
from src.ci import (
    NAME_PATTERN,
    check_state,
    parse_env_block,
    referenced_names,
    write_github_env,
)
from src.demo import DemoError, run_demo
from src.config import load_config
from src.fleet import (
    EXIT_CRASHED,
    EXIT_FLEET_ATTENTION,
    FleetError,
    check_fleet,
    discover_configs,
    explain_error,
    format_summary,
    overall_code,
    run_fleet,
)
from src.heartbeat import build_heartbeat
from src.main import (
    EXIT_ALERT_ERROR,
    EXIT_CONFIG_ERROR,
    EXIT_OK,
    EXIT_STORE_ERROR,
    main as run_one,
)
from src.notifier import (
    NotifyError,
    load_signing_secret,
    load_webhook_url,
    send_webhook,
)
from src.oncall import (
    OPS_FORMATS,
    build_ops_alert,
    lines_from_results,
    lines_from_status,
    ops_url,
    ping_url,
    send_ops_alert,
    send_ping,
)
from src.runlog import (
    INVALID,
    SiteStatus,
    append_records,
    make_record,
    read_records,
    site_status,
)
from src.store import Store, StoreError

EXIT_INTERRUPTED = 130
DEFAULT_MAX_AGE_HOURS = 36.0


def _now() -> datetime:
    """The current time (UTC). A function so tests can move the clock."""
    return datetime.now(timezone.utc)


def _ops_target(args):
    """(url, None) or (None, error text). url is None when no on-call webhook was asked for."""
    if not args.ops_webhook_env:
        return None, None
    try:
        return ops_url(args.ops_webhook_env), None
    except NotifyError as e:
        return None, f"Operator alert configuration error: {e}"


def _ping_target(args):
    """(url, None) or (None, error text). url is None when no ping was asked for."""
    if not args.ping_env:
        return None, None
    try:
        return ping_url(args.ping_env), None
    except NotifyError as e:
        return None, f"Ping configuration error: {e}"


def _tell_operator(args, url, headline, summary, lines) -> None:
    """Send the on-call message. Failure is reported but never changes the exit code."""
    result = send_ops_alert(
        build_ops_alert(headline, summary, lines), args.ops_format, url
    )
    if result.sent:
        print("On-call alert sent.")
    else:
        print(f"On-call alert could not be delivered: {result.error}", file=sys.stderr)


# ---------------------------------------------------------------- validate


def cmd_validate(args) -> int:
    try:
        fleet = check_fleet(discover_configs(args.paths), state_dir=args.state_dir)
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
    print(
        f"\nChecked {len(fleet.checks)} config(s): {len(fleet.checks) - bad} valid, {bad} invalid"
        f"{', ' + str(len(fleet.conflicts)) + ' clash(es) between configs' if fleet.conflicts else ''}."
    )
    return EXIT_OK if fleet.ok else EXIT_CONFIG_ERROR


# ----------------------------------------------------------------- run-all


def cmd_run_all(args) -> int:
    extra = [
        flag
        for flag, wanted in (
            ("--no-alerts", args.no_alerts),
            ("--show-alert", args.show_alert),
            ("--no-track", args.no_track),
        )
        if wanted
    ]
    previewing = args.no_alerts or args.show_alert
    url = None
    if (
        args.ops_webhook_env and not previewing
    ):  # check it BEFORE scraping, like a client webhook
        url, problem = _ops_target(args)
        if problem:
            print(problem, file=sys.stderr)
            return EXIT_CONFIG_ERROR
    ping = None
    if args.ping_env and not previewing:
        ping, problem = _ping_target(args)
        if problem:
            print(problem, file=sys.stderr)
            return EXIT_CONFIG_ERROR
    log_path = (
        None if args.no_log else Path(args.log or Path(args.output_dir) / "runs.jsonl")
    )
    warned = []

    def log_result(result):  # one line per site, written the moment it finishes
        if log_path is None:
            return
        try:
            append_records(log_path, [make_record(result, _now())])
        except OSError as e:
            if not warned:
                warned.append(True)
                print(
                    f"Warning: could not write the run log {log_path}: {e}",
                    file=sys.stderr,
                )

    started = time.monotonic()
    try:
        results = run_fleet(
            discover_configs(args.paths),
            output_dir=args.output_dir,
            extra_args=extra,
            only=args.only or (),
            skip=args.skip or (),
            delay=args.delay,
            on_result=log_result,
            state_dir=args.state_dir,
        )
    except FleetError as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    except KeyboardInterrupt:
        print(
            "\nInterrupted. Sites that already finished keep their results.",
            file=sys.stderr,
        )
        return EXIT_INTERRUPTED
    print("\n" + format_summary(results, time.monotonic() - started))
    code = overall_code(results)

    # The dead-man's switch: "the robot finished a run", whatever the sites' results. A service outside
    # GitHub alarms when these pings STOP, which is the one failure nothing inside can report.
    if args.ping_env and previewing:
        print("Ping skipped (--no-alerts / --show-alert).")
    elif ping is not None:
        sent = send_ping(ping, len(results), sum(1 for r in results if r.code != 0))
        if sent.sent:
            print("Ping sent (the robot finished a run).")
        else:
            print(f"Ping could not be delivered: {sent.error}", file=sys.stderr)

    if args.ops_webhook_env and previewing:
        print("On-call alert skipped (--no-alerts / --show-alert).")
    elif url is not None and code != 0:
        entries = []
        if log_path is not None:
            try:
                entries = read_records(log_path).entries
            except OSError:
                pass  # streaks are a bonus; the alert still goes out
        bad = sum(1 for r in results if r.code != 0)
        _tell_operator(
            args,
            url,
            f"⚠️ Monitoring: {bad} of {len(results)} site(s) need attention",
            "These sites did not finish cleanly in the last fleet run.",
            lines_from_results(results, entries),
        )
    return code


# ------------------------------------------------------------ scheduled runs


def cmd_ci_env(args) -> int:
    """Hand secrets to the later steps of a scheduled run: masked in the logs, only names the configs use."""
    if not NAME_PATTERN.fullmatch(args.from_env):
        print(
            "Error: --from-env must be the NAME of an environment variable",
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR
    text = os.environ.get(args.from_env, "")
    if not text.strip():
        print(
            f"Error: the environment variable {args.from_env} is empty or not set. In GitHub, check that "
            "the secret exists and that the workflow passes it in env:.",
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR
    allowed = set(args.allow or ())
    referenced = set()
    if args.configs:
        try:
            referenced = referenced_names(
                check_fleet(discover_configs(args.configs)).checks
            )
        except FleetError as e:
            print(f"Error: {e}", file=sys.stderr)
            return EXIT_CONFIG_ERROR
        allowed |= referenced
    if not allowed:
        print(
            "Error: give --configs (recommended) or --allow, so that only expected names are accepted",
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR

    block = parse_env_block(text, allowed=allowed)
    if block.errors:
        for error in block.errors:
            print(f"Error: {error}", file=sys.stderr)
        print("Nothing was exported.", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    names = [name for name, _ in block.pairs]
    for name in sorted(referenced - set(names)):
        print(
            f"warning: {name} is used by a config but is not in the secret; that client's alerts "
            "will refuse to start",
            file=sys.stderr,
        )
    if args.check_only:
        print(
            f"Checked {len(names)} variable(s): {', '.join(names)}. Nothing was exported."
        )
        return EXIT_OK
    env_file = args.github_env or os.environ.get("GITHUB_ENV")
    if not env_file:
        print(
            "Error: GITHUB_ENV is not set. This command is meant to run inside GitHub Actions "
            "(use --check-only to test your secret block on your own computer).",
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR
    write_github_env(block.pairs, env_file)
    print(
        f"Exported {len(names)} variable(s) (values are masked in the logs): {', '.join(names)}"
    )
    return EXIT_OK


def cmd_state_check(args) -> int:
    root = Path(args.path)
    if not root.is_dir():
        print(f"Error: state folder not found: {root}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    report = check_state(root, log_name=args.log_name)
    if not report.files:
        print("Nothing to check yet (a first run has no notebooks).")
        return EXIT_OK
    for item in report.files:
        print(f"  {item.status:<8}  {item.path}  {item.note}".rstrip())
    if not report.ok:
        print(
            "\nDo NOT save this state: a damaged notebook would poison every later run.",
            file=sys.stderr,
        )
        return EXIT_STORE_ERROR
    print("\nState is safe to save.")
    return EXIT_OK


# ------------------------------------------------------------------ status


def cmd_status(args) -> int:
    url, problem = _ops_target(args)
    if problem:
        print(problem, file=sys.stderr)
        return EXIT_CONFIG_ERROR
    try:
        fleet = check_fleet(discover_configs(args.paths))
    except FleetError as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    try:
        log = read_records(args.log)
    except OSError as e:
        print(f"Run log error: {e}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    now, max_age = _now(), timedelta(hours=args.max_age_hours)
    rows = []
    for check in fleet.checks:
        if check.ok:
            rows.append(
                site_status(check.path.stem, check.label, log.entries, now, max_age)
            )
        else:
            rows.append(
                SiteStatus(check.path.stem, check.label, INVALID, check.errors[0])
            )

    print(
        f"Fleet status (log: {args.log}; a site is stale after {args.max_age_hours:g} h)"
    )
    width = max(len(r.site) for r in rows)
    for row in rows:
        print(f"  {row.state:<9}  {row.site:<{width}}  {row.note}".rstrip())
    if log.skipped:
        print(f"  (ignored {log.skipped} unreadable line(s) in the run log)")
    bad = [r for r in rows if not r.healthy]
    print(
        "\nResult: every site is healthy."
        if not bad
        else f"\nResult: {len(bad)} of {len(rows)} site(s) need attention."
    )

    if url is not None and bad:
        _tell_operator(
            args,
            url,
            f"⚠️ Health check: {len(bad)} of {len(rows)} site(s) need attention",
            "The run log shows trouble. A STALE site means the robot may have stopped.",
            lines_from_status(rows),
        )
    return EXIT_OK if not bad else EXIT_FLEET_ATTENTION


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
        parts = [
            f"{run[k]} {k}" for k in ("changed", "new", "removed", "returned") if run[k]
        ]
        news = " · ".join(parts) if parts else "no changes"
    return news if run["complete"] else f"{news} · incomplete or suspicious"


def cmd_history(args) -> int:
    try:
        model = load_config(args.config)
    except Exception as e:
        print(f"Config error: {explain_error(e)[0]}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    if model.tracking is None:
        print(
            "This config has no tracking: block, so no history is kept.",
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR

    database = Path(model.tracking.database)
    if not database.exists():
        print(
            f"No history yet: the notebook {database} does not exist. Run the tool once first."
        )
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
    print(
        f"  {'run':>4}  {'started (UTC)':<16}  {'pages':>5}  {'items':>5}  what happened"
    )
    for run in runs:
        print(
            f"  {run['id']:>4}  {_when(run['started_at']):<16}  {run['pages_scraped']:>5}  "
            f"{run['records_seen']:>5}  {_run_news(run)}"
        )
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
        print(
            "This config has no alerts: block, so there is nothing to test.",
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR
    try:
        url = load_webhook_url(settings.url_env)
        secret = load_signing_secret(settings.secret_env)
    except NotifyError as e:
        print(f"Alert configuration error: {e}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    if args.heartbeat:  # show the client what the weekly message looks like
        sample = {
            "checks": 7,
            "problem_checks": 0,
            "items": 120,
            "new": 2,
            "changed": 1,
            "removed": 0,
            "returned": 0,
        }
        beat = build_heartbeat(model.name, 0, sample, _now() - timedelta(days=7))
        alert = replace(
            beat,
            title=f"{beat.title} (test)",
            summary="This is a TEST of the weekly check-in message; the numbers are an "
            "example. " + beat.summary,
        )
    else:
        alert = Alert(
            kind="baseline",
            site=model.name,
            run_id=0,
            title=f"🔔 {model.name}: test alert",
            summary=(
                "This is a test message from the monitoring robot. If you can read it, alerts "
                "are working. Nothing has changed on the site."
            ),
            problems=(),
            sections=(),
            counts={
                "new": 0,
                "changed": 0,
                "removed": 0,
                "returned": 0,
                "held_back_removals": 0,
            },
        )
    payload = format_alert(alert, settings.format)
    if (
        settings.format == "generic"
    ):  # receivers must be able to tell a test from a real run
        payload["event"], payload["kind"] = "monitor.test", "test"

    result = send_webhook(
        url,
        payload,
        secret=secret,
        timeout=settings.timeout_seconds,
        max_attempts=settings.max_attempts,
    )
    if result.sent:
        print(
            f"Test alert sent ({settings.format}, HTTP {result.status}). Look for it in the channel."
        )
        return EXIT_OK
    print(f"Test alert failed: {result.error}", file=sys.stderr)
    return EXIT_ALERT_ERROR


# -------------------------------------------------------------------- demo


def cmd_demo(args) -> int:
    try:
        return run_demo(
            args.output, fmt=args.format, force=args.force, show_output=args.show_output
        )
    except DemoError as e:
        print(f"Demo error: {e}", file=sys.stderr)
        return EXIT_CONFIG_ERROR


# ------------------------------------------------------------ save-session

def cmd_save_session(args) -> int:
    """Open a visible browser so the operator can log in by hand, then save that login for later runs."""
    if not Path(args.config).is_file():
        print(f"Error: config file not found: {args.config}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    try:
        capture_session(args.config)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return EXIT_INTERRUPTED
    except (ValueError, OSError) as exc:       # a config problem, or the saved file could not be written
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    except Exception as exc:                    # the browser could not open (for example, no display)
        reason = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        print(f"Error: could not open the browser: {reason}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    return EXIT_OK


# ------------------------------------------------------------------ parser


def _add_ops_arguments(parser) -> None:
    parser.add_argument(
        "--ops-webhook-env",
        metavar="NAME",
        help="NAME of the environment variable holding YOUR OWN webhook URL; "
        "you are messaged when a site needs attention (never put the URL here)",
    )
    parser.add_argument(
        "--ops-format",
        choices=OPS_FORMATS,
        default="slack",
        help="message format for your own webhook (default: slack)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src",
        description="Monitor client websites: extract, remember, export, alert.",
        epilog=(
            "Exit codes of one run: 0 ok, 1 config, 2 aborted, 3 partial, 4 suspicious, "
            f"5 notebook, 6 export, 7 alert. run-all returns {EXIT_FLEET_ATTENTION} if any site "
            f"needs attention (a site that crashed unexpectedly shows as {EXIT_CRASHED} in the summary "
            f"and the run log) and {EXIT_INTERRUPTED} after Ctrl-C."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="command")

    sub.add_parser(
        "run",
        add_help=False,
        help="run one site (takes every flag of the single-site command; try: run --help)",
    )

    run_all = sub.add_parser(
        "run-all", help="run every client site and print one summary"
    )
    run_all.add_argument(
        "paths",
        nargs="+",
        metavar="PATH",
        help="config files and/or folders of configs",
    )
    run_all.add_argument(
        "--output-dir",
        default="data",
        help="where each site's JSON goes (default: data)",
    )
    run_all.add_argument(
        "--only",
        action="append",
        metavar="NAME",
        help="run only this site (file name or site name); repeatable",
    )
    run_all.add_argument(
        "--skip",
        action="append",
        metavar="NAME",
        help="leave this site out; repeatable",
    )
    run_all.add_argument(
        "--delay",
        type=float,
        default=0.0,
        metavar="SECONDS",
        help="pause between sites (default: 0)",
    )
    run_all.add_argument(
        "--no-alerts", action="store_true", help="send no alerts for any site"
    )
    run_all.add_argument(
        "--show-alert", action="store_true", help="preview alerts, send none"
    )
    run_all.add_argument(
        "--no-track", action="store_true", help="scrape only, do not touch any notebook"
    )
    run_all.add_argument(
        "--state-dir",
        metavar="DIR",
        help="scheduled runs: refuse any site whose notebook is NOT under this folder "
        "(a fresh machine would forget it)",
    )
    run_all.add_argument(
        "--ping-env",
        metavar="NAME",
        help="NAME of the environment variable holding a dead-man's-switch URL "
        "(for example a healthchecks.io ping URL); pinged after every finished run",
    )
    run_all.add_argument(
        "--log", metavar="FILE", help="the run log (default: <output-dir>/runs.jsonl)"
    )
    run_all.add_argument(
        "--no-log", action="store_true", help="do not write the run log"
    )
    _add_ops_arguments(run_all)
    run_all.set_defaults(func=cmd_run_all)

    status = sub.add_parser(
        "status", help="is every site running on time? (reads the run log)"
    )
    status.add_argument(
        "paths",
        nargs="+",
        metavar="PATH",
        help="config files and/or folders of configs",
    )
    status.add_argument(
        "--log",
        default="data/runs.jsonl",
        metavar="FILE",
        help="the run log to read (default: data/runs.jsonl)",
    )
    status.add_argument(
        "--max-age-hours",
        type=float,
        default=DEFAULT_MAX_AGE_HOURS,
        metavar="H",
        help=f"a site with no run for longer than this is STALE (default: {DEFAULT_MAX_AGE_HOURS:g})",
    )
    _add_ops_arguments(status)
    status.set_defaults(func=cmd_status)

    validate = sub.add_parser(
        "validate", help="check configs without scraping or sending anything"
    )
    validate.add_argument(
        "paths",
        nargs="+",
        metavar="PATH",
        help="config files and/or folders of configs",
    )
    validate.add_argument(
        "--state-dir",
        metavar="DIR",
        help="scheduled runs: also require every notebook to live under this folder",
    )
    validate.set_defaults(func=cmd_validate)

    ci_env = sub.add_parser(
        "ci-env", help="export secrets to the later steps of a scheduled run (masked)"
    )
    ci_env.add_argument(
        "--from-env",
        required=True,
        metavar="NAME",
        help="NAME of the environment variable holding lines of NAME=value",
    )
    ci_env.add_argument(
        "--configs",
        nargs="+",
        metavar="PATH",
        help="accept only the variable names these configs use (recommended)",
    )
    ci_env.add_argument(
        "--allow",
        action="append",
        metavar="NAME",
        help="also accept this name; repeatable",
    )
    ci_env.add_argument(
        "--github-env",
        metavar="FILE",
        help="the file GitHub reads exports from (default: $GITHUB_ENV)",
    )
    ci_env.add_argument(
        "--check-only",
        action="store_true",
        help="check the secret block, export nothing",
    )
    ci_env.set_defaults(func=cmd_ci_env)

    state_check = sub.add_parser(
        "state-check", help="inspect the state folder before it is saved"
    )
    state_check.add_argument(
        "path", metavar="DIR", help="the state folder (notebooks and the run log)"
    )
    state_check.add_argument(
        "--log-name",
        default="runs.jsonl",
        help="the run log's file name (default: runs.jsonl)",
    )
    state_check.set_defaults(func=cmd_state_check)

    history = sub.add_parser(
        "history", help="show the notebook's run history for one site"
    )
    history.add_argument("config", help="the site's YAML config")
    history.add_argument(
        "--limit", type=int, default=10, help="how many runs to show (default: 10)"
    )
    history.set_defaults(func=cmd_history)

    test_alert = sub.add_parser(
        "test-alert", help="send a test message through the configured webhook"
    )
    test_alert.add_argument("config", help="the site's YAML config")
    test_alert.add_argument(
        "--heartbeat",
        action="store_true",
        help="send a sample of the weekly check-in message instead",
    )
    test_alert.set_defaults(func=cmd_test_alert)

    demo = sub.add_parser(
        "demo", help="run a five-scene offline demo showing the full workflow"
    )
    demo.add_argument(
        "--output",
        default="demo-output",
        metavar="DIR",
        help="where demo files go (default: demo-output)",
    )
    demo.add_argument(
        "--format",
        choices=["slack", "discord", "generic"],
        default="slack",
        help="alert format to demonstrate (default: slack)",
    )
    demo.add_argument(
        "--force", action="store_true", help="overwrite an existing demo-output folder"
    )
    demo.add_argument(
        "--show-output", action="store_true", help="print generated alert payloads"
    )
    demo.set_defaults(func=cmd_demo)

    save_session = sub.add_parser(
        "save-session",
        help="log in once by hand and save the session (only for accounts you are authorized to use)",
    )
    save_session.add_argument("config", metavar="CONFIG", help="the site's YAML file (needs a session: block)")
    save_session.set_defaults(func=cmd_save_session)
    return parser


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["run"]:  # hand over untouched: src.main has its own flags and help
        return run_one(argv[1:])
    args = build_parser().parse_args(argv)
    if getattr(args, "limit", 1) < 1:
        print("Error: --limit must be at least 1", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    if getattr(args, "max_age_hours", 1) <= 0:
        print("Error: --max-age-hours must be more than 0", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    if getattr(args, "delay", 0) < 0:
        print("Error: --delay cannot be negative", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    return args.func(args)