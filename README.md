# python-data-extraction

A config-driven web data extraction engine, built to survive real websites.

Instead of writing a new scraper for every client site, you describe the site
in a small YAML file and the same engine runs it. It validates the config
before touching the network, retries pages that fail, keeps partial results
when a page will not load, and tells you exactly what happened.

## Why this exists

Most scrapers are hardcoded to one site and crash on the first network
hiccup, losing everything scraped so far. This one separates **how to scrape**
(the engine, which never changes) from **what to scrape** (a YAML file per
site), and treats failure as a normal event to handle, not an exception to
hope away.

## Features

- **Config-driven.** New site = new YAML file. No Python changes.
- **Validated up front.** Bad URLs, empty selectors, out-of-range numbers, and
  misspelled keys all fail at startup with a clear message.
- **Retries with exponential backoff and jitter.** A dropped connection on
  page 7 does not cost you pages 1 to 6.
- **Fresh tab per attempt.** A failed load can leave a browser tab mid-switch
  to its error page; a retry in that same tab collides with it. Each attempt
  gets a clean tab. (Found by testing against a real browser.)
- **Partial results are kept.** If a page never loads, `skip` mode saves what
  was scraped and reports it; `abort` mode raises an error that carries the
  partial results.
- **Faster pages.** Images, fonts, and media are skipped. Scripts and data
  requests are never blocked, so JavaScript-rendered sites still work.
- **Data cleaning.** Whitespace normalised, messy prices (`"KES 1,200.00"`)
  parsed to numbers, duplicates removed.
- **Scheduler-friendly exit codes** and a `RunReport` of pages, records,
  drops, blocked requests, and failed URLs.

## Quick start

```bash
git clone https://github.com/CharlesKariuki-001/python-data-extraction.git
cd python-data-extraction
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
playwright install chromium

python -m src.main --config configs/quotes_demo.yaml --output data/quotes.json
```

## Describing a site

```yaml
name: quotes-demo
base_url: "https://quotes.toscrape.com/js/"
item_selector: ".quote"            # one repeated item on the page
field_selectors:                   # where each field lives inside an item
  text: ".text"
  author: ".author"
next_selector: "li.next a"         # the "next page" link (optional)
max_pages: 3
wait_selector: ".quote"            # wait for this before reading (optional)

resilience:                        # optional: every value has a safe default
  max_attempts: 3                  # tries per page before giving up
  retry_base_delay: 1.0            # seconds; doubles after each failure
  navigation_timeout_ms: 30000     # per-page load limit
  page_delay_seconds: 1.0          # polite pause between pages
  block_resources: true            # skip images/fonts/media
  blocked_resource_types: [image, font, media]
  on_page_failure: skip            # skip = keep partial results, abort = raise
```

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Finished, every page scraped |
| 1 | Config file missing or invalid |
| 2 | Aborted: a page failed and `on_page_failure: abort`. Nothing saved. |
| 3 | Partial: some pages failed. The records scraped are saved. |

## How a run looks

An example run against a local test site where the server drops the first
connection to page 2 on purpose:

```
Page 1 (http://127.0.0.1:44943/p1): kept 2 record(s), dropped 0
Attempt 1/3 failed (Error: Page.goto: net::ERR_EMPTY_RESPONSE ...). Retrying in 0.3s
Page 2 (http://127.0.0.1:44943/p2): kept 1 record(s), dropped 0
Page 3 (http://127.0.0.1:44943/p3): kept 1 record(s), dropped 0
Run finished: 3 page(s), 4 record(s) kept, 0 dropped, 3 request(s) blocked, 0 page(s) failed
```

Nothing was lost despite the failure, and the log says exactly what happened.

## Responsible use

- The scraper identifies itself with an honest user agent
  (`PythonDataExtraction/1.0`, with a link to this repo). It does not
  disguise itself as a person or try to evade bot detection.
- It pauses between pages and skips heavy resources to reduce load on the site.
- It is meant for **public pages you are allowed to collect**.
- It does **not** read `robots.txt` yet. Checking a site's terms and
  `robots.txt` before running a job is your responsibility.

## Tests

```bash
pytest -v -m "not integration"   # fast and offline: 72 tests
pytest -v -m integration         # real Chromium: 8 tests
```

The offline suite covers the retry engine, config validation, the cleaner,
resource blocking, and the full `run()` loop against a fake browser (retries,
skip and abort modes, polite delays, loop protection, dropped records).

The integration tests drive a real browser against a small web server that
runs on your own machine, and can drop connections on purpose. They prove
that images are never downloaded while JavaScript still runs, that a dropped
connection is retried and recovered with nothing lost, and that a page that
never loads yields partial results (skip) or a raised error (abort). One more
test hits the live demo site and needs internet.

## Project layout

```
src/
  extractor.py   engine: pagination, retries, skip/abort, RunReport
  browser.py     browser context: honest user agent, timeouts, resource blocking
  retry.py       exponential backoff with jitter
  config.py      YAML loading and strict validation
  cleaner.py     text cleaning, price parsing, deduplication
  main.py        command-line entry point and exit codes
configs/         one YAML file per target site
tests/           offline and integration tests
```

## Roadmap

- [x] **Phase 0-1:** extraction engine, YAML config, validation, cleaning
- [x] **Phase 2:** resilient browser core (retries, blocking, skip/abort, logging)
- [ ] **Phase 3:** change detection with SQLite (new items, price drops, removals)
- [ ] **Phase 4:** Excel/CSV/JSON export and webhook alerts
- [ ] **Phase 5:** unified CLI and scheduled runs