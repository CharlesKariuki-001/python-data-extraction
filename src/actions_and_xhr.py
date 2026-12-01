"""
Pre-extract actions and background JSON interception.

Two helpers for pages whose data only appears after JavaScript runs:

1. `execute_pre_extract_actions`: a short, ordered list of page actions
   (scroll, click, wait) run after the page loads and before items are
   read. Typical use: scroll so lazy-loaded rows appear, or click a
   "show price" button the site's own visitors would click.

2. `XHRInterceptor`: many sites load their product data from a JSON API
   after the page shell arrives. Reading that JSON is more reliable than
   reading the rendered DOM, so the interceptor listens to the page's
   responses, keeps the JSON ones whose URL matches a configured pattern,
   and turns them into the same {field: text} records the CSS path makes.

Only the page's own, ordinary responses are read. Nothing is replayed,
altered or requested on the site's behalf.

This module imports nothing from the rest of `src`, so config.py,
extractor.py and fast_http.py can all import it without a cycle.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

from playwright.sync_api import Error as PlaywrightError

logger = logging.getLogger(__name__)

WARNING_ACTION_FAILED = "action_failed"
WARNING_XHR_EMPTY = "xhr_capture_empty"

SCROLL_SCRIPT = (
    "window.scrollTo(0, Math.max(document.body ? document.body.scrollHeight : 0, "
    "document.documentElement.scrollHeight))"
)


# --------------------------------------------------------------------------
# Errors and settings
# --------------------------------------------------------------------------

class ActionError(Exception):
    """A required pre-extract action could not be completed."""

    def __init__(self, message: str, *, action: str = "", selector: str = ""):
        super().__init__(message)
        self.action = action
        self.selector = selector


@dataclass
class XHRSettings:
    """Engine-side settings for background JSON capture."""
    url_pattern: str
    field_map: dict
    items_path: str = ""          # "" = the payload itself is the list of items


# --------------------------------------------------------------------------
# Action schema (shared by config validation and the executor)
# --------------------------------------------------------------------------

# name -> {key: (default, kind)}. A default of None marks a required key.
_ACTION_SCHEMA: Dict[str, Dict[str, Tuple[Any, str]]] = {
    "scroll_to_bottom": {
        "steps": (3, "int:1:50"),
        "delay_ms": (500, "int:0:60000"),
    },
    "click": {
        "selector": (None, "text"),
        "optional": (False, "bool"),
        "timeout_ms": (5000, "int:100:120000"),
    },
    "wait_for": {
        "selector": (None, "text"),
        "timeout_ms": (5000, "int:100:120000"),
        "optional": (False, "bool"),
    },
    "wait_ms": {
        "ms": (None, "int:0:120000"),
    },
}
SUPPORTED_ACTIONS = tuple(_ACTION_SCHEMA)


def _check_value(label: str, key: str, value: Any, kind: str) -> Any:
    if kind == "text":
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{label}: {key!r} must be non-blank text")
        return value
    if kind == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{label}: {key!r} must be true or false")
        return value
    _, low, high = kind.split(":")
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label}: {key!r} must be a whole number")
    if not int(low) <= value <= int(high):
        raise ValueError(f"{label}: {key!r} must be between {low} and {high} (got {value})")
    return value


def validate_actions(actions: Any) -> List[dict]:
    """
    Check a `pre_extract_actions` list and return it with defaults filled
    in. Raises ValueError with a message naming the offending entry.
    """
    if actions is None:
        return []
    if not isinstance(actions, (list, tuple)):
        raise ValueError("pre_extract_actions must be a list of action objects")
    if len(actions) > 30:
        raise ValueError("pre_extract_actions allows at most 30 actions")

    cleaned: List[dict] = []
    for index, raw in enumerate(actions, start=1):
        label = f"pre_extract_actions[{index}]"
        if not isinstance(raw, dict):
            raise ValueError(f"{label} must be an object with an 'action' key")
        name = raw.get("action")
        if name not in _ACTION_SCHEMA:
            raise ValueError(
                f"{label}: unknown action {name!r}. Supported: {list(SUPPORTED_ACTIONS)}"
            )
        schema = _ACTION_SCHEMA[name]
        unknown = sorted(set(raw) - set(schema) - {"action"})
        if unknown:
            raise ValueError(
                f"{label} ({name}): unknown key(s) {unknown}. Allowed: {sorted(schema)}"
            )
        entry: Dict[str, Any] = {"action": name}
        for key, (default, kind) in schema.items():
            if key in raw:
                entry[key] = _check_value(f"{label} ({name})", key, raw[key], kind)
            elif default is None:
                raise ValueError(f"{label} ({name}): {key!r} is required")
            else:
                entry[key] = default
        cleaned.append(entry)
    return cleaned


# --------------------------------------------------------------------------
# Action executor
# --------------------------------------------------------------------------

def execute_pre_extract_actions(page, actions: Iterable[dict]) -> List[dict]:
    """
    Run `actions` in order on a loaded Playwright page. Each entry should
    already be validated (see `validate_actions`). Returns one result dict
    per action: {"index", "action", "status"} where status is "done" or
    "skipped" (an optional action that found nothing). A required action
    that cannot be completed raises ActionError.
    """
    steps = list(actions)
    results: List[dict] = []
    total = len(steps)

    for index, step in enumerate(steps, start=1):
        name = step["action"]
        status = "done"

        if name == "scroll_to_bottom":
            for _ in range(step.get("steps", 3)):
                page.evaluate(SCROLL_SCRIPT)
                delay = step.get("delay_ms", 500)
                if delay:
                    page.wait_for_timeout(delay)

        elif name == "click":
            selector = step["selector"]
            timeout = step.get("timeout_ms", 5000)
            if step.get("optional", False):
                element = page.query_selector(selector)
                if element is None:
                    status = "skipped"
                else:
                    try:
                        element.click(timeout=timeout)
                    except PlaywrightError as exc:
                        logger.info("Optional click on %r failed, continuing: %s", selector, exc)
                        status = "skipped"
            else:
                try:
                    page.click(selector, timeout=timeout)
                except PlaywrightError as exc:
                    raise ActionError(
                        f"click on {selector!r} failed: {exc}", action=name, selector=selector,
                    ) from exc

        elif name == "wait_for":
            selector = step["selector"]
            try:
                page.wait_for_selector(selector, timeout=step.get("timeout_ms", 5000))
            except PlaywrightError as exc:
                if step.get("optional", False):
                    logger.info("Optional wait_for %r timed out, continuing", selector)
                    status = "skipped"
                else:
                    raise ActionError(
                        f"wait_for {selector!r} timed out: {exc}", action=name, selector=selector,
                    ) from exc

        elif name == "wait_ms":
            page.wait_for_timeout(step["ms"])

        else:  # unreachable for validated actions; fail loudly rather than skip silently
            raise ActionError(f"unknown action {name!r}", action=str(name))

        logger.info("pre_extract_action %d/%d %s -> %s", index, total, name, status)
        results.append({"index": index, "action": name, "status": status})
    return results


def action_failed_warning(exc: ActionError, url: Optional[str]) -> dict:
    return {
        "code": WARNING_ACTION_FAILED,
        "url": url,
        "action": exc.action,
        "selector": exc.selector,
        "message": str(exc),
    }


# --------------------------------------------------------------------------
# JSON helpers (also used by fast_http.py)
# --------------------------------------------------------------------------

_MISSING = object()


def get_path(data: Any, path: str) -> Any:
    """
    Follow a dot-notation path ("data.items", "pricing.amount", "rows.0.id").
    Digits index into lists. Returns None when any step is missing. An empty
    path returns `data` itself.
    """
    if path == "" or path is None:
        return data
    current = data
    for part in path.split("."):
        if isinstance(current, dict):
            current = current.get(part, _MISSING)
        elif isinstance(current, list) and part.isdigit():
            index = int(part)
            current = current[index] if index < len(current) else _MISSING
        else:
            return None
        if current is _MISSING:
            return None
    return current


def value_to_text(value: Any) -> Optional[str]:
    """A JSON value as clean text, or None. Objects and lists become compact JSON."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str)


def extract_records_from_json(data: Any, items_path: str, field_map: Dict[str, str]) -> List[dict]:
    """
    Pull records out of a parsed JSON payload. `items_path` locates the list
    of items (a single object is treated as a list of one); `field_map` maps
    each output field name to a dot path inside one item. Items that are not
    objects are skipped.
    """
    items = get_path(data, items_path)
    if items is None:
        return []
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return []
    records = []
    for item in items:
        if not isinstance(item, dict):
            continue
        records.append({name: value_to_text(get_path(item, path)) for name, path in field_map.items()})
    return records


# --------------------------------------------------------------------------
# XHR / Fetch interceptor
# --------------------------------------------------------------------------

class XHRInterceptor:
    """
    Listens to a page's responses and keeps the JSON ones whose URL matches
    `settings.url_pattern` (a plain substring, or a regular expression).

    Attach BEFORE navigating:

        interceptor = XHRInterceptor(settings)
        interceptor.attach(page)
        page.goto(url)
        records = interceptor.harvest()

    The handler only records which responses matched. Bodies are read and
    parsed in `harvest()`, after the page has finished loading, so no page
    calls are made from inside an event callback.
    """

    def __init__(self, settings: XHRSettings, max_responses: int = 100):
        self.settings = settings
        self.max_responses = max_responses
        self._matched: list = []
        self.matched_count = 0
        self.parse_failures = 0
        try:
            self._regex = re.compile(settings.url_pattern)
        except re.error:
            self._regex = None   # not a valid regex: substring matching only

    def attach(self, page) -> None:
        page.on("response", self._on_response)

    def matches_url(self, url: str) -> bool:
        pattern = self.settings.url_pattern
        if pattern in url:
            return True
        return bool(self._regex and self._regex.search(url))

    def _on_response(self, response) -> None:
        try:
            status = getattr(response, "status", 200)
            if isinstance(status, int) and status >= 400:
                return
            headers = getattr(response, "headers", None) or {}
            content_type = str(headers.get("content-type", "")).lower()
            if content_type and "json" not in content_type:
                return
            if not self.matches_url(response.url):
                return
            self.matched_count += 1
            if len(self._matched) < self.max_responses:
                self._matched.append(response)
        except Exception as exc:  # noqa: BLE001 - a listener must never break the page
            logger.debug("Ignoring response that could not be inspected: %s", exc)

    def harvest(self) -> List[dict]:
        """
        Parse every kept response into records. Unreadable or malformed
        bodies are logged and skipped. Identical records (the same request
        fired twice by the page) are returned once, in first-seen order.
        """
        records: List[dict] = []
        seen = set()
        for response in self._matched:
            try:
                payload = json.loads(response.text())
            except Exception as exc:  # noqa: BLE001
                self.parse_failures += 1
                logger.warning("Could not read JSON from %s: %s", getattr(response, "url", "?"), exc)
                continue
            for record in extract_records_from_json(
                    payload, self.settings.items_path, self.settings.field_map):
                row_key = tuple(sorted(record.items()))
                if row_key in seen:
                    continue
                seen.add(row_key)
                records.append(record)
        return records


def xhr_empty_warning(url: Optional[str], interceptor: XHRInterceptor) -> dict:
    return {
        "code": WARNING_XHR_EMPTY,
        "url": url,
        "matched_responses": interceptor.matched_count,
        "parse_failures": interceptor.parse_failures,
        "message": (
            f"No records came from background JSON matching {interceptor.settings.url_pattern!r} "
            f"({interceptor.matched_count} matching response(s), "
            f"{interceptor.parse_failures} unreadable); using the page's HTML instead."
        ),
    }