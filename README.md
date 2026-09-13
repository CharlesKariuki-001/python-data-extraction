# Python Dynamic Web Data Extraction

A reusable Playwright-based extraction engine for JavaScript-rendered websites — built to be pointed at different sites without rewriting the core extraction logic.

## What Problem Does This Solve?

Many modern websites render their real content with JavaScript after the page loads.

A basic `requests` + BeautifulSoup scraper may therefore see only an empty HTML shell instead of the actual data.

This project uses a real browser through Playwright to:

- Render JavaScript-heavy pages
- Wait for content to load
- Extract structured records
- Validate extracted data
- Handle pagination
- Resolve relative URLs correctly
- Save clean CSV and JSON output
- Log failures instead of silently losing data

The goal is to make web data extraction more reliable and reusable.

## Who Is This Useful For?

This project is useful for:

- Businesses whose old `requests`-based scraper stopped working after a site redesign
- Anyone extracting structured data from JavaScript-rendered websites
- Projects involving pagination or client-side rendering
- Teams that need validated CSV or JSON data instead of raw HTML
- Automation workflows that need repeatable web data extraction

## Demo Target

This repository is configured against:

https://quotes.toscrape.com/js/

This is a public website built specifically for scraping practice.

The demo does not require:

- Login credentials
- Personal data
- Authentication bypass
- CAPTCHA bypass

### Important

**The demo target is not the product.**

The actual reusable component is:

`src/extractor.py`

It contains the `DynamicExtractor` class.

The extractor accepts configuration such as:

- Target URL
- Item selector
- Field selectors
- Pagination selector

This means the extraction logic can be reused for another compatible website by changing configuration rather than rewriting the extraction engine.

## Features

- **Playwright-based rendering** — handles JavaScript-heavy pages properly
- **Pagination handling** — follows multiple pages automatically
- **Data validation** — checks extracted fields before accepting records
- **Structured output** — writes clean CSV and JSON
- **Error handling** — handles failures without silently crashing
- **Logging** — records useful information about extraction problems
- **URL resolution** — uses `urljoin` to correctly handle relative pagination links
- **Safety limits** — `max_pages` prevents accidental infinite pagination

## Architecture

```text
DynamicExtractor(
    base_url,
    item_selector,
    field_selectors,
    next_selector
)
        |
        v
Launch browser
        |
        v
Open target page
        |
        v
Wait for items to render
        |
        v
Extract fields
        |
        v
Validate records
        |
        +----------------------+
        |                      |
      Valid                 Invalid
        |                      |
        v                      v
   Keep record            Log warning
                              |
                              v
                         Skip record
        |
        v
Find next page
        |
        v
Resolve URL using urljoin
        |
        v
Repeat until:
- no next page
- max_pages reached
        |
        v
Save CSV + JSON

Installation

Clone the repository:

git clone https://github.com/CharlesKariuki-001/python-data-extraction.git
cd python-data-extraction

Create a virtual environment:

python -m venv .venv

Windows PowerShell:

.venv\Scripts\activate

Install dependencies:

pip install -r requirements.txt

Install the Playwright browser:

playwright install chromium
Running the Extractor

Run:

python -m src.main

The generated data is written to:

data/output.csv
data/output.json

Generated output files are intentionally ignored by Git so that temporary extraction results are not committed to the repository.

Testing

Run the fast unit tests:

pytest -v -m "not integration"

These tests cover important extraction and validation behaviour without requiring a live browser.

To run the complete test suite, including the live end-to-end extraction test:

pytest -v

Make sure Chromium has been installed first:

playwright install chromium
Error Handling

The extractor is designed to fail safely.

Empty page

If a page does not render any expected items within the configured timeout, the extractor logs a warning instead of crashing the entire run.

Missing fields

If a record is missing a required field, that record is logged and skipped instead of being silently saved as incomplete data.

Pagination safety

The max_pages setting provides a hard limit so that pagination cannot continue indefinitely because of a website or selector problem.

URL handling

Pagination URLs are resolved with Python's urljoin rather than manually concatenating strings.

This prevents subtle failures when a website uses different relative or absolute URL formats.

Data Validation

Before records are accepted, the extractor checks that the configured fields exist and contain usable values.

This helps prevent incomplete or malformed records from reaching the final CSV or JSON output.

Limitations
Selectors are specific to the demo target and must be identified when adapting the extractor to another website.
Website structures can change, which may require selector updates.
This demo does not include proxy rotation.
Production deployments may require rate limiting and request pacing depending on the target site's requirements and terms.
The extractor is intended for public or explicitly authorized sources.
Responsible Use

This project is intended for responsible data extraction.

It should not be used to:

Bypass authentication
Bypass CAPTCHAs
Bypass paywalls
Circumvent access controls
Extract data without appropriate authorization

For real client work, I confirm that the client has the right to request and use the data before starting the extraction job.

I also respect the target website's terms, technical restrictions, and appropriate request rates.

What I Learned

Building this project reinforced an important lesson:

Reliable scraping is not simply about getting HTML.

The difficult part is handling the real-world behaviour of websites:

JavaScript rendering
Slow page loads
Missing elements
Changing selectors
Pagination
Relative URLs
Invalid records
Temporary failures

One particularly useful lesson was learning why URL handling matters.

A hardcoded domain or manually concatenated URL can appear to work until a site's relative-link format changes.

Using urljoin provides a much more reliable way of resolving pagination URLs.

Project Structure
python-data-extraction/
│
├── data/
│   └── .gitkeep
│
├── src/
│   ├── __init__.py
│   ├── extractor.py
│   └── main.py
│
├── tests/
│   ├── __init__.py
│   └── test_extractor.py
│
├── .env.example
├── .gitignore
├── pytest.ini
├── requirements.txt
└── README.md
Client Workflow

For a real extraction project, the workflow is:

1. Confirm target website
        ↓
2. Confirm authorization
        ↓
3. Identify required fields
        ↓
4. Inspect website structure
        ↓
5. Configure extraction
        ↓
6. Test extraction
        ↓
7. Validate output
        ↓
8. Deliver structured data
Need Data Extracted From a Specific Website?

Send me the target URL and the fields you need.

I'll first confirm the page structure and extraction requirements, then define the scope, price, and delivery timeline.