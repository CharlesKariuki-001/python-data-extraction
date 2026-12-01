
"""
CLI entry point: run an extraction job from a YAML config file.

Usage:
    python -m src.main --config configs/quotes_demo.yaml --output data/quotes.json

If the config has a `tracking:` block, every run is also compared with
the robot's notebook (a small SQLite file) and a change report is
printed: what is new, what changed, what disappeared.

    python -m src.main --config configs/example_price_tracking.yaml \
        --changes-output data/changes.json

Onboarding a new client site means writing a new YAML file in configs/
and pointing --config at it. No code changes needed.

Exit codes (so schedulers and scripts can react):
    0  finished, every page scraped, nothing suspicious
    1  the config file is missing or invalid
    2  aborted: a page failed and the config says on_page_failure: abort
    3  partial: some pages failed; the results that were scraped are saved
    4  suspicious: most items vanished at once; removals were held back
    5  the tracking notebook (database) could not be used
    6  the export files could not be written (the scraped JSON is still saved)
    7  an alert could not be delivered (it is kept and re-sent on the next run)
"""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from src.cleaner import clean_records
from src.config import load_config
from src.alerts import build_alert, format_alert
from src.exporters import ExportError, export_run
from src.extractor import DynamicExtractor, ExtractionError
from src.heartbeat import send_heartbeat_if_due
from src.monitor import apply_run, changes_to_dict, format_report
from src.notifier import (
    NotifyError,
    Outbox,
    deliver,
    load_signing_secret,
    load_webhook_url,
)
from src.store import Store, StoreError


EXIT_OK = 0
EXIT_CONFIG_ERROR = 1
EXIT_ABORTED = 2
EXIT_PARTIAL = 3
EXIT_SUSPICIOUS = 4
EXIT_STORE_ERROR = 5
EXIT_EXPORT_ERROR = 6
EXIT_ALERT_ERROR = 7


def _now() -> datetime:
    """The current time (UTC). A function so tests can move the clock."""
    return datetime.now(timezone.utc)


def save_json(records, output: str) -> Path:
    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(records, f, indent=2, ensure_ascii=False)

    return output_path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Run a config-driven web extraction job."
    )

    parser.add_argument(
        "--config",
        required=True,
        help="Path to the site's YAML config file",
    )
    parser.add_argument(
        "--output",
        default="data/output.json",
        help="Where to write the JSON results",
    )
    parser.add_argument(
        "--price-fields",
        nargs="*",
        default=[],
        help="Field names to parse as prices",
    )
    parser.add_argument(
        "--dedupe-keys",
        nargs="*",
        default=[],
        help="Field names that make a record unique",
    )
    parser.add_argument(
        "--changes-output",
        default=None,
        help="Also write this run's changes to a JSON file (tracking only)",
    )
    parser.add_argument(
        "--show-alert",
        action="store_true",
        help="Print the alert message this run would send (sends nothing)",
    )
    parser.add_argument(
        "--no-alerts",
        action="store_true",
        help="Do not send or preview alerts for this run",
    )
    parser.add_argument(
        "--no-track",
        action="store_true",
        help="Scrape only: do not compare with or update the notebook",
    )

    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )

    try:
        site_config = load_config(args.config)
    except Exception as e:
        print(f"Config error: {e}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    tracking = (
        None
        if args.no_track
        else site_config.to_tracking_settings()
    )

    # Alerts need tracking (they are about changes). Check the webhook setup NOW,
    # before spending minutes scraping, so a missing variable fails fast.
    alert_settings = (
        None
        if (args.no_alerts or tracking is None)
        else site_config.to_alert_settings()
    )

    webhook_url = signing_secret = None

    if alert_settings is not None and not args.show_alert:
        try:
            webhook_url = load_webhook_url(alert_settings.url_env)
            signing_secret = load_signing_secret(alert_settings.secret_env)
        except NotifyError as e:
            print(f"Alert configuration error: {e}", file=sys.stderr)
            print(
                "Fix it, or run with --no-alerts to skip alerts, "
                "or --show-alert to preview them.",
                file=sys.stderr,
            )
            return EXIT_CONFIG_ERROR

    extractor = DynamicExtractor(site_config.to_extractor_config())

    print(f"Running extraction for '{site_config.name}'...")

    try:
        raw_records = extractor.run()
    except ExtractionError as e:
        print(f"Extraction aborted: {e}", file=sys.stderr)
        print(
            f"{len(e.partial_records)} record(s) were scraped before the failure "
            f"(not saved, because on_page_failure is 'abort').",
            file=sys.stderr,
        )
        return EXIT_ABORTED

    report = extractor.last_run
    print(
        f"Got {len(raw_records)} raw records from "
        f"{report.pages_scraped} page(s)."
    )

    # Prices named in the tracking block are parsed automatically.
    price_fields = (
        args.price_fields
        or (list(tracking.price_fields) if tracking else [])
    )

    cleaned = clean_records(
        raw_records,
        price_fields=price_fields,
        dedupe_keys=args.dedupe_keys or None,
    )

    print(f"{len(cleaned)} records after cleaning.")

    output_path = save_json(cleaned, args.output)
    print(f"Saved to {output_path}")

    suspicious = False
    changes_data = None

    if tracking is not None:
        try:
            with Store(tracking.database, clock=_now) as store:
                outcome = apply_run(store, tracking, cleaned, report)

        except (StoreError, sqlite3.Error) as e:
            print(f"Tracking error: {e}", file=sys.stderr)
            print(
                "The scraped data was saved, but the notebook was not updated.",
                file=sys.stderr,
            )
            return EXIT_STORE_ERROR

        print()
        print(format_report(outcome, tracking))
        print()

        changes_data = changes_to_dict(outcome, tracking)

        if args.changes_output:
            changes_path = save_json(
                changes_data,
                args.changes_output,
            )
            print(f"Changes saved to {changes_path}")

        suspicious = outcome.suspicious

    alert = payload = None

    if alert_settings is not None and changes_data is not None:
        alert = build_alert(
            changes_data,
            alert_settings,
            glance_fields=tracking.watch_fields,
        )

        payload = (
            format_alert(alert, alert_settings.format)
            if alert is not None
            else None
        )

    if (
        args.show_alert
        and alert_settings is not None
        and changes_data is not None
    ):
        if payload is None:
            print("Alert preview: no alert would be sent for this run.")
        else:
            print(
                f"Alert preview ({alert_settings.format}); nothing was sent:"
            )
            print(json.dumps(payload, indent=2, ensure_ascii=False))

    export_failed = False
    export_settings = site_config.to_export_settings()

    if export_settings is not None and suspicious:
        # Never replace the client's good files with a run that looks wrong
        # (for example a redesign that made every selector match nothing
        # would overwrite yesterday's full list with an empty one).
        print(
            "Export files: skipped, because this run looks wrong. "
            "The previous files were left untouched."
        )

    elif export_settings is not None:
        try:
            files = export_run(
                export_settings,
                site_config.name,
                cleaned,
                changes=changes_data,
                columns=list(site_config.field_selectors),
                now=_now(),
            )

        except (OSError, ExportError) as e:
            print(f"Export error: {e}", file=sys.stderr)
            print(
                "The scraped JSON was saved, but the export files were not written.",
                file=sys.stderr,
            )
            export_failed = True

        else:
            print("Export files:")

            for path in files:
                print(f"  {path}")

    alert_failed = False

    if webhook_url is not None and changes_data is not None:
        outbox = Outbox(Path(tracking.database).parent / "outbox")

        delivery = deliver(
            webhook_url,
            site_config.name,
            changes_data["run_id"],
            payload,
            outbox,
            secret=signing_secret,
            timeout=alert_settings.timeout_seconds,
            max_attempts=alert_settings.max_attempts,
        )

        if delivery.resent:
            print(
                f"Re-sent {delivery.resent} earlier alert(s) that had failed."
            )

        if delivery.sent:
            print(f"Alert sent ({alert_settings.format}).")

        elif payload is None and not delivery.failed:
            print("No alert needed for this run.")

        if delivery.failed:
            alert_failed = True

            print(
                f"Alert could not be delivered: {delivery.error}",
                file=sys.stderr,
            )

            if delivery.saved is not None:
                print(
                    f"It was saved to {delivery.saved} and will be "
                    "re-sent on the next run.",
                    file=sys.stderr,
                )

            if delivery.still_pending:
                print(
                    f"{delivery.still_pending} alert(s) are waiting in the outbox.",
                    file=sys.stderr,
                )

        # The weekly "still running" message (only if the config asks for one).
        if alert_settings.heartbeat_days:
            try:
                beat = send_heartbeat_if_due(
                    tracking.database,
                    site_config.name,
                    alert_settings,
                    webhook_url,
                    signing_secret,
                    run_id=changes_data["run_id"],
                    contacted=delivery.sent or delivery.resent > 0,
                    healthy=report.complete and not suspicious,
                    hold=delivery.failed or delivery.still_pending > 0,
                    now=_now(),
                )

            except (StoreError, sqlite3.Error) as e:
                print(
                    f"Heartbeat skipped: the notebook could not be used ({e})",
                    file=sys.stderr,
                )

            else:
                if beat.status == "sent":
                    print(
                        "Heartbeat sent (the client is told monitoring is running)."
                    )

                elif beat.status == "failed":
                    alert_failed = True

                    print(
                        f"Heartbeat could not be delivered: {beat.error}",
                        file=sys.stderr,
                    )
                    print(
                        "It is not kept for later; the next run will try again.",
                        file=sys.stderr,
                    )

    if not report.complete:
        print(
            f"WARNING: PARTIAL RESULTS. Gave up on "
            f"{len(report.failed_urls)} page(s):",
            file=sys.stderr,
        )

        for url in report.failed_urls:
            print(f"  - {url}", file=sys.stderr)

        return EXIT_PARTIAL

    if suspicious:
        return EXIT_SUSPICIOUS

    if export_failed:
        return EXIT_EXPORT_ERROR

    if alert_failed:
        return EXIT_ALERT_ERROR

    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
