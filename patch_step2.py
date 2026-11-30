"""One-shot patch for Phase 5 step 2. Run it ONCE from the project folder, then delete it.
Every edit must match exactly once; if anything does not, NOTHING is changed."""
import sys
from pathlib import Path

EDITS = [
# ---------------------------------------------------------------- src/store.py
("src/store.py", 'SCHEMA_VERSION = 1',
 'SCHEMA_VERSION = 2   # 2 added the meta table (small facts such as "when did we last talk to the client")'),
("src/store.py", 'Three tables:\n    runs         one row per scrape: when, how many pages, did it finish\n',
 'Four tables:\n    runs         one row per scrape: when, how many pages, did it finish\n    meta         small facts per site (for example when the client last heard from us)\n'),
("src/store.py", 'CREATE INDEX IF NOT EXISTS idx_events_site_key',
 'CREATE TABLE IF NOT EXISTS meta (\n    site  TEXT NOT NULL,\n    key   TEXT NOT NULL,\n    value TEXT NOT NULL,\n    PRIMARY KEY (site, key)\n);\n\nCREATE INDEX IF NOT EXISTS idx_events_site_key'),
("src/store.py", '    # ---------- items ----------\n',
 '''    # ---------- meta (small facts per site) ----------

    def get_meta(self, site: str, key: str) -> Optional[str]:
        row = self.conn.execute("SELECT value FROM meta WHERE site = ? AND key = ?",
                                (site, key)).fetchone()
        return row["value"] if row else None

    def set_meta(self, site: str, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (site, key, value) VALUES (?, ?, ?) "
            "ON CONFLICT(site, key) DO UPDATE SET value = excluded.value",
            (site, key, str(value)),
        )

    # ---------- items ----------
'''),
("src/store.py", '    def upsert_item(',
 '''    def active_count(self, site: str) -> int:
        """How many items are being watched right now."""
        return self.conn.execute("SELECT COUNT(*) FROM items WHERE site = ? AND status = 'active'",
                                 (site,)).fetchone()[0]

    def upsert_item('''),
# ---------------------------------------------------------------- src/config.py
("src/config.py", '    max_attempts: int = Field(default=3, ge=1, le=6)\n\n    @field_validator("format")',
 '    max_attempts: int = Field(default=3, ge=1, le=6)\n    heartbeat_days: Optional[int] = Field(default=None, ge=1, le=365)\n\n    @field_validator("format")'),
("src/config.py", '            max_attempts=a.max_attempts,\n        )\n\n\ndef load_config',
 '            max_attempts=a.max_attempts,\n            heartbeat_days=a.heartbeat_days,\n        )\n\n\ndef load_config'),
# ---------------------------------------------------------------- src/alerts.py
("src/alerts.py", '    max_attempts: int = 3                   # tries per message when the trouble looks temporary\n',
 '    max_attempts: int = 3                   # tries per message when the trouble looks temporary\n    heartbeat_days: Optional[int] = None    # tell the client "still running" after this many silent days\n'),
("src/alerts.py", '    kind: str                               # "changes", "problem" or "baseline"',
 '    kind: str                               # "changes", "problem", "baseline" or "heartbeat"'),
("src/alerts.py", '    color = {"problem": COLOR_PROBLEM, "changes": COLOR_CHANGES, "baseline": COLOR_BASELINE}[alert.kind]',
 '    color = {"problem": COLOR_PROBLEM, "changes": COLOR_CHANGES, "baseline": COLOR_BASELINE,\n             "heartbeat": COLOR_BASELINE}[alert.kind]'),
("src/alerts.py", '            "footer": {"text": f"Run {alert.run_id}"},\n        }],',
 '            **({"footer": {"text": f"Run {alert.run_id}"}} if alert.run_id else {}),\n        }],'),
("src/alerts.py", '        "event": "monitor.run",',
 '        "event": "monitor.heartbeat" if alert.kind == "heartbeat" else "monitor.run",'),
# ---------------------------------------------------------------- src/fleet.py
("src/fleet.py", 'runner=None, sleep=time.sleep, clock=time.monotonic, out=print, environ=None) -> list:',
 'runner=None, sleep=time.sleep, clock=time.monotonic, out=print, environ=None,\n              on_result=None) -> list:'),
("src/fleet.py", '    an output: <output_dir>/<file-stem>.json and <file-stem>_changes.json.\n    """',
 '''    an output: <output_dir>/<file-stem>.json and <file-stem>_changes.json.

    on_result is called with each SiteResult THE MOMENT that site finishes
    (the run log uses it), so a Ctrl-C or a crash later in the fleet cannot
    lose the record of the sites that already ran.
    """'''),
("src/fleet.py", '    results = []\n    for index, check in enumerate(chosen, start=1):',
 '''    results = []

    def finished(result):
        results.append(result)
        if on_result is not None:
            on_result(result)

    for index, check in enumerate(chosen, start=1):'''),
("src/fleet.py", '''            results.append(SiteResult(check.path, check.label, EXIT_CONFIG_ERROR, clock() - started,
                                      check.errors[0] + more))
            continue''',
 '''            finished(SiteResult(check.path, check.label, EXIT_CONFIG_ERROR, clock() - started,
                                check.errors[0] + more))
            continue                                # no request was made, so no politeness pause'''),
("src/fleet.py", '        results.append(SiteResult(check.path, check.label, code, clock() - started, detail))',
 '        finished(SiteResult(check.path, check.label, code, clock() - started, detail))'),
# ---------------------------------------------------------------- src/main.py
("src/main.py", 'import sys\nfrom pathlib import Path\n',
 'import sys\nfrom datetime import datetime, timezone\nfrom pathlib import Path\n'),
("src/main.py", 'from src.extractor import DynamicExtractor, ExtractionError\n',
 'from src.extractor import DynamicExtractor, ExtractionError\nfrom src.heartbeat import send_heartbeat_if_due\n'),
("src/main.py", 'def save_json(',
 'def _now() -> datetime:\n    """The current time (UTC). A function so tests can move the clock."""\n    return datetime.now(timezone.utc)\n\n\ndef save_json('),
("src/main.py", '                print(f"{delivery.still_pending} alert(s) are waiting in the outbox.", file=sys.stderr)\n',
 '''                print(f"{delivery.still_pending} alert(s) are waiting in the outbox.", file=sys.stderr)

        # The weekly "still running" message (only if the config asks for one).
        if alert_settings.heartbeat_days:
            try:
                beat = send_heartbeat_if_due(
                    tracking.database, site_config.name, alert_settings, webhook_url, signing_secret,
                    run_id=changes_data["run_id"],
                    contacted=delivery.sent or delivery.resent > 0,
                    healthy=report.complete and not suspicious,
                    hold=delivery.failed or delivery.still_pending > 0,
                    now=_now(),
                )
            except (StoreError, sqlite3.Error) as e:
                print(f"Heartbeat skipped: the notebook could not be used ({e})", file=sys.stderr)
            else:
                if beat.status == "sent":
                    print("Heartbeat sent (the client is told monitoring is running).")
                elif beat.status == "failed":
                    alert_failed = True
                    print(f"Heartbeat could not be delivered: {beat.error}", file=sys.stderr)
                    print("It is not kept for later; the next run will try again.", file=sys.stderr)
'''),
# ---------------------------------------------------------------- the example config
("configs/example_price_tracking.yaml", '  max_attempts: 3                          # tries when the trouble looks temporary\n',
 '  max_attempts: 3                          # tries when the trouble looks temporary\n  heartbeat_days: 7                        # optional: after this many silent days, tell the client "still monitoring"\n'),
]

def main():
    texts = {}
    for path, old, new in EDITS:
        p = Path(path)
        if not p.exists():
            sys.exit(f"STOP: {path} not found. Run this from the project folder. Nothing was changed.")
        texts.setdefault(path, p.read_text(encoding="utf-8"))
        if texts[path].count(old) != 1:
            sys.exit(f"STOP: in {path} this text was found {texts[path].count(old)} time(s) instead of once "
                     f"(already patched?):\n{old[:100]!r}\nNothing was changed.")
        texts[path] = texts[path].replace(old, new, 1)
    for path, text in texts.items():
        Path(path).write_text(text, encoding="utf-8")
        print(f"patched {path}")
    print(f"Done: {len(EDITS)} edits in {len(texts)} files.")

if __name__ == "__main__":
    main()