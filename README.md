# python-data-extraction

A config-driven web monitoring tool. Describe a client's site in a small YAML file and the tool will:

1. **Extract** the data (JavaScript-rendered pages included, with retries and pagination),
2. **Remember** it in a local SQLite notebook and work out what is **new, changed, removed or back**,
3. **Export** files a client can open (CSV, JSON, a multi-tab Excel workbook), and
4. **Alert** the client on Slack, Discord or any webhook when something worth knowing happens.

Onboarding a new client site means writing a YAML file. No Python changes.

Built for the service it supports: a **monitoring retainer**. A one-off scrape is worth little; being told the day a competitor drops a price is worth paying for every month.

## Quick start

```bash
pip install -r requirements.txt
playwright install chromium

# One-off scrape (no tracking block in the config needed)
python -m src.main --config configs/quotes_demo.yaml --output data/quotes.json \
    --price-fields price --dedupe-keys author text

# Monitoring: copy the template, change the selectors, run it on a schedule
cp configs/example_price_tracking.yaml configs/my-client.yaml
python -m src.main --config configs/my-client.yaml --no-alerts
```

`configs/example_price_tracking.yaml` documents every setting. It points at a made-up shop, so it finds nothing until you replace the selectors.

## What a run does

```
scrape pages -> clean -> save JSON -> compare with notebook -> change report
             -> export files (CSV / JSON / Excel) -> send alert (if one is worth sending)
```

Every step after the scrape is optional and switched on by a block in the YAML: `tracking:`, `export:`, `alerts:`.

### Change detection (`tracking:`)

- Items are recognised by `key_fields` (for example the product name).
- **Baseline first:** the first run only remembers; it reports no changes.
- Prices are compared as numbers, with an optional `min_price_change_percent` to ignore noise.
- **It will not cry wolf.** If a page failed to load, nothing is reported as removed. If more than `max_removed_percent` of the items vanish at once (a broken selector, a site redesign), the removals are held back and the run is flagged as suspicious.
- Each run is written to the notebook in one all-or-nothing transaction.

### Export files (`export:`)

| Format | File | Notes |
|---|---|---|
| `csv` | `<site>_items.csv`, `<site>_changes.csv` | Opens correctly in Excel (UTF-8 with BOM) |
| `json` | `<site>_items.json`, `<site>_changes.json` | For other programs |
| `xlsx` | `<site>.xlsx` | Tabs: Summary, Items, New, Changed, Removed, Returned. Styled header, filters, real numbers, prints landscape |

Scraped text is untrusted: a product named `=HYPERLINK(...)` can never run as a formula (CSV gets a leading apostrophe; Excel cells are stored as text). Files are written atomically, so a crash never leaves a half-written file. `keep_history: true` keeps one timestamped set per run.

### Alerts (`alerts:`)

- Formats: `slack`, `discord`, `generic` (stable JSON for Zapier, n8n or your own server).
- `notify_on`: `changes`, `problems` (suspicious or incomplete run), `baseline` (one "monitoring started" message). **A quiet day sends nothing.** The first run is silent unless you ask for `baseline`.
- The biggest price drop is listed first. Long lists are capped (`max_items`) with "...and N more".
- **Scraped text cannot ping a channel or plant a link.** A product called `<!channel>` or `@everyone` is neutralised for Slack and Discord, and Discord messages forbid all mentions.

**Secrets never go in the YAML.** `url_env` holds the *name* of an environment variable; the config loader rejects an actual URL.

```bash
export SHOP_ALERT_WEBHOOK='https://hooks.slack.com/services/...'
python -m src.main --config configs/my-client.yaml --show-alert    # preview only, sends nothing
python -m src.main --config configs/my-client.yaml                 # sends for real
```

How sending stays safe (`src/notifier.py`):

- The URL must be `https` (plain `http` only for localhost, for tests), and is **never printed or logged**.
- Every send has a timeout. Temporary trouble (timeouts, HTTP 5xx, 429) is retried with growing waits and honours `Retry-After`. Permanent trouble (404, 401, a bad certificate, a redirect) is not retried. Redirects are refused.
- `generic` webhooks can be **signed** (`secret_env`): HMAC-SHA256 over `<timestamp>.<body>`, sent in `X-Monitor-Signature` and `X-Monitor-Timestamp`.
- **A failed alert is never lost.** The notebook has already recorded the run, so the same change would never be reported again. Failed alerts are saved in `data/outbox/` and re-sent on the next run, oldest first, a few per run, without hammering a webhook that is still down.
- A missing or unsafe webhook variable fails **before** scraping starts.

## Command line

| Flag | Meaning |
|---|---|
| `--config PATH` | The site's YAML file (required) |
| `--output PATH` | Where to write the cleaned JSON (default `data/output.json`) |
| `--changes-output PATH` | Also write this run's changes as JSON |
| `--show-alert` | Print the alert that would be sent; send nothing |
| `--no-alerts` | Skip alerts for this run (no webhook needed) |
| `--no-track` | Scrape only: do not touch the notebook |
| `--price-fields`, `--dedupe-keys` | Cleaning options for untracked scrapes |

### Exit codes (so schedulers and scripts can react)

| Code | Meaning |
|---|---|
| 0 | Finished: every page scraped, nothing suspicious, everything delivered |
| 1 | Config file missing or invalid, or the webhook variable is missing or unsafe |
| 2 | Aborted: a page failed and the config says `on_page_failure: abort` |
| 3 | Partial: some pages failed; what was scraped is saved |
| 4 | Suspicious: most items vanished at once; removals held back |
| 5 | The tracking notebook could not be used |
| 6 | Export files could not be written (scraped JSON is still saved) |
| 7 | An alert could not be delivered (it is kept and re-sent next run) |

If several apply, 3 beats 4 beats 6 beats 7; code 5 returns immediately.

## Project layout

```
src/
  main.py        command line and the order of a run
  config.py      YAML schema and validation (Pydantic, unknown keys are errors)
  extractor.py   Playwright scraping, pagination, record validation
  browser.py     browser setup, resource blocking
  retry.py       exponential backoff with jitter
  cleaner.py     whitespace, prices, de-duplication
  tracking.py    identity of an item across runs
  changes.py     pure change detection (new / changed / removed / returned)
  store.py       SQLite notebook (WAL, transactions, schema versions)
  monitor.py     one run: suspicious-drop guard, report, transaction
  exporters.py   CSV / JSON export, formula safety, atomic writes
  xlsx_export.py the Excel workbook
  alerts.py      when to alert and what the message says (pure logic)
  notifier.py    safe delivery: secrets, retries, signing, outbox
configs/         quotes_demo.yaml, example_price_tracking.yaml (template)
tests/           see below
```

## Tests

```bash
pytest -q -m "not integration"     # 426 fast offline tests
pytest -v -m integration           # 15 tests with a real browser (1 needs internet)
```

- Offline tests use a real notebook and a real local fake chat server that can be told to fail (500, 429, 404, redirects, silence). Safety rules were checked by **mutation**: break the rule on purpose and confirm a test fails.
- The integration tests run the real command line against a shop on your own computer that changes between runs, including hostile product names, a failing webhook that later recovers, and a page that cannot be loaded. 14 of 15 need no internet; `test_live_extraction_against_demo_site` calls the public demo site.

## Known limits

- It does not read `robots.txt`, log in, or get around anti-bot protection. Use it only on sites you are allowed to monitor.
- A renamed product looks like one removal plus one new item. A currency change with the same number is not detected.
- `keep_history` never deletes old files.
- Timeouts apply to each network step, not to a whole request.
- Slack and Discord text is escaped; `generic` payloads are raw JSON, so the receiver must treat them as untrusted.
- Runs are started by you (or cron) for now; there is no built-in scheduler yet.

## Roadmap

- [x] **Phase 0-1** Config-driven extraction, cleaning, YAML validation
- [x] **Phase 2** Resilient browser core: retries, resource blocking, partial-run reporting
- [x] **Phase 3** SQLite change detection and the suspicious-drop guard
- [x] **Phase 4** CSV / JSON / Excel export and safe Slack / Discord / webhook alerts
- [ ] **Phase 5** Unified CLI, scheduled runs (GitHub Actions), and a real case study