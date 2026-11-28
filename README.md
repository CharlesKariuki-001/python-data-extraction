# python-data-extraction

A config-driven web data extraction and **change-monitoring** tool. Instead of writing a new scraper for every client site, you write a small YAML file describing the site. The same engine scrapes it, cleans the data, remembers what it saw, and reports what changed since last time: new items, price drops, items that sold out or came back.

The monitoring is what makes it useful as a recurring service: a one-off scrape is a one-time job, but "tell me when a competitor changes a price" is something a client pays for every month.

## What it does

1. **Scrapes JavaScript-rendered sites** with a real browser (Playwright), following "next page" links.
2. **Survives bad networks.** Retries with exponential backoff and jitter, a fresh tab per attempt, timeouts, and a polite delay between pages. Images, fonts and media are blocked for speed (scripts are never blocked, so JS sites keep working).
3. **Cleans the data.** Collapses whitespace, parses messy prices (`"KES 1,200.00"` becomes `1200.0`), removes duplicates.
4. **Remembers and compares.** Every run is compared with a small SQLite notebook, and the tool reports what is **new**, **changed** (with the old value, new value, and price % change), **removed**, or **returned**.
5. **Protects the client's trust.** See "Safety rules" below.

## Quick start

```bash
pip install -r requirements.txt
playwright install chromium

# plain scrape
python -m src.main --config configs/quotes_demo.yaml --output data/quotes.json

# monitoring: run it repeatedly and read the change report
python -m src.main --config configs/example_price_tracking.yaml --changes-output data/changes.json
```

## A client config

```yaml
name: example-shop                    # history is filed under this name
base_url: "https://example.com/products"
item_selector: ".product"
field_selectors:
  name: ".product-title"
  price: ".product-price"
  availability: ".stock-status"
next_selector: "a.next-page"
max_pages: 10
required_fields: [name, price]        # availability is optional

tracking:
  key_fields: [name]                  # what makes an item "the same item" next run
  watch_fields: [price, availability] # report changes in these
  price_fields: [price]               # also report the % change
  min_price_change_percent: 1         # ignore moves smaller than 1%
  max_removed_percent: 50             # more vanishing than this = suspicious run
  database: data/example-shop.db
```

Onboarding a new client site means writing a new YAML file. No code changes. Unknown or misspelled settings are rejected with a clear message rather than silently ignored.

## Example change report

```
Tracking report for 'e2e-shop' (run 2)
  Summary: 1 new, 2 changed, 1 removed, 0 returned
  NEW (1)
    + Wall Clock   [price: $20.00]
  CHANGED (2)
    ~ Blue Kettle
        price: $100.00 -> $84.00 (-16.00%)
    ~ Red Mug
        stock: (empty) -> Low
  REMOVED (1)
    - Desk Lamp
```

## Safety rules (why a client can trust the reports)

- **First run is a baseline.** It remembers everything but reports no changes, so you never get a flood of "500 new items".
- **An incomplete run never reports removals.** If a page failed to load, items on it were not seen, which does not mean they are gone.
- **A suspicious run never reports removals.** If the site suddenly shows nothing, or most items vanish at once (more than `max_removed_percent`), a broken selector or a block is far more likely than a real sell-out. Removals are held back and the run exits with code 4. Nothing is lost: the next normal run reports any real removals.
- **Saving is all-or-nothing.** A crash half-way leaves the notebook exactly as it was.
- **Typos fail loudly.** A misspelled field name in `tracking:` is rejected with a list of the real fields.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Complete run, nothing suspicious |
| 1 | Config missing or invalid |
| 2 | Aborted (`on_page_failure: abort`) |
| 3 | Partial: some pages failed; no removals reported |
| 4 | Suspicious: removals held back |
| 5 | The notebook (database) could not be used; scraped data is still saved |

## Tests

```bash
pytest -v -m "not integration"   # 202 fast offline tests, no browser or internet
pytest -v -m integration         # 12 real-browser tests (11 use a local test shop; 1 uses the live demo site)
```

The integration tests run the real CLI against a small shop website on your own computer whose contents change between runs. They cover a price drop, a removed and returned item, a page that shows nothing, and a page that stops loading.

## How it is built

| File | Job |
|---|---|
| `src/extractor.py` | The scraping engine: pagination, retries, optional fields |
| `src/browser.py` | Browser setup: honest user agent, resource blocking |
| `src/retry.py` | Retry with exponential backoff and jitter |
| `src/config.py` | Validates the YAML (Pydantic) |
| `src/cleaner.py` | Text cleaning, price parsing, de-duplication |
| `src/tracking.py` | What counts as "the same item" |
| `src/store.py` | The SQLite notebook (transactions, WAL, schema versioning) |
| `src/changes.py` | Compares today with the notebook (pure logic) |
| `src/monitor.py` | Runs a tracked run, the safety guard, the report |
| `src/main.py` | The command-line tool |

## Known limits

- **A renamed product looks like one removal plus one new item.** Identity comes from `key_fields`; nothing can know a rename is the same product. Pick a stable key (such as a SKU) when the site has one.
- Prices are compared as numbers, so a currency change with the same number is not detected.
- No login support, no CAPTCHA solving, no anti-bot evasion, by design. It identifies itself honestly and does not read `robots.txt`, so only point it at sites you have the right to monitor.
- If a page fails, `on_page_failure: skip` stops at that page; it cannot skip over it and continue.

## Roadmap

- [x] Phase 1: extraction engine, YAML config, cleaning
- [x] Phase 2: resilient browser core
- [x] Phase 3: change detection with SQLite
- [ ] Phase 4: Excel/CSV/JSON export and webhook alerts
- [ ] Phase 5: unified CLI, scheduled runs (GitHub Actions), case study