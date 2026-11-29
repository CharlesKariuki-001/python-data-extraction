import pytest

from tests.webhook_server import WebhookServer


@pytest.fixture
def webhook():
    """A fake chat server on this computer. Set webhook.script to make it misbehave."""
    server = WebhookServer().start()
    yield server
    server.stop()