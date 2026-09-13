"""
CLI entry point. Configures the extractor for the demo target
(quotes.toscrape.com/js - a public, JS-rendered site built for
practicing scraping, with no login or personal data involved) and
writes results to both CSV and JSON.

To point this at a different site, only this configuration needs to
change - extractor.py itself doesn't know or care what site it's
scraping.
"""

import asyncio
import csv
import json
import logging
import os

from src.extractor import DynamicExtractor

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger(__name__)

# --- Site-specific configuration lives here, and only here ---
TARGET_URL = "https://quotes.toscrape.com/js/"
ITEM_SELECTOR = ".quote"
FIELD_SELECTORS = {"quote": ".text", "author": ".author"}
NEXT_SELECTOR = "li.next a"
MAX_PAGES = 5
# ---------------------------------------------------------------


async def run_extraction() -> list[dict]:
    extractor = DynamicExtractor(
        base_url=TARGET_URL,
        item_selector=ITEM_SELECTOR,
        field_selectors=FIELD_SELECTORS,
        next_selector=NEXT_SELECTOR,
        headless=True,
        max_pages=MAX_PAGES,
    )
    return await extractor.run()


def save_results(results: list[dict], output_dir: str = "data") -> None:
    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, "output.csv")
    json_path = os.path.join(output_dir, "output.json")

    fieldnames = list(FIELD_SELECTORS.keys())

    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(results)
    logger.info("Wrote %s records to %s", len(results), csv_path)

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    logger.info("Wrote %s records to %s", len(results), json_path)


def main() -> None:
    logger.info("Starting extraction from %s", TARGET_URL)
    results = asyncio.run(run_extraction())

    if not results:
        logger.error("Zero valid records extracted - check selectors or target site")
        return

    save_results(results)
    logger.info("Done. %s total records.", len(results))


if __name__ == "__main__":
    main()
