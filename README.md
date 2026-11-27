# python-data-extraction

A config-driven web data extraction engine. Instead of writing a new
scraper for every client site, you write a small YAML file describing
the site's structure, and the same engine runs it, validates the
config, and cleans the output.

This repo is being built in phases. **Phase 0 and Phase 1 are done and
tested below.** Later phases (resilient browser core, change-detection
/ price-drop monitoring, multi-format export + webhook alerts, and a
unified CLI) are built the same way: one tested piece at a time.

## What's in Phase 0 + Phase 1

- **`src/extractor.py`** - `DynamicExtractor`: the core scraping engine.
  You give it a base URL, a CSS selector for one "item" on the page, a
  dict of field-name -> CSS-selector for the data inside each item, and
  (optionally) a selector for the "next page" link. It handles pagination
  itself, using `urljoin` so relative links resolve correctly no matter
  what subdomain the site uses - a real bug from an earlier draft of
  this project is now a permanent regression test
  (`test_resolve_next_url_does_not_lose_subdomain`).
- **`src/config.py`** - `SiteConfigModel`: a Pydantic schema that
  validates a site's YAML config before anything runs. Bad config (no
  `http`/`https` prefix, an empty `field_selectors`, `max_pages` out of
  range) fails immediately with a clear error instead of crashing mid-scrape.
- **`src/cleaner.py`** - cleans raw scraped text (collapses whitespace),
  parses messy price strings (`"$19.99"`, `"KES 1,200.00"`) into real
  floats, and removes duplicate records by whichever fields make a
  record unique for that site.
- **`src/main.py`** - the CLI: point it at a YAML config, get back a
  cleaned JSON file.
- **`configs/quotes_demo.yaml`** - a working example config for the
  public demo target `quotes.toscrape.com/js/` (safe, JS-rendered,
  built for scraping practice - no anti-bot bypass involved).

## Why this design

Most portfolio scrapers are hardcoded to one site. This one treats
"the site's structure" as data (a YAML file), not code. Onboarding a
new client site becomes: copy `configs/quotes_demo.yaml`, change the
selectors, done - no Python changes. That is what makes this reusable
across paying clients instead of a one-off script.

## Setup

```bash
pip install -r requirements.txt
playwright install chromium   # only needed for the live run, not for tests
```

## Running it

```bash
python -m src.main --config configs/quotes_demo.yaml --output data/quotes.json --price-fields price --dedupe-keys author text
```

## Running the tests

Fast, offline tests (no browser, run these in CI or anywhere):

```bash
pytest -v -m "not integration"
```

Full suite including the live browser test against the real demo site:

```bash
playwright install chromium
pytest -v -m integration
```

### What's actually tested right now

- `tests/test_extractor.py` - record validation (missing/empty fields
  rejected) and URL resolution, including the subdomain regression test.
- `tests/test_config.py` - valid config loads correctly; missing file,
  empty file, bad URL, empty `field_selectors`, and out-of-range
  `max_pages` all raise clear errors instead of silently proceeding.
- `tests/test_cleaner.py` - whitespace cleaning, price parsing (with
  and without commas, with no number present), and deduplication.
- `tests/test_integration.py` - one live test against the real site,
  marked `integration` so it only runs when you explicitly ask for it.

## Roadmap (next phases)

- **Phase 2** - resilient browser core: retries on network failures,
  resource blocking (images/fonts) for speed, a more realistic browser
  context.
- **Phase 3** - SQLite-based change detection: track items seen before,
  flag new items, price drops, and removed items. This is the feature
  with genuine recurring (retainer) value for clients, not just a
  one-off scrape.
- **Phase 4** - multi-format export (Excel with multiple tabs, CSV,
  JSON) and webhook notifications when something changes.
- **Phase 5** - a single CLI orchestrator tying it all together, plus a
  real case study and polished README for the portfolio.
