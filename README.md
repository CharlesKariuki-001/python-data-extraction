# SentinelPulse (`python-data-extraction`)

![tests](https://github.com/CharlesKariuki-001/python-data-extraction/actions/workflows/tests.yml/badge.svg)

A config-driven, self-healing **website monitoring and structured-data extraction platform**, built with Python,
Playwright, FastAPI, Pydantic and SQLite. Describe a site in a small YAML file and the tool will:

1. **Extract** the data (JavaScript-rendered pages included, with retries, pagination and fallback selectors),
2. **Remember** it in a local SQLite notebook and work out what is **new, changed, removed or back**,
3. **Export** files a client can open (CSV, JSON, a multi-tab Excel workbook), and
4. **Alert** the client on Slack, Discord or any webhook when something worth knowing happens.

Then it looks after **itself**: it survives small site redesigns, a run diary, a health check, a "still monitoring"
message for quiet weeks, a private alert to you when a site needs fixing, and a scheduled-run setup that notices
when the robot itself dies.

Onboarding a new site means writing a YAML file. No Python changes.

Built for the service it supports: a **monitoring retainer**. A one-off scrape is worth little; being told the
day a competitor drops a price is worth paying for every month. This is a portfolio build: the case study in
[`docs/CASE_STUDY.md`](docs/CASE_STUDY.md) is explicit that there is no live client yet.

## What is in the box

1. **Zero-code onboarding.** One YAML file per site, checked up front by Pydantic: a misspelt key or a webhook
   URL pasted into the file is an error before anything is scraped.
2. **Self-healing extraction** (`healer.py`). A field can list fallback selectors, the page's embedded JSON-LD
   data can stand in when selectors find nothing, and "verify you are human" or "access denied" pages are
   recognised and recorded as failed pages instead of being read as an empty shop.
3. **Deep extraction** (`actions_and_xhr.py`, `fast_http.py`, `browser.py`). Optional page steps before reading
   (scroll, click, wait), capture of the JSON a page loads in the background, reuse of a saved login for an
   account the client authorized (`storage_state`), a proxy pool with credentials held in environment variables,
   and a no-browser `mode: http_fast` that fetches several pages at once, politely spaced.
4. **Stateful change detection.** A SQLite notebook per client, with a suspicious-drop guard
   (`max_removed_percent`) so a broken selector never announces that everything was removed.
5. **Client-ready output.** Multi-tab styled Excel workbooks, CSV and JSON files, and Slack, Discord or generic
   webhook alerts that can be HMAC-signed, with a retry outbox so a failed alert is never lost.
6. **Scheduled cloud operations** (`deploy/`). Two-repo GitHub Actions setup with a state branch, a watchdog,
   and an outside dead-man's-switch ping that alarms you if the robot stops running at all.
7. **A live-demo web dashboard** (`web_ui.py`, `templates/index.html`, `Dockerfile`). A FastAPI server with a
   Tailwind-styled page: paste a public catalog URL, get Excel, CSV and JSON files, with a two-page cap,
   free-trial limits per visitor and address checks.

## Requirements

Python **3.12** (the version the tests run on in CI). Python 3.13 does not work yet: the exact versions pinned in
`requirements.txt` have no 3.13 builds, so `pip install` fails. Linux, macOS or Windows with a Chromium that
Playwright can install.

## See it in 60 seconds (no internet, no secrets)

```bash
pip install -r requirements.txt
playwright install chromium
python -m src demo
```

A pretend coffee-gear shop starts on your own computer and the real tool (real browser, real notebook, real
alerts) watches it for five pretend days. Everything lands in `demo-output/`: the story, the files a client
receives, every chat message and the robot's diary. Day 2 looks like this to the client:

```text
+-- #client-alerts (slack) -----------------------------------------------
| brewhaus-demo: changes detected
|
| 3 changed · 1 new · 1 removed
|
| Changed (3)
| • Pour-Over Kettle 1L: price $89.00 → $71.20 (-20.0%)
| • Burr Grinder Pro: price $129.00 → $119.00 (-7.8%)
| • Digital Scale: availability In stock → Out of stock
|
| New (1)
| • Hand Grinder Mini (price: $45.00, availability: In stock)
|
| Removed (1)
| • Gift Card (price: $50.00, availability: In stock)
+-------------------------------------------------------------------------
```

On day 3 the shop redesigns its pages and the tool finds nothing. It does **not** announce that all 12 products
were removed. It holds the removals back, tells the client the check could not be trusted, messages you, and
leaves yesterday's good files in place. The full walk-through is in [`docs/CASE_STUDY.md`](docs/CASE_STUDY.md); how every piece works is in
[`docs/MASTER_GUIDE.md`](docs/MASTER_GUIDE.md), and testing a real site step by step is in
[`docs/CLIENT_PLAYBOOK.md`](docs/CLIENT_PLAYBOOK.md).
The demo never touches a folder it did not make and never contacts a real webhook. Use `--format discord` for
Discord-style messages and `--force` to run it again.

## Quick start

```bash
# One-off scrape (no tracking block in the config needed)
python -m src run --config configs/quotes_demo.yaml --output data/quotes.json \
    --price-fields price --dedupe-keys author text

# Monitoring: copy the template, change the selectors, check it, run it
cp configs/example_price_tracking.yaml clients/my-client.yaml
python -m src validate clients/
python -m src run-all clients/ --no-alerts

# The live-demo web dashboard (needs fastapi and uvicorn on top of requirements.txt)
pip install fastapi uvicorn
uvicorn src.web_ui:app --reload --port 7860        # then open http://localhost:7860
```

`configs/example_price_tracking.yaml` documents every setting. It points at a made-up shop, so it finds nothing
until you replace the selectors.

## The commands

One command line, `python -m src COMMAND`. The older `python -m src.main --config ...` still works unchanged.

| Command | What it does |
|---|---|
| `demo` | A 60-second tour on a pretend shop, with sample files for a client. |
| `validate PATH...` | Check configs (and clashes between them) without scraping or sending anything. |
| `run --config FILE` | Run one site. Takes every flag of the single-site command (see below). |
| `run-all PATH...` | Run every site in a folder, one after another, and print one summary. |
| `status PATH...` | Is every site running on time? Reads the run diary. Exits 8 if not. |
| `history CONFIG` | What the notebook remembers, run by run. |
| `test-alert CONFIG` | Send a test message (or `--heartbeat` for a sample weekly message) through the webhook. |
| `ci-env` | Hand secrets to a scheduled run safely: masked in logs, only names the configs use. |
| `state-check DIR` | Inspect the saved notebooks before a scheduled run stores them. |
| `save-session CONFIG` | Log in once by hand in a visible browser and save the session, for a portal where the client gave you an account. Needs a `session:` block. |

Useful `run-all` options: `--only NAME`, `--skip NAME`, `--delay SECONDS`, `--no-alerts`, `--show-alert`,
`--no-track`, `--log FILE`, `--ops-webhook-env NAME`, `--ops-format slack|discord|generic`, `--state-dir DIR`,
`--ping-env NAME`. `python -m src COMMAND --help` lists everything.

## What a run does

```
scrape pages -> clean -> save JSON -> compare with notebook -> change report
             -> export files (CSV / JSON / Excel) -> send alert (if one is worth sending)
```

Every step after the scrape is optional and switched on by a block in the YAML: `tracking:`, `export:`, `alerts:`.

### Change detection (`tracking:`)

- Items are recognised by `key_fields` (for example the product name).
- **Baseline first:** the first run only remembers; it reports no changes.
- **A first run that finds nothing is a problem, not a baseline.** It exits 4 and says the selectors probably
  match nothing, instead of reporting OK forever.
- Prices are compared as numbers, with an optional `min_price_change_percent` to ignore noise.
- **It will not cry wolf.** If a page failed to load, nothing is reported as removed. If more than
  `max_removed_percent` of the items vanish at once (a broken selector, a site redesign), the removals are held
  back and the run is flagged as suspicious.
- Each run is written to the notebook in one all-or-nothing transaction.

### Export files (`export:`)

| Format | File | Notes |
|---|---|---|
| `csv` | `<site>_items.csv`, `<site>_changes.csv` | Opens correctly in Excel (UTF-8 with BOM) |
| `json` | `<site>_items.json`, `<site>_changes.json` | For other programs |
| `xlsx` | `<site>.xlsx` | Tabs: Summary, Items, New, Changed, Removed, Returned. Styled header, filters, real numbers, prints landscape |

Scraped text is untrusted: a product named `=HYPERLINK(...)` can never run as a formula (CSV gets a leading
apostrophe; Excel cells are stored as text). Files are written atomically, so a crash never leaves a half-written
file, and **a run flagged suspicious never replaces the previous files**. `keep_history: true` keeps one
timestamped set per run.

### Alerts (`alerts:`)

- Formats: `slack`, `discord`, `generic` (stable JSON for Zapier, n8n or your own server).
- `notify_on`: `changes`, `problems` (suspicious or incomplete run), `baseline` (one "monitoring started"
  message). **A quiet day sends nothing.**
- `heartbeat_days: 7` sends one calm "still monitoring" message after a week of silence, only when the latest run
  was clean, and never queues it for later.
- The biggest price drop is listed first. Long lists are capped (`max_items`) with "...and N more".
- **Scraped text cannot ping a channel or plant a link.** A product called `<!channel>` or `@everyone` is
  neutralised for Slack and Discord, and Discord messages forbid all mentions.

**Secrets never go in the YAML.** `url_env` holds the *name* of an environment variable; the config loader
rejects an actual URL. See `.env.example`.

```bash
export SHOP_ALERT_WEBHOOK='https://hooks.slack.com/services/...'
python -m src run --config clients/my-client.yaml --show-alert    # preview only, sends nothing
python -m src run --config clients/my-client.yaml                 # sends for real
```

How sending stays safe (`src/notifier.py`):

- The URL must be `https` (plain `http` only for localhost, for tests), and is **never printed or logged**.
- Every send has a timeout. Temporary trouble (timeouts, HTTP 5xx, 429) is retried with growing waits and
  honours `Retry-After`. Permanent trouble (404, 401, a bad certificate, a redirect) is not retried. Redirects are
  refused.
- `generic` webhooks can be **signed** (`secret_env`): HMAC-SHA256 over `<timestamp>.<body>`, sent in
  `X-Monitor-Signature` and `X-Monitor-Timestamp`.
- **A failed alert is never lost.** Failed alerts are saved in an `outbox/` folder next to the notebook and
  re-sent on the next run, oldest first, a few per run.
- A missing or unsafe webhook variable fails **before** scraping starts.

## Self-healing and deep extraction (all optional)

Every setting below is optional. A config without any of them behaves exactly as it did before they existed, and
the existing configs and tests are unchanged.

```yaml
field_selectors:
  title: ".title"
  price: [".price-v2", "[itemprop='price']"]      # fallback chain: the first selector with text wins
healing:
  detect_blocks: true                             # challenge or access-denied pages count as failed pages
  jsonld_fields: {title: name, price: price}      # use the page's embedded JSON-LD data if selectors find nothing
pre_extract_actions:                              # run after the page loads, before the items are read
  - {action: scroll_to_bottom, steps: 3, delay_ms: 500}
  - {action: click, selector: ".show-price-btn", optional: true}
  - {action: wait_for, selector: ".dynamic-price", timeout_ms: 5000}
xhr_capture:                                      # read the JSON the page itself loads in the background
  url_pattern: "/api/v1/products"
  items_path: "data.items"
  field_map: {title: name, price: pricing.amount}
session:                                          # only for an account the client gave you
  storage_state_path: sessions/client_portal_state.json
  logged_in_selector: "#account-menu"
proxies: ["http://${PX_USER}:${PX_PASS}@proxy.example.com:8080"]   # credentials only as ${ENV_VAR}
mode: http_fast                                   # no browser: plain HTTP, several pages at once
```

| Feature | Module | What it does |
|---|---|---|
| Fallback selectors | `healer.py` | A field may be one selector or an ordered list. Using a backup adds a `selector_fallback_used` warning, so you learn the site changed. |
| JSON-LD fallback | `healer.py` | Reads Schema.org `Product`, `Offer` and `ItemList` data when the selectors find nothing usable. |
| Block detection | `healer.py` | Recognises challenge and access-denied pages. The page is recorded as failed, never retried, and removals are held back. |
| Page actions | `actions_and_xhr.py` | Scroll, click, wait for an element, or wait a moment, in order, before reading the page. |
| Background JSON | `actions_and_xhr.py` | Reads the JSON a page loads after it opens, using dot paths for the list and each field. |
| Session reuse | `browser.py` | Loads a saved login (`storage_state`) for an account the client authorized. If the login stops working, the run stops and removals are held back. |
| Proxy pool | `browser.py` | Takes the next healthy proxy on each retry, benches one that fails twice in a row, and masks credentials in every log line. |
| HTTP mode | `fast_http.py` | `mode: http_fast` fetches pages with plain HTTP in small concurrent batches, with polite spacing, retries and the same records and run report as the browser. |

- A page that failed, was blocked, or lost its login is recorded as failed, so removals are held back
  (see "It will not cry wolf" above).
- The run report lists what happened as warnings: `selector_fallback_used`, `structured_data_fallback_used`,
  `block_detected`, `xhr_capture_empty`, `action_failed`, `session_expired`.
- Create a saved login with `python -m src save-session CONFIG`. It opens a visible browser, you log in yourself
  (including any second step) and press Enter. The file goes in `sessions/`, which is kept out of Git.
- Proxy URLs may hold credentials only as `${ENV_VAR}` placeholders; a literal password in the YAML is an error.
- `mode: http_fast` cannot use `pre_extract_actions` or `wait_selector` (they need a browser). It reads HTML with
  beautifulsoup4 (or selectolax), and JSON endpoints use `xhr_capture` and need neither.
- Prices from JSON-LD (`12.50`) can look different from page text (`$12.50`), which can show up as a price change
  after a fallback run. The warning is the cue to review it.

## The web demo (`src/web_ui.py`)

A small FastAPI app with a single page (`templates/index.html`, styled by `static/style.css`). A visitor pastes a
public catalog URL, or clicks one of two presets, and gets an Excel, CSV and JSON file. Nobody types CSS selectors:
the app finds the repeating items itself (JSON-LD product data first, then repeating page structure) and shows
what it found.

- **Free trials.** Each visitor IP gets 3 runs per 24 hours (`DEMO_TRIAL_WINDOW_HOURS`). A 4th run returns HTTP 429
  with the message "All 3 free demo trials have been used. Choose a plan below to run unlimited extractions."
  Counts are kept in memory, so they reset when the server restarts. A failed attempt also uses a trial.
- **Limits.** At most 2 pages per run, public addresses only (private, local and metadata addresses are refused,
  also for every request the browser makes), formula-safe exports, download links tied to a random run id.
- **JavaScript pages.** The `dynamic_js` preset always renders with JavaScript. For a pasted URL the app reads the
  plain page first and retries with JavaScript only when nothing is found (`DEMO_AUTO_JS_FALLBACK=0` turns that off).
  `DEMO_ENABLE_JS=1` makes every run render with JavaScript.
- **Catalogs without prices.** For pages such as quotes, the second field is shown as a text value instead of a price.
- **Docker.** Copy `static/` and `templates/` into the image next to `src/`. The included `Dockerfile` builds the image.
- It is a **separate, simplified wrapper** for showing the idea quickly: it does not use the notebook, alerts or
  scheduled runs described above. Run exactly one worker, because the trial counts live in memory.

Run it locally with `uvicorn src.web_ui:app --reload --port 7860` (it needs `fastapi` and `uvicorn` on top of
`requirements.txt`), then open http://localhost:7860. To host it:

```bash
docker build -t sentinelpulse .
docker run --rm -p 7860:7860 sentinelpulse
```

## Looking after many sites

`run-all` runs a whole folder of client configs and writes one line per site to a run diary (`runs.jsonl`), the
moment each site finishes, so a crash or Ctrl-C never loses what already ran.

- `status` reads the diary and names each site **HEALTHY**, **FAILING**, **STALE** (no run for 36 hours by
  default, which means the robot may have stopped), **NEVER RUN** or **INVALID**.
- `--ops-webhook-env MY_OPS_WEBHOOK` messages **you** (not the client) when a site needs attention. Nothing is
  sent on a good day.
- A bug in one site's run is caught and recorded; the other sites still run.

### Scheduled runs (GitHub Actions)

[`deploy/README.md`](deploy/README.md) turns the tool into a service that runs by itself every day: the
notebooks are saved to a `state` branch of a **private** repository between runs, webhook URLs are held as
secrets, a separate watchdog reads the diary, and an outside "dead-man's switch" (`--ping-env`) raises the alarm
if the robot stops running at all.

For a plain-words tour of every file and guard, read [`docs/MASTER_GUIDE.md`](docs/MASTER_GUIDE.md).

## Exit codes (so schedulers and scripts can react)

**One site** (`run`):

| Code | Meaning |
|---|---|
| 0 | Finished: every page scraped, nothing suspicious, everything delivered |
| 1 | Config file missing or invalid, or the webhook variable is missing or unsafe |
| 2 | Aborted: a page failed and the config says `on_page_failure: abort` |
| 3 | Partial: some pages failed; what was scraped is saved |
| 4 | Suspicious: most items vanished at once (removals held back), or a first run found nothing |
| 5 | The tracking notebook could not be used |
| 6 | Export files could not be written (scraped JSON is still saved) |
| 7 | An alert could not be delivered (it is kept and re-sent next run) |

If several apply, 3 beats 4 beats 6 beats 7; code 5 returns immediately.

**Many sites** (`run-all`, `status`):

| Code | Meaning |
|---|---|
| 0 | Every site finished cleanly (`status`: every site is healthy) |
| 8 | At least one site needs attention |
| 9 | Shown for a single site in the summary and the diary: its run crashed unexpectedly (a bug). The fleet carries on, and the overall exit code is 8 |
| 130 | Stopped with Ctrl-C. Sites that already finished keep their results |

## One site at a time (`run`)

| Flag | Meaning |
|---|---|
| `--config PATH` | The site's YAML file (required) |
| `--output PATH` | Where to write the cleaned JSON (default `data/output.json`) |
| `--changes-output PATH` | Also write this run's changes as JSON |
| `--show-alert` | Print the alert that would be sent; send nothing |
| `--no-alerts` | Skip alerts for this run (no webhook needed) |
| `--no-track` | Scrape only: do not touch the notebook |
| `--price-fields`, `--dedupe-keys` | Cleaning options for untracked scrapes |

## Project layout

```
src/
  cli.py              the one command line (run-all, status, validate, history, demo, ...)
  main.py             one site: the order of a run
  fleet.py            many sites: validation, clash detection, running, summary
  config.py           YAML schema and validation (Pydantic, unknown keys are errors)
  extractor.py        Playwright scraping, pagination, record validation
  healer.py           fallback selectors, JSON-LD product reading, block-page detection
  actions_and_xhr.py  pre-extract actions (scroll/click/wait) and background JSON capture
  fast_http.py        plain-HTTP engine for mode: http_fast
  browser.py          browser setup, resource blocking, saved logins, proxy pool
  retry.py            exponential backoff with jitter
  cleaner.py          whitespace, prices, de-duplication
  tracking.py         identity of an item across runs
  changes.py          pure change detection (new / changed / removed / returned)
  store.py            SQLite notebook (WAL, transactions, schema versions)
  monitor.py          one run: suspicious-drop guard, report, transaction
  exporters.py        CSV / JSON export, formula safety, atomic writes
  xlsx_export.py      the Excel workbook
  alerts.py           when to alert and what the message says (pure logic)
  notifier.py         safe delivery: secrets, retries, signing, outbox
  heartbeat.py        the "still monitoring" message
  runlog.py           the run diary and site health
  oncall.py           messages to you, and the outside ping
  ci.py               secrets hand-over and state checks for scheduled runs
  demo.py             the 60-second tour
  web_ui.py           the public web demo (FastAPI): paste a URL, items and prices are found automatically
templates/            index.html, the web demo page
static/               style.css, the web demo styling
Dockerfile            image for hosting the web demo
deploy/               GitHub Actions workflows, state scripts, private-repo template, setup guide
docs/                 the case study, the master guide, the client playbook
scripts/              simulate_day2.py (practice helper for the playbook)
configs/              quotes_demo.yaml, example_price_tracking.yaml (template)
tests/                see below
```

## Tests

```bash
pytest -q -m "not integration"     # the fast offline tests (1000+)
pytest -v -m integration           # tests with a real browser (one needs internet)
```

`pytest --collect-only -q | tail -1` gives the exact numbers.

- Offline tests use a real notebook, a real local fake chat server that can be told to fail (500, 429, 404,
  redirects, silence), a real local git remote for the scheduled-run scripts, and a throwaway local web server for
  the `http_fast` mode. Browser pages and responses are small fakes.
- The integration tests run the real command line in a real browser against a shop on your own computer that
  changes between runs, including hostile product names, a failing webhook that later recovers, and a page that
  cannot be loaded. Only `test_live_extraction_against_demo_site` needs the internet.
- Safety rules were checked by **mutation**: break the rule on purpose and confirm a test fails.
- The docs are tested too: every command and exit code named here must exist, and every link must resolve.

## Responsible use and known limits

- It is for sites you are **allowed** to monitor: your own, a client's, or public pages whose terms permit it.
  Check the site's terms first, and treat personal data as its own question. It does not read `robots.txt`.
- Saved logins are only for accounts the client authorized you to use. The tool does not guess passwords or solve
  challenges. When it meets a verification or access-denied page, it records the page as failed and stops
  instead of working around it.
- Proxies are for operators who must send traffic through an approved network exit point; credentials come from
  environment variables and are masked in logs.
- A renamed product looks like one removal plus one new item. A currency change with the same number is not
  detected.
- `keep_history` never deletes old files, and the run diary grows without limit (slowly).
- Scheduled runs on GitHub can be delayed or dropped; that is why the outside ping exists. See `deploy/README.md`.
- Sites are run one after another. `mode: http_fast` is concurrent within one site; dozens of sites need several
  workflows.
- `mode: http_fast` supports http and https proxies only, and a saved login is not sent to another host after a
  redirect.
- Slack and Discord text is escaped; `generic` payloads are raw JSON, so the receiver must treat them as untrusted.
- The web dashboard is a demo wrapper: capped at two pages per run, not a substitute for the monitoring setup.

## Roadmap

- [x] **Phase 0-1** Config-driven extraction, cleaning, YAML validation
- [x] **Phase 2** Resilient browser core: retries, resource blocking, partial-run reporting
- [x] **Phase 3** SQLite change detection and the suspicious-drop guard
- [x] **Phase 4** CSV / JSON / Excel export and safe Slack / Discord / webhook alerts
- [x] **Phase 5** One command line for many sites, run diary and health checks, scheduled runs, demo, case study
- [x] **Hardening 1** Fallback selectors, JSON-LD fallback, block-page detection
- [x] **Hardening 2** Page actions, background JSON capture, saved logins, proxy pool, `http_fast` mode
- [x] **Web dashboard** FastAPI live demo with rate limits and a Dockerfile

## Work with me

I set up and run this kind of monitoring for small businesses: you tell me which public pages matter, I deliver
the files and alerts and keep it running. Contact: _add your Upwork profile link or email here_.