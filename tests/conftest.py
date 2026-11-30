import pytest

from tests.webhook_server import WebhookServer


@pytest.fixture
def webhook():
    """A fake chat server on this computer. Set webhook.script to make it misbehave."""
    server = WebhookServer().start()
    yield server
    server.stop()


@pytest.fixture
def local_shop():
    """A shop website on this computer that tests can change between runs."""
    from tests.shop_server import Shop
    shop = Shop().start()
    yield shop
    shop.stop()