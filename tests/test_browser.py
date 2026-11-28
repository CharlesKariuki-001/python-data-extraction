from unittest.mock import MagicMock

import pytest

from src.browser import (
    DEFAULT_USER_AGENT,
    ResourceBlocker,
    create_context,
    resolve_user_agent,
)
from src.extractor import ResilienceSettings


def fake_route(resource_type):
    route = MagicMock()
    route.request.resource_type = resource_type
    return route


# ---------- user agent ----------

def test_default_user_agent_is_honest_and_identifiable():
    assert "PythonDataExtraction" in DEFAULT_USER_AGENT
    assert "github.com/CharlesKariuki-001" in DEFAULT_USER_AGENT


def test_resolve_user_agent_uses_default_when_none():
    assert resolve_user_agent(ResilienceSettings()) == DEFAULT_USER_AGENT


def test_resolve_user_agent_uses_custom_value():
    settings = ResilienceSettings(user_agent="MyClientBot/2.0")
    assert resolve_user_agent(settings) == "MyClientBot/2.0"


# ---------- resource blocker ----------

@pytest.mark.parametrize("kind", ["image", "font", "media"])
def test_blocks_heavy_types_by_default(kind):
    blocker = ResourceBlocker(("image", "font", "media"))
    assert blocker.should_block(kind) is True


@pytest.mark.parametrize("kind", ["document", "script", "xhr", "fetch", "stylesheet"])
def test_never_blocks_types_the_page_needs(kind):
    blocker = ResourceBlocker(("image", "font", "media"))
    assert blocker.should_block(kind) is False


def test_handler_aborts_blocked_and_continues_allowed():
    blocker = ResourceBlocker(("image",))
    img, doc = fake_route("image"), fake_route("document")
    blocker(img)
    blocker(doc)
    img.abort.assert_called_once()
    img.continue_.assert_not_called()
    doc.continue_.assert_called_once()
    doc.abort.assert_not_called()


def test_handler_counts_both_outcomes():
    blocker = ResourceBlocker(("image",))
    for kind in ["image", "image", "document", "script"]:
        blocker(fake_route(kind))
    assert blocker.blocked_count == 2
    assert blocker.allowed_count == 2


def test_empty_block_list_blocks_nothing():
    blocker = ResourceBlocker(())
    assert blocker.should_block("image") is False


# ---------- create_context ----------

def make_browser():
    browser = MagicMock()
    return browser, browser.new_context.return_value


def test_create_context_applies_user_agent_and_timeouts():
    browser, context = make_browser()
    settings = ResilienceSettings(navigation_timeout_ms=12345, user_agent="Bot/1")
    create_context(browser, settings)
    browser.new_context.assert_called_once_with(user_agent="Bot/1")
    context.set_default_timeout.assert_called_once_with(12345)
    context.set_default_navigation_timeout.assert_called_once_with(12345)


def test_create_context_installs_blocker_when_enabled():
    browser, context = make_browser()
    _, blocker = create_context(browser, ResilienceSettings(block_resources=True))
    context.route.assert_called_once_with("**/*", blocker)
    assert blocker.blocked_types == frozenset(("image", "font", "media"))


def test_create_context_skips_blocker_when_disabled():
    browser, context = make_browser()
    _, blocker = create_context(browser, ResilienceSettings(block_resources=False))
    context.route.assert_not_called()
    assert blocker.should_block("image") is False