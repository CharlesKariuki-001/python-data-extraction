import hmac
import http.client
import json
import logging
import socket
import ssl
import urllib.error

import pytest

from src.notifier import (
    MAX_RESEND_PER_RUN, SIGNATURE_HEADER, TIMESTAMP_HEADER, NotifyError, Outbox, check_url,
    deliver, load_signing_secret, load_webhook_url, send_webhook, sign,
)
from tests.webhook_server import SECRET_PATH, WebhookServer

TOKEN = "SECRET-TOKEN-123"
PAYLOAD = {"text": "Café → ✓ price dropped", "blocks": []}


class Sleeps:
    """Stands in for time.sleep so retry tests run instantly and we can see the waits."""

    def __init__(self):
        self.waits = []

    def __call__(self, seconds):
        self.waits.append(seconds)


def send(server, script=(), **kwargs):
    server.script = list(script)
    sleeps = kwargs.setdefault("sleep", Sleeps())
    kwargs.setdefault("base_delay", 0.5)
    return send_webhook(server.url, PAYLOAD, **kwargs), sleeps


# ---------- the URL is checked, and never repeated ----------

@pytest.mark.parametrize("url", [
    "https://hooks.slack.com/services/T0/B0/XXXX",
    "http://localhost:8080/hook", "http://127.0.0.1:9/hook", "http://[::1]:9/hook",
])
def test_safe_urls_are_accepted(url):
    assert check_url(url) == url


@pytest.mark.parametrize("url, why", [
    ("", "empty"),
    ("   ", "empty"),
    ("http://hooks.example.com/x", "https://"),            # plain http to the internet
    ("ftp://hooks.example.com/x", "https://"),
    ("https://", "no host"),
    ("https://user:pass@hooks.example.com/x", "user name or password"),
    ("https://hooks.example.com/a b", "spaces"),
    ("https://hooks.example.com/a\nb", "spaces"),
    ("https://hooks.example.com:notaport/x", "not a valid web address"),
])
def test_unsafe_urls_are_refused(url, why):
    with pytest.raises(NotifyError, match=why):
        check_url(url)


def test_error_messages_never_repeat_the_url():
    for url in ["http://evil.example.com/SECRET-TOKEN-123", "https://u:p@x.com/SECRET-TOKEN-123",
                "https://x.com/SECRET TOKEN-123"]:
        with pytest.raises(NotifyError) as info:
            check_url(url)
        assert TOKEN not in str(info.value) and "SECRET" not in str(info.value)


def test_url_is_read_from_the_named_environment_variable():
    assert load_webhook_url("HOOK", {"HOOK": " https://x.example.com/a \n"}) == "https://x.example.com/a"


def test_a_missing_variable_explains_how_to_set_it():
    with pytest.raises(NotifyError, match=r"HOOK is not set.*export HOOK="):
        load_webhook_url("HOOK", {})
    with pytest.raises(NotifyError, match="not set"):
        load_webhook_url("HOOK", {"HOOK": "   "})


def test_a_bad_value_names_the_variable_but_not_the_value():
    with pytest.raises(NotifyError) as info:
        load_webhook_url("HOOK", {"HOOK": "http://evil.example.com/SECRET-TOKEN-123"})
    assert "HOOK" in str(info.value) and TOKEN not in str(info.value)


def test_signing_secret_rules():
    assert load_signing_secret("", {}) is None
    assert load_signing_secret("S", {"S": "x" * 16}) == "x" * 16
    with pytest.raises(NotifyError, match="not set"):
        load_signing_secret("S", {})
    with pytest.raises(NotifyError, match="too short"):
        load_signing_secret("S", {"S": "short"})


def test_signature_matches_an_independent_calculation_and_depends_on_everything():
    body = b'{"a": 1}'
    expected = "sha256=" + hmac.new(b"k" * 16, b"1700000000." + body, "sha256").hexdigest()
    assert sign("k" * 16, "1700000000", body) == expected
    assert sign("k" * 16, "1700000001", body) != expected
    assert sign("k" * 16, "1700000000", b'{"a": 2}') != expected
    assert sign("j" * 16, "1700000000", body) != expected


# ---------- sending: the happy path ----------

def test_a_message_is_posted_as_utf8_json(webhook):
    result, sleeps = send(webhook)
    assert result.sent and result.attempts == 1 and result.status == 200 and sleeps.waits == []
    request = webhook.requests[0]
    assert request["path"] == SECRET_PATH
    assert request["headers"]["Content-Type"] == "application/json; charset=utf-8"
    assert json.loads(request["body"].decode("utf-8")) == PAYLOAD          # accents and arrows survive


def test_discord_style_204_counts_as_success(webhook):
    result, _ = send(webhook, [204])
    assert result.sent and result.status == 204


# ---------- retries: temporary trouble ----------

def test_server_errors_are_retried_with_growing_waits(webhook):
    result, sleeps = send(webhook, [500, 503, 200])
    assert result.sent and result.attempts == 3 and len(webhook.requests) == 3
    assert len(sleeps.waits) == 2 and sleeps.waits[0] >= 0.5 and sleeps.waits[1] > sleeps.waits[0]


def test_it_gives_up_after_max_attempts_and_says_why(webhook):
    result, sleeps = send(webhook, [500] * 5, max_attempts=3)
    assert not result.sent and result.attempts == 3 and result.status == 500
    assert "HTTP 500" in result.error and len(webhook.requests) == 3 and len(sleeps.waits) == 2


def test_rate_limiting_waits_as_long_as_the_server_asks(webhook):
    result, sleeps = send(webhook, [{"status": 429, "headers": {"Retry-After": "7"}}, 200])
    assert result.sent and result.attempts == 2 and sleeps.waits[0] >= 7


def test_a_very_long_retry_after_is_not_waited_for(webhook):
    result, sleeps = send(webhook, [{"status": 429, "headers": {"Retry-After": "3600"}}, 200])
    assert not result.sent and len(webhook.requests) == 1 and sleeps.waits == []
    assert "too long" in result.error


def test_silence_times_out_instead_of_hanging(webhook):
    result, _ = send(webhook, [{"delay": 0.8}, {"delay": 0.8}], timeout=0.2, max_attempts=2)
    assert not result.sent and "no answer within 0.2 seconds" in result.error
    assert result.attempts == 2


def test_a_refused_connection_is_a_temporary_failure():
    server = WebhookServer().start()
    url = server.url
    server.stop()                                                           # nothing listens any more
    result = send_webhook(url, PAYLOAD, max_attempts=2, base_delay=0, sleep=Sleeps())
    assert not result.sent and result.attempts == 2 and "could not connect" in result.error


class RaisingOpener:
    def __init__(self, error):
        self.error, self.calls = error, 0

    def open(self, request, timeout=None):
        self.calls += 1
        raise self.error


@pytest.mark.parametrize("error", [
    socket.timeout(), ConnectionResetError(), http.client.RemoteDisconnected("closed"),
    urllib.error.URLError(ConnectionRefusedError()), urllib.error.URLError(socket.timeout()),
])
def test_network_level_errors_are_retried(error):
    opener = RaisingOpener(error)
    result = send_webhook("http://127.0.0.1:9/x", PAYLOAD, max_attempts=3, base_delay=0,
                          sleep=Sleeps(), opener=opener)
    assert not result.sent and opener.calls == 3


# ---------- no retries: permanent trouble ----------

@pytest.mark.parametrize("status", [400, 401, 403, 404, 410])
def test_rejections_are_not_retried(webhook, status):
    result, sleeps = send(webhook, [{"status": status, "body": "no_service"}, 200])
    assert not result.sent and result.attempts == 1 and len(webhook.requests) == 1
    assert f"HTTP {status}" in result.error and "no_service" in result.error      # the server's reason
    assert "wrong or revoked" in result.error and sleeps.waits == []


def test_a_bad_certificate_is_not_retried():
    opener = RaisingOpener(urllib.error.URLError(ssl.SSLCertVerificationError()))
    result = send_webhook("https://hooks.example.com/x", PAYLOAD, max_attempts=3, opener=opener, sleep=Sleeps())
    assert not result.sent and opener.calls == 1 and "certificate" in result.error


def test_redirects_are_refused_and_never_followed(webhook):
    elsewhere = WebhookServer().start()
    try:
        result, _ = send(webhook, [{"status": 302, "headers": {"Location": elsewhere.url}}])
        assert not result.sent and "redirect" in result.error and len(webhook.requests) == 1
        assert elsewhere.requests == []                                     # the message went nowhere else
    finally:
        elsewhere.stop()


# ---------- signing ----------

def test_signed_requests_can_be_verified_by_the_receiver(webhook):
    secret = "a-long-shared-secret-123"
    result, _ = send(webhook, secret=secret)
    assert result.sent
    headers, body = webhook.requests[0]["headers"], webhook.requests[0]["body"]
    assert headers[SIGNATURE_HEADER] == sign(secret, headers[TIMESTAMP_HEADER], body)
    assert secret not in body.decode() and secret not in json.dumps(headers)    # the secret never travels


def test_unsigned_requests_carry_no_signature_headers(webhook):
    send(webhook)
    headers = webhook.requests[0]["headers"]
    assert SIGNATURE_HEADER not in headers and TIMESTAMP_HEADER not in headers


# ---------- the URL stays secret ----------

def test_the_url_never_appears_in_results_or_logs_even_if_the_server_echoes_it(webhook, caplog):
    webhook.script = [{"status": 500, "body": f"error at {webhook.url}"}] * 3
    with caplog.at_level(logging.DEBUG):
        result = send_webhook(webhook.url, PAYLOAD, max_attempts=3, base_delay=0, sleep=Sleeps())
    assert not result.sent
    assert TOKEN not in result.error and TOKEN not in caplog.text
    assert "<webhook>" in result.error


def test_send_refuses_an_unsafe_url_outright():
    with pytest.raises(NotifyError):
        send_webhook("http://example.com/x", PAYLOAD)


def test_an_oversized_message_is_not_sent(webhook):
    result = send_webhook(webhook.url, {"text": "x" * 300_000})
    assert not result.sent and "too large" in result.error and webhook.requests == []


# ---------- the outbox ----------

def test_outbox_round_trip_and_ordering(tmp_path):
    box = Outbox(tmp_path / "outbox")
    assert box.pending("Shop") == []
    box.save("Shop", 12, {"n": 12})
    box.save("Shop", 3, {"n": 3})
    box.save("Other", 5, {"n": 5})
    names = [p.name for p in box.pending("Shop")]
    assert names == ["shop__run000003.json", "shop__run000012.json"]         # oldest first
    assert box.load(box.pending("Shop")[0]) == {"n": 3}
    assert [p.name for p in box.pending("Other")] == ["other__run000005.json"]


def test_outbox_files_cannot_escape_their_folder(tmp_path):
    box = Outbox(tmp_path / "outbox")
    path = box.save("../../etc/passwd", 1, {})
    assert path.parent == tmp_path / "outbox" and ".." not in path.name


def test_outbox_writes_are_atomic_and_overwrite_cleanly(tmp_path):
    box = Outbox(tmp_path)
    box.save("s", 1, {"v": 1})
    box.save("s", 1, {"v": 2})
    assert sorted(p.name for p in tmp_path.iterdir()) == ["s__run000001.json"]
    assert box.load(box.pending("s")[0]) == {"v": 2}


def test_a_damaged_outbox_file_is_set_aside_not_deleted(tmp_path):
    box = Outbox(tmp_path)
    path = box.save("s", 1, {})
    path.write_text("{not json")
    assert box.load(path) is None
    assert box.pending("s") == [] and (tmp_path / "s__run000001.damaged").exists()


def test_remove_is_safe_to_repeat(tmp_path):
    box = Outbox(tmp_path)
    path = box.save("s", 1, {})
    box.remove(path)
    box.remove(path)
    assert box.pending("s") == []


# ---------- deliver: never lose an alert ----------

def run_deliver(server, outbox, payload, run_id=2, **kwargs):
    kwargs.setdefault("max_attempts", 1)
    kwargs.setdefault("sleep", Sleeps())
    return deliver(server.url, "Shop", run_id, payload, outbox, **kwargs)


def test_nothing_to_send_and_nothing_waiting_means_no_traffic(webhook, tmp_path):
    report = run_deliver(webhook, Outbox(tmp_path), None)
    assert not report.sent and not report.failed and webhook.requests == []


def test_a_good_delivery_leaves_the_outbox_empty(webhook, tmp_path):
    box = Outbox(tmp_path)
    report = run_deliver(webhook, box, {"n": 2})
    assert report.sent and not report.failed and box.pending("Shop") == []
    assert webhook.bodies() == [{"n": 2}]


def test_a_failed_delivery_is_saved_without_the_url(webhook, tmp_path):
    box = Outbox(tmp_path)
    webhook.script = [500]
    report = run_deliver(webhook, box, {"n": 2})
    assert report.failed and not report.sent and report.still_pending == 1
    saved = report.saved.read_text()
    assert json.loads(saved)["payload"] == {"n": 2} and TOKEN not in saved and "127.0.0.1" not in saved


def test_the_next_run_resends_old_alerts_first_then_the_new_one(webhook, tmp_path):
    box = Outbox(tmp_path)
    webhook.script = [500]
    run_deliver(webhook, box, {"n": 2}, run_id=2)
    webhook.requests.clear()
    report = run_deliver(webhook, box, {"n": 3}, run_id=3)
    assert report.sent and report.resent == 1 and not report.failed
    assert webhook.bodies() == [{"n": 2}, {"n": 3}] and box.pending("Shop") == []


def test_a_quiet_day_still_resends_whats_waiting(webhook, tmp_path):
    box = Outbox(tmp_path)
    box.save("Shop", 2, {"n": 2})
    report = run_deliver(webhook, box, None, run_id=3)
    assert report.resent == 1 and not report.sent and not report.failed and box.pending("Shop") == []


def test_when_the_webhook_is_still_down_nothing_hammers_it_and_nothing_is_lost(webhook, tmp_path):
    box = Outbox(tmp_path)
    box.save("Shop", 2, {"n": 2})
    webhook.script = [503] * 10
    report = run_deliver(webhook, box, {"n": 3}, run_id=3)
    assert report.failed and report.resent == 0 and len(webhook.requests) == 1   # new alert not even tried
    assert [box.load(p)["n"] for p in box.pending("Shop")] == [2, 3]            # both kept, in order


def test_only_a_few_old_alerts_are_resent_per_run(webhook, tmp_path):
    box = Outbox(tmp_path)
    for n in range(1, 9):
        box.save("Shop", n, {"n": n})
    report = run_deliver(webhook, box, None, run_id=9)
    assert report.resent == MAX_RESEND_PER_RUN == 5 and report.still_pending == 3
    assert [b["n"] for b in webhook.bodies()] == [1, 2, 3, 4, 5]


def test_a_damaged_file_does_not_block_the_others(webhook, tmp_path):
    box = Outbox(tmp_path)
    bad = box.save("Shop", 1, {})
    bad.write_text("garbage")
    box.save("Shop", 2, {"n": 2})
    report = run_deliver(webhook, box, None, run_id=3)
    assert report.resent == 1 and webhook.bodies() == [{"n": 2}]


def test_an_outbox_that_cannot_be_written_is_reported_not_fatal(webhook, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("i am a file, not a folder")
    webhook.script = [500]
    report = run_deliver(webhook, Outbox(blocker / "outbox"), {"n": 2})
    assert report.failed and "could not be saved" in report.error and report.saved is None