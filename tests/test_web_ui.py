"""
Offline tests for src/web_ui.py. The browser extractor and DNS lookups are replaced, so nothing here touches
the network or starts Chromium.
"""
from __future__ import annotations

import io
import json
import socket
import threading
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from src import web_ui
from src.web_ui import DemoRunError, RateLimiter, RawItem, UnsafeURLError

PUBLIC_IP = "93.184.216.34"
DNS_TABLE = {
    "example.com": [PUBLIC_IP],
    "shop.example.com": [PUBLIC_IP],
    "internal.example.test": ["10.0.0.9"],
    "mixed.example.test": [PUBLIC_IP, "10.0.0.9"],
    "metadata-alias.example.test": ["169.254.169.254"],
    "v6-loopback.example.test": ["::1"],
}
CUSTOM_BODY = {
    "preset": "custom",
    "url": "https://shop.example.com/catalog",
    "item_selector": "div.item",
    "title_selector": "h2",
    "price_selector": "span.price",
}


def fake_resolver(host):
    if host in DNS_TABLE:
        return list(DNS_TABLE[host])
    raise socket.gaierror("unknown host in offline test")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    template = tmp_path / "index.html"
    template.write_text("<html><body>demo-dashboard-marker</body></html>", encoding="utf-8")
    monkeypatch.setattr(web_ui, "TEMPLATE_PATH", template)
    monkeypatch.setattr(web_ui, "RUNS_ROOT", tmp_path / "web_runs")
    monkeypatch.setattr(web_ui, "_resolve_host", fake_resolver)

    calls = []

    def fake_extract(spec):
        calls.append(spec)
        return [
            RawItem("Alpha  Widget", "$10.50", 1),
            RawItem("Beta Gadget", "£1,299.99", 1),
            RawItem("", "$5.00", 1),                    # missing title
            RawItem("Gamma Gizmo", "N/A", 2),           # unreadable price
            RawItem("alpha widget", "$10.50", 2),       # duplicate of the first
        ]

    monkeypatch.setattr(web_ui, "extract_items", fake_extract)
    web_ui.ip_limiter.reset()
    web_ui.global_limiter.reset()
    yield SimpleNamespace(client=TestClient(web_ui.app), calls=calls, root=tmp_path / "web_runs")
    web_ui.ip_limiter.reset()
    web_ui.global_limiter.reset()


def run_books(env, **extra):
    return env.client.post("/api/demo-run", json={"preset": "books", **extra})


# ------------------------------------------------------------ pages and health

def test_index_is_served(env):
    response = env.client.get("/")
    assert response.status_code == 200
    assert "demo-dashboard-marker" in response.text
    assert response.headers["content-type"].startswith("text/html")


def test_index_reports_missing_template(env, monkeypatch, tmp_path):
    monkeypatch.setattr(web_ui, "TEMPLATE_PATH", tmp_path / "nope.html")
    assert env.client.get("/").status_code == 500


def test_health(env):
    response = env.client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "healthy"}


def test_api_docs_are_not_exposed(env):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert env.client.get(path).status_code == 404


def test_responses_carry_protective_headers(env):
    response = env.client.get("/health")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"


def test_oversized_body_is_refused(env):
    response = env.client.post("/api/demo-run", content=b"x" * (web_ui.MAX_BODY_BYTES + 1),
                               headers={"content-type": "application/json"})
    assert response.status_code == 413


# ----------------------------------------------------------- SSRF protection

BLOCKED_URLS = [
    "http://localhost/",
    "http://LOCALHOST:80/admin",
    "http://sub.localhost/",
    "http://127.0.0.1/",
    "http://127.1/",
    "http://2130706433/",                           # 127.0.0.1 written as one number
    "http://0x7f.0.0.1/",
    "http://0.0.0.0/",
    "http://10.0.0.5/",
    "http://10.255.255.255/",
    "http://172.16.0.1/",
    "http://172.31.255.255/",
    "http://192.168.1.1/",
    "http://169.254.169.254/latest/meta-data/",
    "http://100.64.0.1/",                           # carrier-grade NAT range
    "http://[::1]/",
    "http://[::ffff:127.0.0.1]/",
    "http://[::ffff:10.1.2.3]/",
    "http://[fe80::1]/",
    "http://[fd00::1]/",
    "http://metadata.google.internal/computeMetadata/v1/",
    "http://printer.local/",
    "http://internal.example.test/",                # name that resolves to a private address
    "http://mixed.example.test/",                   # one public and one private answer
    "http://metadata-alias.example.test/",          # name that resolves to the metadata address
    "http://v6-loopback.example.test/",
    "http://unresolvable.example.test/",
    "file:///etc/passwd",
    "ftp://example.com/",
    "javascript:alert(1)",
    "http://user:pass@example.com/",
    "http://example.com@127.0.0.1/",
    "http://example.com:8080/",
    "http://example.com:22/",
    "http://exa mple.com/",
    "http:///nohost",
    "not a url",
]


@pytest.mark.parametrize("url", BLOCKED_URLS)
def test_demo_run_blocks_unsafe_urls(env, url):
    response = env.client.post("/api/demo-run", json={**CUSTOM_BODY, "url": url})
    assert response.status_code == 400, url
    assert env.calls == []                          # the extractor was never reached


@pytest.mark.parametrize("url", ["http://172.15.255.255/", "http://172.32.0.1/", "http://192.169.0.1/",
                                 "http://8.8.8.8/", "https://example.com/path?q=1#frag"])
def test_validator_accepts_public_addresses(url):
    assert web_ui.validate_public_url(url, resolver=fake_resolver)


def test_validator_drops_fragment():
    assert web_ui.validate_public_url("https://example.com/a?b=1#c", resolver=fake_resolver) == \
        "https://example.com/a?b=1"


def test_validator_rejects_blank():
    with pytest.raises(UnsafeURLError):
        web_ui.validate_public_url("   ")


def test_missing_url_is_a_400(env):
    assert env.client.post("/api/demo-run", json={**CUSTOM_BODY, "url": ""}).status_code == 400


@pytest.mark.parametrize("field", ["item_selector", "title_selector", "price_selector"])
def test_custom_run_needs_every_selector(env, field):
    assert env.client.post("/api/demo-run", json={**CUSTOM_BODY, field: ""}).status_code == 400


@pytest.mark.parametrize("selector", ["xpath=//div", "//div", "text=hello", "div >> span", "div\nspan"])
def test_non_css_selectors_are_refused(env, selector):
    assert env.client.post("/api/demo-run", json={**CUSTOM_BODY, "item_selector": selector}).status_code == 400


def test_unknown_preset_is_a_400(env):
    assert env.client.post("/api/demo-run", json={"preset": "nonsense"}).status_code == 400


# ------------------------------------------------------------- rate limiting

def test_seventh_run_from_one_ip_gets_429(env):
    for _ in range(6):
        assert run_books(env).status_code == 200
    blocked = run_books(env)
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1


def test_rate_limit_is_per_ip(env):
    headers_a = {"x-forwarded-for": "203.0.113.10"}
    headers_b = {"x-forwarded-for": "203.0.113.11"}
    for _ in range(6):
        assert env.client.post("/api/demo-run", json={"preset": "books"}, headers=headers_a).status_code == 200
    assert env.client.post("/api/demo-run", json={"preset": "books"}, headers=headers_a).status_code == 429
    assert env.client.post("/api/demo-run", json={"preset": "books"}, headers=headers_b).status_code == 200


def test_spoofed_forwarded_for_prefix_does_not_reset_the_limit(env):
    for index in range(6):                           # the caller invents a new left-most address every time
        headers = {"x-forwarded-for": f"198.51.100.{index}, 203.0.113.50"}
        assert env.client.post("/api/demo-run", json={"preset": "books"}, headers=headers).status_code == 200
    headers = {"x-forwarded-for": "198.51.100.99, 203.0.113.50"}
    assert env.client.post("/api/demo-run", json={"preset": "books"}, headers=headers).status_code == 429


def test_blocked_urls_also_count_against_the_limit(env):
    for _ in range(6):
        assert env.client.post("/api/demo-run", json={**CUSTOM_BODY, "url": "http://127.0.0.1/"}).status_code == 400
    assert env.client.post("/api/demo-run", json={**CUSTOM_BODY, "url": "http://127.0.0.1/"}).status_code == 429


def test_global_limit_applies_across_ips(env, monkeypatch):
    monkeypatch.setattr(web_ui, "global_limiter", RateLimiter(2, 3600))
    for index in range(2):
        headers = {"x-forwarded-for": f"203.0.113.{index}"}
        assert env.client.post("/api/demo-run", json={"preset": "books"}, headers=headers).status_code == 200
    headers = {"x-forwarded-for": "203.0.113.77"}
    assert env.client.post("/api/demo-run", json={"preset": "books"}, headers=headers).status_code == 429


def test_rate_limiter_window_slides():
    now = [1000.0]
    limiter = RateLimiter(2, 60, clock=lambda: now[0])
    assert limiter.hit("a") == (True, 0)
    now[0] += 10
    assert limiter.hit("a") == (True, 0)
    allowed, retry = limiter.hit("a")
    assert not allowed and retry == 50
    now[0] += 51                                     # the first hit has aged out
    assert limiter.hit("a") == (True, 0)
    assert limiter.hit("other") == (True, 0)


def test_rate_limiter_forgets_idle_keys_when_full():
    now = [0.0]
    limiter = RateLimiter(1, 10, max_keys=3, clock=lambda: now[0])
    for key in ("a", "b", "c"):
        limiter.hit(key)
    now[0] += 11
    assert limiter.hit("d") == (True, 0)
    assert len(limiter._hits) <= 3


def test_rate_limiter_never_exceeds_key_cap_when_all_active():
    limiter = RateLimiter(5, 3600, max_keys=3, clock=lambda: 1.0)
    for key in ("a", "b", "c", "d", "e"):
        limiter.hit(key)
    assert len(limiter._hits) <= 3


def test_busy_server_answers_503(env, monkeypatch):
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(web_ui, "_run_slots", slots)
    response = run_books(env)
    assert response.status_code == 503
    assert env.calls == []


# --------------------------------------------------------------- page limit

def test_every_run_is_capped_at_two_pages(env):
    assert run_books(env, max_pages=50).status_code == 200
    assert env.client.post("/api/demo-run", json={**CUSTOM_BODY, "max_pages": 999}).status_code == 200
    assert [spec.max_pages for spec in env.calls] == [2, 2]
    assert web_ui.MAX_PAGES == 2


# ---------------------------------------------------------- run id validation

# Literal "../" segments are collapsed by HTTP clients before a request is sent, so those forms are checked
# against the validator directly (below); the percent-encoded forms travel through the real endpoint.
RAW_TRAVERSAL_IDS = ["..", "../..", "../../etc/passwd", str(uuid.uuid4()) + "/..", "a/../b", "/etc/passwd"]

TRAVERSAL_IDS = [
    "....",
    "..%2F..%2Fetc%2Fpasswd",
    "%2e%2e%2f%2e%2e%2fetc%2fpasswd",
    "..%5C..%5Cwindows",
    "not-a-uuid",
    "",
    "123e4567-e89b-12d3-a456-426614174000",          # a valid UUID, but version 1
    str(uuid.uuid4()).upper(),                       # canonical form is lowercase
    str(uuid.uuid4()) + "%2F..",
    str(uuid.uuid4()) + "x",
    "0" * 36,
]


@pytest.mark.parametrize("run_id", TRAVERSAL_IDS)
def test_download_rejects_bad_run_ids(env, run_id):
    response = env.client.get(f"/api/download/{run_id}/csv")
    assert response.status_code == 400, run_id


@pytest.mark.parametrize("run_id", RAW_TRAVERSAL_IDS + TRAVERSAL_IDS)
def test_require_run_id_rejects_path_pieces(run_id):
    with pytest.raises(HTTPException) as caught:
        web_ui.require_run_id(run_id)
    assert caught.value.status_code == 400


def test_require_run_id_accepts_a_fresh_uuid4():
    run_id = str(uuid.uuid4())
    assert web_ui.require_run_id(run_id) == run_id


def test_download_rejects_unknown_format(env):
    run_id = str(uuid.uuid4())
    assert env.client.get(f"/api/download/{run_id}/exe").status_code == 400
    assert env.client.get(f"/api/download/{run_id}/CSV").status_code == 400
    assert env.client.get(f"/api/download/{run_id}/../xlsx").status_code in (400, 404)


def test_download_of_unknown_run_is_404(env):
    assert env.client.get(f"/api/download/{uuid.uuid4()}/csv").status_code == 404


def test_symlinked_run_folder_is_never_served(env, tmp_path):
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "results.csv").write_text("top secret", encoding="utf-8")
    env.root.mkdir(parents=True)
    run_id = str(uuid.uuid4())
    (env.root / run_id).symlink_to(secret, target_is_directory=True)
    assert env.client.get(f"/api/download/{run_id}/csv").status_code == 404


def test_symlinked_export_file_is_never_served(env, tmp_path):
    outside = tmp_path / "outside.csv"
    outside.write_text("top secret", encoding="utf-8")
    run_id = str(uuid.uuid4())
    (env.root / run_id).mkdir(parents=True)
    (env.root / run_id / "results.csv").symlink_to(outside)
    assert env.client.get(f"/api/download/{run_id}/csv").status_code == 404


# ------------------------------------------------- successful run and downloads

def test_successful_run_and_all_three_downloads(env):
    response = run_books(env)
    assert response.status_code == 200
    body = response.json()

    uuid.UUID(body["run_id"], version=4)
    assert body["stats"]["total"] == 5
    assert body["stats"]["valid"] == 2
    assert body["stats"]["quarantined"] == 3
    assert body["stats"]["duration_s"] >= 0
    assert set(body["downloads"]) == {"xlsx", "csv", "json"}
    assert body["downloads"]["csv"] == f"/api/download/{body['run_id']}/csv"

    by_title = {r["title"]: r for r in body["records"] if r["status"] == "valid"}
    assert by_title["Alpha Widget"]["price"] == 10.5 and by_title["Alpha Widget"]["currency"] == "USD"
    assert by_title["Beta Gadget"]["price"] == 1299.99 and by_title["Beta Gadget"]["currency"] == "GBP"
    reasons = sorted(r["reason"] for r in body["records"] if r["status"] == "quarantined")
    assert reasons == ["duplicate of an earlier record", "missing title", "unreadable price"]

    csv_response = env.client.get(body["downloads"]["csv"])
    assert csv_response.status_code == 200
    assert csv_response.headers["content-type"].startswith("text/csv")
    assert "attachment" in csv_response.headers["content-disposition"]
    lines = csv_response.content.decode("utf-8-sig").splitlines()
    assert lines[0] == "status,title,price,currency,price_raw,page,reason"
    assert len(lines) == 6

    json_response = env.client.get(body["downloads"]["json"])
    assert json_response.status_code == 200
    document = json.loads(json_response.content)
    assert document["stats"] == body["stats"]
    assert len(document["records"]) == 5

    xlsx_response = env.client.get(body["downloads"]["xlsx"])
    assert xlsx_response.status_code == 200
    workbook = load_workbook(io.BytesIO(xlsx_response.content))
    assert workbook.sheetnames == ["Valid", "Quarantined"]
    assert workbook["Valid"].max_row == 3            # header + 2 valid records
    assert workbook["Quarantined"].max_row == 4      # header + 3 quarantined records
    assert workbook["Valid"]["B2"].value == 10.5


def test_custom_run_with_a_public_url_passes_the_selectors_through(env):
    response = env.client.post("/api/demo-run", json=CUSTOM_BODY)
    assert response.status_code == 200
    spec = env.calls[0]
    assert spec.url == "https://shop.example.com/catalog"
    assert (spec.item_selector, spec.title_selector, spec.price_selector) == ("div.item", "h2", "span.price")


def test_preset_ignores_client_supplied_url(env):
    response = env.client.post("/api/demo-run", json={"preset": "books", "url": "http://127.0.0.1/"})
    assert response.status_code == 200
    assert env.calls[0].url == web_ui.PRESETS["books"].url


def test_run_with_no_matching_items_is_a_422(env, monkeypatch):
    monkeypatch.setattr(web_ui, "extract_items", lambda spec: [])
    assert run_books(env).status_code == 422
    assert not any(env.root.glob("*")) if env.root.exists() else True


def test_extractor_errors_keep_their_status(env, monkeypatch):
    def failing(spec):
        raise DemoRunError(504, "The target site took too long to respond.")

    monkeypatch.setattr(web_ui, "extract_items", failing)
    response = run_books(env)
    assert response.status_code == 504
    assert "too long" in response.json()["detail"]


def test_unexpected_errors_do_not_leak_details(env, monkeypatch):
    def exploding(spec):
        raise RuntimeError("secret internal path /srv/app/key.pem")

    monkeypatch.setattr(web_ui, "extract_items", exploding)
    response = run_books(env)
    assert response.status_code == 500
    assert "secret" not in response.text


def test_slot_is_released_after_a_failure(env, monkeypatch):
    monkeypatch.setattr(web_ui, "_run_slots", threading.BoundedSemaphore(1))
    monkeypatch.setattr(web_ui, "extract_items", lambda spec: (_ for _ in ()).throw(DemoRunError(502, "x")))
    assert run_books(env).status_code == 502
    monkeypatch.setattr(web_ui, "extract_items", lambda spec: [RawItem("A", "$1", 1)])
    assert run_books(env).status_code == 200


# ------------------------------------------------------------------- cleaning

@pytest.mark.parametrize("text, amount, currency", [
    ("$10.50", 10.5, "USD"),
    ("£51.77", 51.77, "GBP"),
    ("€ 1.299,99", 1299.99, "EUR"),
    ("12,50 €", 12.5, "EUR"),
    ("1,299.99", 1299.99, None),
    ("1 299,99 EUR", 1299.99, "EUR"),
    ("KSh 1,200", 1200.0, "KES"),
    ("USD 20", 20.0, "USD"),
    ("1.299.999", 1299999.0, None),
    ("Price: $0.99 each", 0.99, "USD"),
])
def test_parse_price(text, amount, currency):
    assert web_ui.parse_price(text) == (amount, currency)


@pytest.mark.parametrize("text", ["", "N/A", "free", "contact us", "$99999999999"])
def test_parse_price_unreadable(text):
    assert web_ui.parse_price(text)[0] is None


def test_clean_items_quarantines_instead_of_dropping():
    records = web_ui.clean_items([
        RawItem("  Good \n item ", " $3 ", 1),
        RawItem("No price", "", 1),
        RawItem("", "$3", 1),
        RawItem("Bad price", "soon", 2),
        RawItem("good item", "$3.00", 2),
    ])
    assert [r.status for r in records] == ["valid", "quarantined", "quarantined", "quarantined", "quarantined"]
    assert records[0].title == "Good item"
    assert [r.reason for r in records[1:]] == ["missing price", "missing title", "unreadable price",
                                               "duplicate of an earlier record"]


def test_long_titles_are_truncated():
    record = web_ui.clean_items([RawItem("x" * 1000, "$1", 1)])[0]
    assert len(record.title) == web_ui.MAX_TITLE_LENGTH


def test_formula_like_text_cannot_run_in_spreadsheets(env, monkeypatch):
    monkeypatch.setattr(web_ui, "extract_items", lambda spec: [
        RawItem("=HYPERLINK(\"http://example.com\",\"click\")", "$1", 1),
        RawItem("+SUM(A1:A9)", "$2", 1),
        RawItem("@cmd", "$3", 1),
    ])
    body = run_books(env).json()

    csv_text = env.client.get(body["downloads"]["csv"]).content.decode("utf-8-sig")
    for line in csv_text.splitlines()[1:]:
        assert line.split(",", 2)[1].lstrip('"').startswith("'")

    workbook = load_workbook(io.BytesIO(env.client.get(body["downloads"]["xlsx"]).content))
    for row in workbook["Valid"].iter_rows(min_row=2):
        assert row[0].data_type == "s"               # stored as text, not as a formula
    assert workbook["Valid"]["A2"].value.startswith("=HYPERLINK")


# ------------------------------------------------------------------- clean-up

def test_purge_removes_only_expired_run_folders(tmp_path):
    root = tmp_path / "runs"
    root.mkdir()
    old, fresh = str(uuid.uuid4()), str(uuid.uuid4())
    for name in (old, fresh, "keep-me"):
        (root / name).mkdir()
    import os
    os.utime(root / old, (1000, 1000))
    removed = web_ui.purge_old_runs(root=root, ttl=3600, now=1000 + 7200, max_runs=50)
    # `fresh` has a real, recent modification time, so against this fake clock it is in the future
    assert removed == 1
    assert not (root / old).exists()
    assert (root / fresh).exists()
    assert (root / "keep-me").exists()                # not a run id, never touched


def test_purge_enforces_the_stored_run_cap(tmp_path):
    import os
    root = tmp_path / "runs"
    root.mkdir()
    names = [str(uuid.uuid4()) for _ in range(5)]
    for position, name in enumerate(names):
        (root / name).mkdir()
        os.utime(root / name, (5000 + position, 5000 + position))
    assert web_ui.purge_old_runs(root=root, ttl=10 ** 9, now=6000, max_runs=3) == 2
    assert [n for n in names if (root / n).exists()] == names[2:]


def test_purge_with_missing_folder_is_harmless(tmp_path):
    assert web_ui.purge_old_runs(root=tmp_path / "does-not-exist") == 0


def test_client_ip_ignores_garbage_forwarded_values(env):
    response = env.client.get("/health", headers={"x-forwarded-for": "not-an-ip"})
    assert response.status_code == 200
