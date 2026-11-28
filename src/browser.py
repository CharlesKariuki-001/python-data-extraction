"""
Browser setup: builds the browser "context" the extractor works inside.

A context is like a fresh, private browser profile. This is where we
decide three things before any page loads:

1. WHO we say we are  -> an honest, identifiable user agent.
2. HOW LONG we wait   -> timeouts come from the config, not hardcoded.
3. WHAT we download   -> skip images/fonts/media we never read, so pages
   load faster and use less of the site's bandwidth.

Note what this file does NOT do: it does not disguise the scraper as a
human visitor or try to dodge bot detection. We identify ourselves and
scrape public pages politely.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Iterable

if TYPE_CHECKING:  # only for type hints; avoids a circular import at runtime
    from src.extractor import ResilienceSettings

logger = logging.getLogger(__name__)

# Standard "compatible bot" format (same style search engines use): it
# says what we are and where to find out more.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (compatible; PythonDataExtraction/1.0; "
    "+https://github.com/CharlesKariuki-001/python-data-extraction)"
)


def resolve_user_agent(settings: "ResilienceSettings") -> str:
    """Use the user_agent from the config if given, else the honest default."""
    return settings.user_agent or DEFAULT_USER_AGENT


class ResourceBlocker:
    """
    Decides, for every request the page makes, "download it" or "skip it".

    Playwright calls this object once per request. It also counts both
    outcomes so we can log "blocked 42 requests" later.
    """

    def __init__(self, blocked_types: Iterable[str]):
        self.blocked_types = frozenset(blocked_types)
        self.blocked_count = 0
        self.allowed_count = 0

    def should_block(self, resource_type: str) -> bool:
        return resource_type in self.blocked_types

    def __call__(self, route) -> None:
        if self.should_block(route.request.resource_type):
            self.blocked_count += 1
            route.abort()
        else:
            self.allowed_count += 1
            route.continue_()


def create_context(browser, settings: "ResilienceSettings"):
    """
    Open a browser context configured from the resilience settings.
    Returns (context, blocker) so the caller can read the blocker's
    counts for logging.
    """
    context = browser.new_context(user_agent=resolve_user_agent(settings))
    context.set_default_timeout(settings.navigation_timeout_ms)
    context.set_default_navigation_timeout(settings.navigation_timeout_ms)

    blocked = settings.blocked_resource_types if settings.block_resources else ()
    blocker = ResourceBlocker(blocked)
    if settings.block_resources:
        context.route("**/*", blocker)

    return context, blocker