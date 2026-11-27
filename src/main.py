"""
CLI entry point: run an extraction job from a YAML config file.

Usage:
    python -m src.main --config configs/quotes_demo.yaml --output data/quotes.json

Onboarding a new client site means writing a new YAML file in configs/
and pointing --config at it. No code changes needed.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from src.config import load_config
from src.cleaner import clean_records


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a config-driven web extraction job.")
    parser.add_argument("--config", required=True, help="Path to the site's YAML config file")
    parser.add_argument("--output", default="data/output.json", help="Where to write the JSON results")
    parser.add_argument("--price-fields", nargs="*", default=[], help="Field names to parse as prices")
    parser.add_argument("--dedupe-keys", nargs="*", default=[], help="Field names that make a record unique")
    args = parser.parse_args()

    try:
        site_config = load_config(args.config)
    except Exception as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 1

    extractor_config = site_config.to_extractor_config()

    from src.extractor import DynamicExtractor
    extractor = DynamicExtractor(extractor_config)

    print(f"Running extraction for '{site_config.name}'...")
    raw_records = extractor.run()
    print(f"Got {len(raw_records)} raw records.")

    cleaned = clean_records(
        raw_records,
        price_fields=args.price_fields,
        dedupe_keys=args.dedupe_keys or None,
    )
    print(f"{len(cleaned)} records after cleaning.")

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(cleaned, f, indent=2, ensure_ascii=False)

    print(f"Saved to {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
