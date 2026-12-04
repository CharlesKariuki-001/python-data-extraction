"""
Offline tests for src/web_ui.py. The browser extractor, the page fetcher and DNS lookups are replaced, so
nothing here touches the network or starts Chromium.
"""
from __future__ import annotations

import io
import json
import re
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

TRIALS_MESSAGE = "All 3 free demo trials have been used. Choose a plan below to run unlimited extractions."


def test_fourth_run_from_one_ip_gets_429_with_the_plans_message(env):
    for _ in range(3):
        assert run_books(env).status_code == 200
    blocked = run_books(env)
    assert blocked.status_code == 429
    assert blocked.json()["detail"] == TRIALS_MESSAGE
    assert int(blocked.headers["retry-after"]) >= 1
    assert web_ui.MAX_DEMO_TRIALS == 3


def test_trials_remaining_counts_down_in_every_successful_response(env):
    assert [run_books(env).json()["trials_remaining"] for _ in range(3)] == [2, 1, 0]


def test_a_blocked_fourth_run_never_reaches_the_extractor(env):
    for _ in range(3):
        run_books(env)
    assert len(env.calls) == 3
    assert run_books(env).status_code == 429
    assert len(env.calls) == 3


def test_rate_limit_is_per_ip(env):
    headers_a = {"x-forwarded-for": "203.0.113.10"}
    headers_b = {"x-forwarded-for": "203.0.113.11"}
    for _ in range(3):
        assert env.client.post("/api/demo-run", json={"preset": "books"}, headers=headers_a).status_code == 200
    assert env.client.post("/api/demo-run", json={"preset": "books"}, headers=headers_a).status_code == 429
    fresh = env.client.post("/api/demo-run", json={"preset": "books"}, headers=headers_b)
    assert fresh.status_code == 200 and fresh.json()["trials_remaining"] == 2


def test_spoofed_forwarded_for_prefix_does_not_reset_the_limit(env):
    for index in range(3):                           # the caller invents a new left-most address every time
        headers = {"x-forwarded-for": f"198.51.100.{index}, 203.0.113.50"}
        assert env.client.post("/api/demo-run", json={"preset": "books"}, headers=headers).status_code == 200
    headers = {"x-forwarded-for": "198.51.100.99, 203.0.113.50"}
    assert env.client.post("/api/demo-run", json={"preset": "books"}, headers=headers).status_code == 429


def test_blocked_urls_also_count_against_the_limit(env):
    for _ in range(3):
        assert env.client.post("/api/demo-run", json={**CUSTOM_BODY, "url": "http://127.0.0.1/"}).status_code == 400
    assert env.client.post("/api/demo-run", json={**CUSTOM_BODY, "url": "http://127.0.0.1/"}).status_code == 429


def test_a_visitors_trials_come_back_after_the_window(monkeypatch):
    now = [0.0]
    limiter = RateLimiter(3, 86400, clock=lambda: now[0])
    for _ in range(3):
        assert limiter.hit("a")[0]
    assert limiter.used("a") == 3 and not limiter.hit("a")[0]
    now[0] += 86401
    assert limiter.used("a") == 0 and limiter.hit("a")[0]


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
    assert lines[0] == "status,title,price,details,currency,price_raw,page,reason"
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


# =================================================== zero-selector auto-detection

def books_html():
    nav = "".join(f'<li><a href="/c{i}">Category number {i} long label</a></li>' for i in range(6))
    side = "".join(f'<li><a href="/x{i}">Genre {i}</a></li>' for i in range(30))
    cards = "".join(
        f'<li class="col-xs-6 col-sm-4 col-md-3 col-lg-3"><article class="product_pod">'
        f'<div class="image_container"><a href="b{i}/index.html"><img src="x.jpg"></a></div>'
        f'<h3><a href="b{i}/index.html" title="Book {i} full title here">Book {i} full...</a></h3>'
        f'<div class="product_price"><p class="price_color">£{10 + i}.99</p>'
        f'<p class="instock availability"> In stock </p><form><button>Add to basket</button></form></div>'
        f'</article></li>' for i in range(1, 21))
    return (f'<html><body><header><nav><ul>{nav}</ul></nav></header>'
            f'<div class="side_categories"><ul>{side}</ul></div><ol class="row">{cards}</ol>'
            f'<ul class="pager"><li class="current">Page 1 of 50</li>'
            f'<li class="next"><a href="catalogue/page-2.html">next</a></li></ul>'
            f'<footer><p>Warehouse footer text that is quite long indeed</p></footer></body></html>')


def quotes_html():
    cards = "".join(
        f'<div class="quote"><span class="text">“A thoughtful quotation number {i} that is reasonably long.”</span>'
        f'<span>by <small class="author">Author {i}</small><a href="/author/{i}">(about)</a></span>'
        f'<div class="tags">Tags: <a class="tag" href="/t/{i}">change</a> <a class="tag" href="/t/x{i}">deep</a></div></div>'
        for i in range(1, 11))
    return (f'<html><body><div class="container"><div class="header"><h1><a href="/">Quotes to Scrape</a></h1></div>'
            f'{cards}<nav><ul class="pager"><li class="next"><a href="/js/page/2/">Next</a></li></ul></nav>'
            f'</div></body></html>')


def shop_html():
    cards = "".join(
        f'<div class="product-card"><img src="a.png"><h2 class="product-title"><a href="/p/{i}">Wireless Gadget {i}</a></h2>'
        f'<span class="amount">KSh {1000 + i * 50}</span><p class="blurb">Great gadget with a long description</p></div>'
        for i in range(1, 9))
    return f'<html><body><main><div class="grid">{cards}</div><a class="pagination-next" rel="next" href="?page=2">Next page</a></main></body></html>'


def json_ld_html():
    items = ",".join(
        f'{{"@type":"ListItem","position":{i},"item":{{"@type":"Product","name":"LD Product {i}",'
        f'"offers":{{"@type":"Offer","price":"{i}9.50","priceCurrency":"USD"}}}}}}' for i in range(1, 5))
    return ('<html><head><script type="application/ld+json">'
            '{"@context":"https://schema.org","@type":"ItemList","itemListElement":[' + items + ']}'
            '</script></head><body><p>nothing else here</p></body></html>')


def table_html():
    rows = "".join(f"<tr><td>Item name number {i} here</td><td>${i}.00 USD</td></tr>" for i in range(1, 7))
    return f"<html><body><table><thead><tr><th>Name</th><th>Price</th></tr></thead><tbody>{rows}</tbody></table></body></html>"


def about_html():
    return ("<html><body><h1>About us</h1><p>We are a company that writes long paragraphs about nothing in "
            "particular.</p><p>Another paragraph of text here.</p></body></html>")


def test_detects_a_bookshop_ignoring_menus_sidebars_and_wrappers():
    found = web_ui.auto_detect_selectors(books_html(), "https://books.example/")
    assert found["source"] == "auto_dom"
    assert found["item_selector"] == "article.product_pod"      # not the layout wrapper li.col-xs-6, not the menus
    assert found["title_selector"] == "h3 a"                    # the link holds the untruncated title attribute
    assert found["price_selector"] == "p.price_color"
    assert found["next_selector"] == "li.next a"
    assert found["value_is_price"] is True


def test_detects_quotes_and_falls_back_to_the_author_as_a_text_value():
    found = web_ui.auto_detect_selectors(quotes_html())
    assert (found["item_selector"], found["title_selector"], found["price_selector"]) == \
        ("div.quote", "span.text", "small.author")
    assert found["value_is_price"] is False
    assert found["next_selector"] == "li.next a"                # found even though it sits inside a <nav>


def test_detects_a_card_grid_with_a_currency_price_and_a_rel_next_link():
    found = web_ui.auto_detect_selectors(shop_html())
    assert (found["item_selector"], found["title_selector"], found["price_selector"]) == \
        ("div.product-card", "h2 a", "span.amount")
    assert found["next_selector"] == 'a[rel="next"]'


def test_detects_table_rows_and_tells_the_cells_apart():
    found = web_ui.auto_detect_selectors(table_html())
    assert found["item_selector"] == "tr"
    assert found["title_selector"] == "td:nth-of-type(1)"
    assert found["price_selector"] == "td:nth-of-type(2)"


def test_structured_data_wins_when_the_page_has_it():
    found = web_ui.auto_detect_selectors(json_ld_html(), "https://shop.example/")
    assert found["source"] == "json_ld"
    assert [(r.title, r.price) for r in found["raw_items"]][:2] == [("LD Product 1", "USD 19.50"),
                                                                    ("LD Product 2", "USD 29.50")]


@pytest.mark.parametrize("html", ["", "   ", about_html(), "<html><body><ul><li>a</li><li>b</li></ul></body></html>",
                                  "<<<not html at all", "<script>var a = 1;</script>"])
def test_pages_without_a_repeating_list_find_nothing(html):
    assert web_ui.auto_detect_selectors(html) is None


def test_a_single_product_in_structured_data_is_not_mistaken_for_a_catalog():
    html = ('<html><script type="application/ld+json">{"@type":"Product","name":"Only one",'
            '"offers":{"price":"5","priceCurrency":"USD"}}</script><body>hi</body></html>')
    assert web_ui.auto_detect_selectors(html) is None


def test_hostile_class_names_never_reach_a_generated_selector():
    cards = "".join(f'<div class="item x&quot;]{{evil}}"><h2>Product heading {i} long enough</h2>'
                    f'<span class="price">${i}.00</span></div>' for i in range(1, 6))
    found = web_ui.auto_detect_selectors(f"<html><body>{cards}</body></html>")
    assert found is not None
    for key in ("item_selector", "title_selector", "price_selector"):
        assert "{" not in found[key] and "evil" not in found[key] and '"]' not in found[key].replace('[class*="', "")


def test_grid_layout_wrappers_lose_to_the_card_inside_them():
    cells = "".join(f'<div class="col-md-4"><div class="thing"><h3>Thing number {i} with a name</h3>'
                    f'<span class="price">${i}.00</span></div><p>Quick view and compare options</p></div>'
                    for i in range(1, 7))
    found = web_ui.auto_detect_selectors(f'<html><body><div class="row">{cells}</div></body></html>')
    assert found["item_selector"] == "div.thing"


def test_page_chrome_is_ignored_but_a_header_inside_a_card_is_kept():
    cards = "".join(f'<article class="post"><header><h2>Story headline number {i}</h2></header>'
                    f'<p>Body text of the story number {i} goes here.</p><span class="price">${i}.50</span></article>'
                    for i in range(1, 5))
    found = web_ui.auto_detect_selectors(f"<html><body><header><nav><a href='/'>Home</a></nav></header>{cards}</body></html>")
    assert found["item_selector"] == "article.post" and found["title_selector"] == "h2"


# --------------------------------------------------- the run, end to end (offline)

@pytest.fixture()
def pages(monkeypatch):
    """Replace the page fetcher. Set pages.static / pages.rendered to the HTML each mode should return."""
    state = SimpleNamespace(static="", rendered="", calls=[])

    def fake_fetch(url, enable_js):
        state.calls.append((url, enable_js))
        return state.rendered if enable_js else state.static

    monkeypatch.setattr(web_ui, "fetch_page_html", fake_fetch)
    monkeypatch.setattr(web_ui, "AUTO_JS_FALLBACK", True)
    monkeypatch.setattr(web_ui, "ENABLE_PAGE_JS", False)
    return state


def auto_run(env, url="https://shop.example.com/catalog"):
    return env.client.post("/api/demo-run", json={"url": url})


def test_a_url_alone_is_enough_and_the_detected_selectors_are_reported(env, pages):
    pages.static = books_html()
    response = auto_run(env)
    assert response.status_code == 200
    body = response.json()
    assert body["detected_selectors"]["source"] == "auto_dom"
    assert body["detected_selectors"]["item_selector"] == "article.product_pod"
    assert body["detected_selectors"]["title_selector"] == "h3 a"
    assert body["detected_selectors"]["price_selector"] == "p.price_color"
    spec = env.calls[0]
    assert (spec.item_selector, spec.title_selector, spec.price_selector) == ("article.product_pod", "h3 a", "p.price_color")
    assert spec.next_selector == "li.next a" and spec.max_pages == 2
    assert pages.calls == [("https://shop.example.com/catalog", False)]      # static page was enough: no scripts run


def test_blank_selector_strings_from_the_form_count_as_no_selectors(env, pages):
    pages.static = books_html()
    response = env.client.post("/api/demo-run", json={"url": "https://shop.example.com/", "item_selector": "",
                                                      "title_selector": "  ", "price_selector": ""})
    assert response.status_code == 200 and response.json()["detected_selectors"]["source"] == "auto_dom"


def test_structured_data_is_used_without_opening_the_extractor(env, pages):
    pages.static = json_ld_html()
    body = auto_run(env).json()
    assert body["detected_selectors"]["source"] == "json_ld"
    assert env.calls == []                                                    # records came straight from the page
    assert [r["title"] for r in body["records"]][:2] == ["LD Product 1", "LD Product 2"]
    assert body["records"][0]["price"] == 19.5 and body["records"][0]["currency"] == "USD"


def test_a_script_built_page_is_retried_with_javascript_on(env, pages):
    pages.static, pages.rendered = about_html(), quotes_html()
    body = auto_run(env, "https://shop.example.com/js/").json()
    assert pages.calls == [("https://shop.example.com/js/", False), ("https://shop.example.com/js/", True)]
    assert env.calls[0].enable_js is True                                    # and the real extraction renders too
    assert body["detected_selectors"]["javascript_rendered"] is True


def test_the_javascript_retry_can_be_switched_off(env, pages, monkeypatch):
    monkeypatch.setattr(web_ui, "AUTO_JS_FALLBACK", False)
    pages.static, pages.rendered = about_html(), quotes_html()
    response = auto_run(env)
    assert response.status_code == 422 and "repeating list" in response.json()["detail"]
    assert pages.calls == [("https://shop.example.com/catalog", False)]


def test_a_page_with_nothing_repeating_is_a_422_that_says_what_to_try(env, pages):
    pages.static = pages.rendered = about_html()
    response = auto_run(env)
    assert response.status_code == 422
    assert response.json()["detail"] == web_ui.NO_LIST_MESSAGE
    assert "category, shop, or search-results page" in response.json()["detail"]
    assert env.calls == []


def test_partial_selectors_are_refused_rather_than_guessed(env, pages):
    response = env.client.post("/api/demo-run", json={"url": "https://shop.example.com/", "item_selector": "div.item"})
    assert response.status_code == 400 and "just the website address" in response.json()["detail"]
    assert pages.calls == []


def test_typed_selectors_still_work_and_skip_detection(env, pages):
    response = env.client.post("/api/demo-run", json=CUSTOM_BODY)
    assert response.status_code == 200
    assert pages.calls == []
    assert response.json()["detected_selectors"]["source"] == "manual"


def test_an_unsafe_url_is_refused_before_any_page_is_fetched(env, pages):
    response = env.client.post("/api/demo-run", json={"url": "http://169.254.169.254/latest/"})
    assert response.status_code == 400
    assert pages.calls == [] and env.calls == []


def test_detection_does_not_use_extra_trials(env, pages):
    pages.static = books_html()
    assert [auto_run(env).json()["trials_remaining"] for _ in range(3)] == [2, 1, 0]
    assert auto_run(env).status_code == 429


def test_scraped_formulas_stay_harmless_in_an_automatic_run(env, pages, monkeypatch):
    pages.static = books_html()
    monkeypatch.setattr(web_ui, "extract_items", lambda spec: [RawItem('=HYPERLINK("http://x","y")', "$1", 1)])
    body = auto_run(env).json()
    csv_text = env.client.get(body["downloads"]["csv"]).content.decode("utf-8-sig")
    assert csv_text.splitlines()[1].split(",", 2)[1].lstrip('"').startswith("'")


# ------------------------------------------------------------------ the presets

def test_dynamic_js_preset_always_renders_with_javascript(env, monkeypatch):
    monkeypatch.setattr(web_ui, "ENABLE_PAGE_JS", False)                      # the environment switch is off
    response = env.client.post("/api/demo-run", json={"preset": "dynamic_js"})
    assert response.status_code == 200
    spec = env.calls[0]
    assert spec.enable_js is True
    assert spec.url == "https://quotes.toscrape.com/js/"
    assert (spec.item_selector, spec.title_selector, spec.price_selector) == ("div.quote", "span.text", "small.author")
    detected = response.json()["detected_selectors"]
    assert detected["source"] == "preset" and detected["javascript_rendered"] is True


def test_static_presets_do_not_run_scripts_unless_the_switch_is_on(env, monkeypatch):
    monkeypatch.setattr(web_ui, "ENABLE_PAGE_JS", False)
    env.client.post("/api/demo-run", json={"preset": "ecommerce"})
    assert env.calls[-1].enable_js is False
    web_ui.ip_limiter.reset()
    monkeypatch.setattr(web_ui, "ENABLE_PAGE_JS", True)
    env.client.post("/api/demo-run", json={"preset": "ecommerce"})
    assert env.calls[-1].enable_js is True


def test_the_ecommerce_preset_is_the_book_catalog_and_reports_itself_as_a_preset(env):
    response = env.client.post("/api/demo-run", json={"preset": "ecommerce"})
    assert response.json()["detected_selectors"]["source"] == "preset"
    assert env.calls[0].url == "https://books.toscrape.com/"


# --------------------------------------------- values that are text, not prices

def test_text_values_are_valid_records_without_a_number(env, monkeypatch):
    monkeypatch.setattr(web_ui, "extract_items", lambda spec: [
        RawItem("“First quote”", "Albert Einstein", 1),
        RawItem("“Second quote”", "Jane Austen", 1),
        RawItem("“First quote”", "Albert Einstein", 2),            # repeated on page 2
        RawItem("“Third quote”", "", 2),                            # no author
    ])
    body = env.client.post("/api/demo-run", json={"preset": "dynamic_js"}).json()
    assert body["stats"] == {"total": 4, "valid": 2, "quarantined": 2, "duration_s": body["stats"]["duration_s"]}
    first = body["records"][0]
    assert first["price"] is None and first["currency"] is None and first["price_raw"] == "Albert Einstein"
    assert sorted(r["reason"] for r in body["records"] if r["status"] == "quarantined") == \
        ["duplicate of an earlier record", "missing value"]


def test_the_excel_file_of_a_text_catalog_calls_the_column_value(env, monkeypatch):
    monkeypatch.setattr(web_ui, "extract_items", lambda spec: [RawItem("“A quote”", "Someone", 1)])
    body = env.client.post("/api/demo-run", json={"preset": "dynamic_js"}).json()
    workbook = load_workbook(io.BytesIO(env.client.get(body["downloads"]["xlsx"]).content))
    assert [c.value for c in workbook["Valid"][1]] == ["Title", "Price", "Details", "Currency", "Value", "Page"]
    assert workbook["Valid"]["E2"].value == "Someone"


def test_price_catalogs_keep_the_raw_price_column(env):
    body = run_books(env).json()
    workbook = load_workbook(io.BytesIO(env.client.get(body["downloads"]["xlsx"]).content))
    assert [c.value for c in workbook["Valid"][1]] == ["Title", "Price", "Details", "Currency", "Raw price", "Page"]

# =========================================== universal detection: four layers, firewall and layout outcomes

def soup_of(html):
    from bs4 import BeautifulSoup
    return BeautifulSoup(html, "html.parser")


def zebra_table_html(row_class="row {zebra}", table_class=' class="listing"'):
    rows = "".join(
        f'<tr class="{row_class.format(zebra="odd" if i % 2 else "even")}"><td>{i}</td>'
        f'<td><a href="/c/{i}">Toyota Corolla {2010 + i} saloon</a></td><td>KES {900 + i * 25},000</td></tr>'
        for i in range(1, 8))
    return (f"<html><body><table{table_class}><thead><tr><th>#</th><th>Vehicle</th><th>Price</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></body></html>")


def next_data_html(products=5, with_price=True, extra=""):
    items = []
    for i in range(1, products + 1):
        record = {"id": i, "name": f"Next Product {i}", "slug": f"next-product-{i}", "brand": "Acme", "stock": 4 + i}
        if with_price:
            record["price"] = {"amount": 10 + i, "currency": "USD"}
        else:
            record.update({"company": f"Company {i}", "location": "Nairobi", "jobType": "Full time"})
        items.append(record)
    data = {"props": {"pageProps": {"menu": [{"name": "Home", "href": "/"}, {"name": "Shop", "href": "/shop"},
                                             {"name": "Blog", "href": "/blog"}],
                                    "results": items}}, "page": "/shop"}
    return ('<html><head><script id="__NEXT_DATA__" type="application/json">' + json.dumps(data) +
            "</script></head><body><div id=\"__next\"></div>" + extra + "</body></html>")


def unclassed_listing_html(wrap_link=False):
    cards = []
    for i in range(1, 6):
        body = (f"<img src='h{i}.jpg'><p>3 bedroom house number {i} in Kilimani with a garden</p>"
                f"<span>KES {10 + i},500,000</span>")
        if wrap_link:
            cards.append(f'<a href="/listing/{100 + i}-house">{body}</a>')
        else:
            cards.append(f'<div><div><a href="/listing/{100 + i}-house"><img src="t{i}.jpg"></a></div>'
                         f"<div><p>3 bedroom house number {i} in Kilimani with a garden</p></div>"
                         f"<div><span>KES {10 + i},500,000</span></div></div>")
    return (f'<html><body><nav><a href="/about/us">About us and our team</a><a href="/about/jobs">Jobs</a>'
            f'<a href="/about/press">Press</a></nav><section><div>{"".join(cards)}</div></section></body></html>')


# ---- layer 2: tables (zebra classes) ----

def test_table_rows_with_odd_and_even_classes_cluster_together():
    found = web_ui.auto_detect_selectors(zebra_table_html())
    assert found["source"] == "auto_table"
    assert found["item_selector"] == "table.listing tr.row"          # odd/even are not part of the identity
    assert found["value_is_price"] is True
    rows = soup_of(zebra_table_html()).select(found["item_selector"])
    assert len(rows) == 7                                            # the header row is not a record
    assert rows[0].select_one(found["title_selector"]).get_text(strip=True).startswith("Toyota Corolla")
    assert rows[0].select_one(found["price_selector"]).get_text(strip=True) == "KES 925,000"


def test_rows_that_only_carry_odd_even_classes_still_form_one_group():
    html = zebra_table_html(row_class="{zebra}", table_class=' id="stock"')
    found = web_ui.auto_detect_selectors(html)
    assert found["source"] == "auto_table" and found["item_selector"] == "table#stock tr"
    assert len(soup_of(html).select(found["item_selector"])) == 8    # 7 records + the header row (th only)


def test_the_header_row_never_becomes_a_record_in_the_group():
    soup = soup_of(zebra_table_html())
    selector, elements, _ = web_ui._best_card_group(soup)
    assert len(elements) == 7 and all(e.find("td") for e in elements)


def test_noisy_modifier_classes_are_ignored_when_grouping_cards():
    cards = "".join(
        f'<div class="card col-md-4 item-{i} {"first" if i == 1 else "last" if i == 6 else "mid"}">'
        f'<h3>Gadget number {i} for sale</h3><span class="price">${i}.99</span></div>' for i in range(1, 7))
    found = web_ui.auto_detect_selectors(f"<html><body><div>{cards}</div></body></html>")
    assert found["source"] == "auto_dom" and found["item_selector"] == "div.card"


def test_navigation_asides_and_select_lists_are_not_mistaken_for_items():
    nav = "".join(f'<li class="link"><a href="/x/{i}">Menu entry number {i} for the site</a></li>' for i in range(8))
    options = "".join(f"<option>Option number {i} in a long dropdown list</option>" for i in range(8))
    html = (f"<html><body><aside><ul>{nav}</ul></aside><select>{options}</select>"
            "<p>Just some text.</p></body></html>")
    assert web_ui.auto_detect_selectors(html) is None


# ---- layer 1: __NEXT_DATA__ and the wider JSON-LD types ----

def test_next_data_finds_the_largest_record_list_and_skips_menus():
    found = web_ui.auto_detect_selectors(next_data_html())
    assert found["source"] == "next_data" and found["value_is_price"] is True
    assert [(r.title, r.price) for r in found["raw_items"]][:2] == [
        ("Next Product 1", "USD 11"), ("Next Product 2", "USD 12")]
    assert len(found["raw_items"]) == 5                              # the 3-entry menu list lost to the catalog


def test_next_data_without_prices_uses_a_text_value():
    found = web_ui.auto_detect_selectors(next_data_html(with_price=False))
    assert found["source"] == "next_data" and found["value_is_price"] is False
    assert found["raw_items"][0].price == "Acme"                     # brand is the first text field present


def test_next_data_that_is_broken_or_has_no_catalog_is_ignored():
    broken = '<html><script id="__NEXT_DATA__" type="application/json">{"props": </script></html>'
    tiny = ('<html><script id="__NEXT_DATA__" type="application/json">'
            '{"props":{"items":[{"name":"a"},{"name":"b"}]}}</script></html>')
    assert web_ui.auto_detect_selectors(broken) is None
    assert web_ui.auto_detect_selectors(tiny) is None


def test_next_data_is_read_before_the_page_layout():
    cards = "".join(f'<div class="product-card"><h2>Layout product number {i} title</h2>'
                    f'<span class="price">${i}.00</span></div>' for i in range(1, 6))
    found = web_ui.auto_detect_selectors(next_data_html(extra=cards))
    assert found["source"] == "next_data"


def test_job_postings_in_structured_data_become_text_valued_items():
    jobs = ",".join(
        '{"@type":"JobPosting","title":"Engineer %d","hiringOrganization":{"@type":"Organization","name":"Firm %d"},'
        '"jobLocation":{"address":{"addressLocality":"Nairobi"}}}' % (i, i) for i in range(1, 5))
    html = f'<html><script type="application/ld+json">[{jobs}]</script></html>'
    found = web_ui.auto_detect_selectors(html)
    assert found["source"] == "json_ld" and found["value_is_price"] is False
    assert [(r.title, r.price) for r in found["raw_items"]][:2] == [("Engineer 1", "Firm 1"), ("Engineer 2", "Firm 2")]


def test_job_salaries_make_the_second_field_a_price():
    jobs = ",".join(
        '{"@type":"JobPosting","title":"Analyst %d","baseSalary":{"@type":"MonetaryAmount","currency":"KES",'
        '"value":{"@type":"QuantitativeValue","minValue":%d000,"maxValue":%d500}}}' % (i, i + 40, i + 50)
        for i in range(1, 4))
    found = web_ui.auto_detect_selectors(f'<html><script type="application/ld+json">[{jobs}]</script></html>')
    assert found["value_is_price"] is True and found["raw_items"][0].price == "KES 41000-51500"


def test_real_estate_and_vehicle_listings_in_structured_data():
    nodes = ",".join(
        '{"@type":"%s","name":"Listing %d","offers":{"@type":"Offer","price":"%d","priceCurrency":"KES"}}'
        % ("RealEstateListing" if i % 2 else "Vehicle", i, i * 1000000) for i in range(1, 5))
    found = web_ui.auto_detect_selectors(f'<html><script type="application/ld+json">[{nodes}]</script></html>')
    assert found["source"] == "json_ld" and found["raw_items"][1].price == "KES 2000000"


def test_an_item_list_of_bare_links_is_read_as_text_items():
    entries = ",".join('{"@type":"ListItem","position":%d,"name":"Agent %d","url":"https://x.example/a/%d"}'
                       % (i, i, i) for i in range(1, 5))
    html = ('<html><script type="application/ld+json">{"@type":"ItemList","itemListElement":[' + entries +
            "]}</script></html>")
    found = web_ui.auto_detect_selectors(html)
    assert found["value_is_price"] is False and found["raw_items"][0].price == "https://x.example/a/1"


# ---- layer 3: url-pattern clustering ----

def test_unclassed_listing_cards_are_found_through_their_link_pattern():
    found = web_ui.auto_detect_selectors(unclassed_listing_html(), "https://shop.example.com/search")
    assert found["source"] == "url_cluster"
    assert found["item_selector"] == 'a[href*="/listing/"]'
    assert found["value_is_price"] is True and len(found["raw_items"]) == 5
    first = found["raw_items"][0]
    assert "3 bedroom house number 1" in first.title and first.price == "KES 11,500,000"


def test_a_link_that_wraps_its_whole_card_is_its_own_card():
    found = web_ui.auto_detect_selectors(unclassed_listing_html(wrap_link=True), "https://shop.example.com/")
    assert found["source"] == "url_cluster" and len(found["raw_items"]) == 5
    assert all(r.price.startswith("KES") for r in found["raw_items"])


def test_the_walk_up_stops_before_a_container_holding_several_items():
    found = web_ui.auto_detect_selectors(unclassed_listing_html(), "https://shop.example.com/")
    titles = [r.title for r in found["raw_items"]]
    assert len(set(titles)) == 5                                     # each card holds exactly one listing


def test_links_to_other_sites_and_short_menus_do_not_form_a_cluster():
    links = "".join(f'<li><a href="https://other.example/p/{i}">Outside link number {i} text here</a></li>'
                    for i in range(6))
    menu = "".join(f'<li><a href="/shop/{i}">Short {i}</a></li>' for i in range(6))
    html = f'<html><body><div><ul>{links}</ul><ul>{menu}</ul></div></body></html>'
    assert web_ui._find_url_cluster(soup_of(html), "https://mine.example/") is None


def test_the_card_layers_win_over_link_clustering_when_cards_have_classes():
    found = web_ui.auto_detect_selectors(books_html(), "https://books.example/")
    assert found["source"] == "auto_dom"


# ---- layer 4: the rendered retry, then the two honest outcomes ----

def test_a_script_built_next_page_is_found_after_the_javascript_retry(env, pages):
    pages.static, pages.rendered = "<html><body><div id='__next'></div></body></html>", next_data_html()
    body = auto_run(env).json()
    assert pages.calls == [("https://shop.example.com/catalog", False), ("https://shop.example.com/catalog", True)]
    assert body["detected_selectors"]["source"] == "next_data"
    assert body["detected_selectors"]["javascript_rendered"] is True
    assert env.calls == []                                           # records came from the embedded data


def test_a_script_built_listing_page_uses_url_clustering_after_the_retry(env, pages):
    pages.static, pages.rendered = about_html(), unclassed_listing_html()
    body = auto_run(env, "https://shop.example.com/search").json()
    assert body["detected_selectors"]["source"] == "url_cluster" and body["count"] == 5


def test_each_new_source_is_reported_in_detected_selectors(env, pages):
    for html, source in ((zebra_table_html(), "auto_table"), (next_data_html(), "next_data"),
                         (unclassed_listing_html(), "url_cluster"), (json_ld_html(), "json_ld")):
        web_ui.ip_limiter.reset()
        pages.static = html
        monkey_calls = len(env.calls)
        body = auto_run(env, "https://shop.example.com/search")
        assert body.status_code == 200 and body.json()["detected_selectors"]["source"] == source
        assert monkey_calls <= len(env.calls)


BLOCK_PAGE = ("<html><head><title>Just a moment...</title></head><body>"
              "<div id='cf-browser-verification'>Checking your browser</div></body></html>")


def test_a_verification_page_is_a_403_and_is_not_retried_with_scripts(env, pages):
    pages.static = pages.rendered = BLOCK_PAGE
    response = auto_run(env)
    assert response.status_code == 403
    assert response.json()["detail"] == web_ui.FIREWALL_MESSAGE
    assert pages.calls == [("https://shop.example.com/catalog", False)]   # no second try: a block is not a layout
    assert env.calls == []


def test_an_access_denied_status_from_the_site_is_a_403(env, monkeypatch):
    def refuse(url, enable_js):
        web_ui._check_response(SimpleNamespace(status=403))

    monkeypatch.setattr(web_ui, "fetch_page_html", refuse)
    assert auto_run(env).status_code == 403


@pytest.mark.parametrize("status, expected", [(401, 403), (403, 403), (404, 502), (500, 502), (429, 502)])
def test_target_status_codes_map_to_the_contract(status, expected):
    with pytest.raises(DemoRunError) as info:
        web_ui._check_response(SimpleNamespace(status=status))
    assert info.value.status_code == expected


def test_a_page_with_no_list_is_a_422_not_a_403(env, pages):
    pages.static = pages.rendered = about_html()
    response = auto_run(env)
    assert response.status_code == 422 and "repeating list" in response.json()["detail"]


def test_looks_blocked_recognises_challenge_pages_only_when_there_are_no_items():
    assert web_ui._looks_blocked(BLOCK_PAGE)
    assert web_ui._looks_blocked("<title>Access Denied</title><p>nope</p>")
    assert not web_ui._looks_blocked(about_html())
    assert not web_ui._looks_blocked("")


class _FakePage:
    def __init__(self, html, rows):
        self.url, self._html, self._rows = "https://shop.example.com/catalog", html, rows

    def goto(self, url, wait_until=None):
        return SimpleNamespace(status=200)

    def wait_for_selector(self, selector, timeout=None):
        return None

    def eval_on_selector_all(self, selector, script, args):
        return self._rows

    def content(self):
        return self._html

    def query_selector(self, selector):
        return None


def _patch_browser(monkeypatch, page):
    class Playwright:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(web_ui, "_load_playwright", lambda: (lambda: Playwright(), Exception, TimeoutError))
    monkeypatch.setattr(web_ui, "_new_page", lambda playwright, enable_js: (SimpleNamespace(close=lambda: None), page))


def _spec():
    return web_ui.ExtractionSpec("https://shop.example.com/catalog", "div.item", "h2", "span.price", 2)


def test_typed_selectors_on_a_firewall_page_give_a_403(monkeypatch):
    _patch_browser(monkeypatch, _FakePage(BLOCK_PAGE, rows=[]))
    with pytest.raises(DemoRunError) as info:
        web_ui.extract_items(_spec())
    assert info.value.status_code == 403


def test_blank_rows_such_as_table_headers_are_not_items(monkeypatch):
    rows = [{"title": "", "price": ""}, {"title": "Real item", "price": "$4"}]
    _patch_browser(monkeypatch, _FakePage("<html></html>", rows=rows))
    items = web_ui.extract_items(_spec())
    assert [(i.title, i.price) for i in items] == [("Real item", "$4")]


def test_an_empty_ordinary_page_stays_a_422_for_typed_selectors(env, monkeypatch):
    monkeypatch.setattr(web_ui, "extract_items", lambda spec: [])
    response = env.client.post("/api/demo-run", json=CUSTOM_BODY)
    assert response.status_code == 422


# ======================================================= DEMO_PROXY_URL

SECRET_PROXY = "http://proxyuser:S3cretPassw0rd@proxy.example.net:8080"


def test_no_proxy_is_used_unless_one_is_configured(monkeypatch):
    monkeypatch.setattr(web_ui, "DEMO_PROXY_URL", "")
    assert web_ui._proxy_settings() is None


def test_a_proxy_url_becomes_playwright_settings_with_separate_credentials(monkeypatch):
    monkeypatch.setattr(web_ui, "DEMO_PROXY_URL", f"  {SECRET_PROXY}  ")
    assert web_ui._proxy_settings() == {
        "server": "http://proxy.example.net:8080", "username": "proxyuser", "password": "S3cretPassw0rd"}


@pytest.mark.parametrize("bad", ["not a url", "ftp://proxy.example.net:21", "http://", "http://host:notaport",
                                 "http://us er:pw@host:80"])
def test_an_unusable_proxy_value_is_ignored_with_a_masked_warning(monkeypatch, caplog, bad):
    monkeypatch.setattr(web_ui, "DEMO_PROXY_URL", bad)
    assert web_ui._proxy_settings() is None
    assert "ignoring it" in caplog.text and "pw" not in caplog.text.replace("proxy", "")


def test_the_browser_is_started_through_the_proxy_only_when_configured(monkeypatch):
    launched = []

    class Chromium:
        def launch(self, **options):
            launched.append(options)
            raise RuntimeError("stop here")                          # we only care about the launch options

    playwright = SimpleNamespace(chromium=Chromium())
    monkeypatch.setattr(web_ui, "DEMO_PROXY_URL", SECRET_PROXY)
    with pytest.raises(RuntimeError):
        web_ui._new_page(playwright, enable_js=False)
    monkeypatch.setattr(web_ui, "DEMO_PROXY_URL", "")
    with pytest.raises(RuntimeError):
        web_ui._new_page(playwright, enable_js=False)
    assert launched[0]["proxy"]["server"] == "http://proxy.example.net:8080"
    assert "proxy" not in launched[1] and launched[1]["headless"] is True


def test_proxy_credentials_never_reach_logs_or_responses(env, monkeypatch, caplog):
    monkeypatch.setattr(web_ui, "DEMO_PROXY_URL", SECRET_PROXY)
    cleaned = web_ui._mask_secrets(f"net::ERR_PROXY via {SECRET_PROXY} (user proxyuser, pass S3cretPassw0rd)")
    assert "S3cretPassw0rd" not in cleaned and "http://***@proxy.example.net:8080" in cleaned

    response = run_books(env)
    assert response.status_code == 200
    assert "S3cretPassw0rd" not in response.text and "proxyuser" not in response.text
    assert response.json()["detected_selectors"]["via_proxy"] is True
    assert "S3cretPassw0rd" not in caplog.text


def test_browser_error_lines_are_masked(monkeypatch):
    monkeypatch.setattr(web_ui, "DEMO_PROXY_URL", SECRET_PROXY)
    error = RuntimeError(f"connect failed for {SECRET_PROXY}\nlong call log")
    assert web_ui._first_line(error) == "connect failed for http://***@proxy.example.net:8080"


def test_without_a_proxy_the_response_says_so(env, monkeypatch):
    monkeypatch.setattr(web_ui, "DEMO_PROXY_URL", "")
    assert run_books(env).json()["detected_selectors"]["via_proxy"] is False


def test_a_blocked_page_is_never_retried_through_the_proxy(env, pages, monkeypatch):
    monkeypatch.setattr(web_ui, "DEMO_PROXY_URL", SECRET_PROXY)
    pages.static = pages.rendered = BLOCK_PAGE
    assert auto_run(env).status_code == 403
    assert len(pages.calls) == 1


# =========================================================== the published API contract

CONTRACT_SUCCESS_KEYS = {"items", "count", "duration_seconds", "detected_selectors", "trials_remaining", "downloads"}


def test_a_url_only_request_returns_every_contract_key(env, pages):
    pages.static = books_html()
    body = env.client.post("/api/demo-run", json={"url": "https://shop.example.com/catalog"}).json()
    assert CONTRACT_SUCCESS_KEYS <= set(body)
    assert {"run_id", "stats", "records"} <= set(body)                # the earlier keys are still there
    assert isinstance(body["items"], list) and body["items"] == body["records"]
    assert body["count"] == body["stats"]["valid"] and isinstance(body["duration_seconds"], float)
    assert set(body["downloads"]) == {"xlsx", "csv", "json"}
    assert set(body["detected_selectors"]) >= {"source", "item_selector", "title_selector", "price_selector",
                                                "next_selector", "value_is_price", "javascript_rendered",
                                                "via_proxy"}
    assert set(body["items"][0]) == {"title", "price", "details", "currency", "price_raw", "page", "status", "reason"}


@pytest.mark.parametrize("preset, source", [("ecommerce", "preset"), ("dynamic_js", "preset"), ("books", "preset")])
def test_a_preset_only_request_returns_every_contract_key(env, preset, source):
    body = env.client.post("/api/demo-run", json={"preset": preset}).json()
    assert CONTRACT_SUCCESS_KEYS <= set(body) and body["detected_selectors"]["source"] == source


def test_the_dynamic_js_preset_renders_with_scripts_even_when_every_switch_is_off(env, monkeypatch):
    monkeypatch.setattr(web_ui, "ENABLE_PAGE_JS", False)
    monkeypatch.setattr(web_ui, "AUTO_JS_FALLBACK", False)
    body = env.client.post("/api/demo-run", json={"preset": "dynamic_js", "url": "https://shop.example.com/"}).json()
    assert env.calls[0].enable_js is True and body["detected_selectors"]["javascript_rendered"] is True
    assert env.calls[0].url == "https://quotes.toscrape.com/js/"


def test_the_trial_count_is_in_the_body_and_in_a_header_on_every_answer(env):
    first = run_books(env)
    assert first.json()["trials_remaining"] == 2 and first.headers["X-Trials-Remaining"] == "2"
    bad = env.client.post("/api/demo-run", json={"preset": "nope"})
    assert bad.status_code == 400 and bad.headers["X-Trials-Remaining"] == "1"
    last = run_books(env)
    assert last.json()["trials_remaining"] == 0 and last.headers["X-Trials-Remaining"] == "0"


def test_the_fourth_attempt_gets_the_exact_plan_message_and_no_extraction(env):
    for _ in range(3):
        assert run_books(env).status_code == 200
    calls_before = len(env.calls)
    fourth = run_books(env)
    assert fourth.status_code == 429
    assert fourth.json()["detail"] == ("All 3 free demo trials have been used. "
                                       "Choose a plan below to run unlimited extractions.")
    assert fourth.headers["X-Trials-Remaining"] == "0" and "Retry-After" in fourth.headers
    assert len(env.calls) == calls_before and web_ui.MAX_DEMO_TRIALS == 3


def test_every_documented_error_status_reaches_the_client_with_a_detail(env, monkeypatch):
    for status in (403, 422, 502):
        web_ui.ip_limiter.reset()

        def failing(spec, code=status):
            raise DemoRunError(code, f"message for {code}")

        monkeypatch.setattr(web_ui, "extract_items", failing)
        response = env.client.post("/api/demo-run", json={"preset": "books"})
        assert response.status_code == status and response.json() == {"detail": f"message for {status}"}


def test_a_client_cannot_raise_the_page_cap_or_the_trial_count(env):
    body = env.client.post("/api/demo-run", json={"preset": "books", "max_pages": 50, "trials": 99,
                                                  "MAX_DEMO_TRIALS": 99}).json()
    assert env.calls[0].max_pages == 2 and body["trials_remaining"] == 2


def test_download_links_are_uuid_tokens_that_work(env):
    body = run_books(env).json()
    for fmt, link in body["downloads"].items():
        token = link.split("/")[3]
        assert web_ui.RUN_ID_RE.fullmatch(token) and link.endswith(f"/{fmt}")
        assert env.client.get(link).status_code == 200


def test_private_addresses_are_still_refused_for_url_only_runs(env, pages):
    for url in ("http://127.0.0.1/", "http://10.0.0.5/shop", "http://169.254.169.254/latest/"):
        web_ui.ip_limiter.reset()
        assert auto_run(env, url).status_code == 400
    assert pages.calls == []


def test_property_and_vehicle_sized_prices_are_readable_but_absurd_ones_are_not():
    assert web_ui.parse_price("KES 12,500,000") == (12_500_000.0, "KES")
    assert web_ui.parse_price("$250,000,000") == (250_000_000.0, "USD")
    assert web_ui.parse_price("$99999999999") == (None, "USD")

# ====================================================== prices: Kenyan and global currencies, K / M shorthand

@pytest.mark.parametrize("text, expected", [
    ("From KES 1.995M", (1_995_000.0, "KES")),
    ("KSh 450K", (450_000.0, "KES")),
    ("Ksh. 12,000", (12_000.0, "KES")),
    ("UGX 2.5 million", (2_500_000.0, "UGX")),
    ("TZS 3.4B", (3_400_000_000.0, "TZS")),
    ("NGN 15,000", (15_000.0, "NGN")),
    ("ZAR 1 299.50", (1_299.5, "ZAR")),
    ("$5M", (5_000_000.0, "USD")),
    ("£1.2m", (1_200_000.0, "GBP")),
    ("€ 12,50", (12.5, "EUR")),
    ("KES 1,995,000", (1_995_000.0, "KES")),
    ("450K", (450_000.0, None)),                                    # bare shorthand still reads as a price
    ("KES 1,5M", (1_500_000.0, "KES")),
])
def test_prices_in_local_and_global_currencies_with_shorthand(text, expected):
    assert web_ui.parse_price(text) == expected


@pytest.mark.parametrize("text", ["Size 5 M", "5 Mins walk", "Room 12 K"])
def test_a_letter_after_a_number_is_not_a_multiplier_without_a_price_sign(text):
    amount, currency = web_ui.parse_price(text)
    assert currency is None and amount not in (5_000_000.0, 12_000.0)


def test_shorthand_prices_become_valid_records_with_exact_amounts():
    records = web_ui.clean_items([RawItem("Plot A", "From KES 1.995M", 1), RawItem("Plot B", "KSh 450K", 1)])
    assert [(r.price, r.currency, r.status) for r in records] == [
        (1_995_000.0, "KES", "valid"), (450_000.0, "KES", "valid")]


def test_the_price_pattern_recognises_the_supported_currencies():
    for text in ("From KES 1.995M", "KSh 450K", "UGX 900,000", "TZS 1,200", "NGN 5,000", "ZAR 99", "$5", "£7", "€9"):
        assert web_ui._PRICE_RE.search(text), text


# ============================================== layer 2: WordPress / Elementor cards with per-card classes

def optiven_card(i, place, status, badge, location):
    return f"""<article class="elementor-post elementor-grid-item post-{8100 + i} property type-property status-{status}
        has-post-thumbnail hentry location-{place}">
      <a class="elementor-post__thumbnail__link" href="/property/plot-{i}/"><img src="p{i}.jpg"></a>
      <div class="elementor-post__text">
        <h3 class="elementor-post__title"><a href="/property/plot-{i}/">Vipingo Ridge Plots Phase {i}</a></h3>
        <span class="badge">{badge}</span><div class="loc">{location}</div><div class="size">{i * 5} acres</div>
        <div class="elementor-post__excerpt"><p>From KES 1.995M</p></div>
        <a class="elementor-post__read-more" href="/property/plot-{i}/">View Details</a>
      </div></article>"""


def optiven_html():
    places = [("vipingo", "Vipingo, Kilifi County"), ("kitengela", "Kitengela, Kajiado County"),
              ("naivasha", "Naivasha, Nakuru County"), ("mtwapa", "Mtwapa, Kilifi County"),
              ("machakos", "Machakos Town, Machakos County")]
    cards = "".join(
        optiven_card(i + 1, place, "publish" if i % 2 else "draft", "Selling Fast" if i % 2 else "New Launch", label)
        for i, (place, label) in enumerate(places))
    return (f'<html><body><header><nav><ul><li class="menu-item">Home</li></ul></nav></header><main>'
            f'<div class="elementor-posts-container">{cards}</div></main><footer>Contact us</footer></body></html>')


def test_cards_with_their_own_status_and_location_classes_still_group_together():
    found = web_ui.auto_detect_selectors(optiven_html(), "https://shop.example.com/")
    assert found["source"] == "auto_dom" and found["item_selector"] == "article.elementor-post"
    assert len(soup_of(optiven_html()).select(found["item_selector"])) == 5
    assert found["value_is_price"] is True


def test_optiven_style_cards_give_title_price_and_details():
    found = web_ui.auto_detect_selectors(optiven_html(), "https://shop.example.com/")
    card = soup_of(optiven_html()).select(found["item_selector"])[0]
    assert web_ui._card_field(card, found["title_selector"], True) == "Vipingo Ridge Plots Phase 1"
    assert web_ui._card_field(card, found["price_selector"]) == "From KES 1.995M"
    details = web_ui._card_details(card, found["details_selectors"])
    assert details == "New Launch · Vipingo, Kilifi County · 5 acres"            # the button text is left out
    assert len(found["details_selectors"]) <= 3


def test_status_and_location_classes_count_as_modifiers():
    for noisy in ("status-publish", "status-draft", "location-vipingo", "type-property", "category-plots",
                  "post-8123", "elementor-element-3f9a1c2", "e-loop-item-77", "col-md-4", "item-3", "odd"):
        assert web_ui._NOISE_CLASS_RE.match(noisy), noisy
    for real in ("elementor-post", "property", "product-card", "listing", "card"):
        assert not web_ui._NOISE_CLASS_RE.match(real), real


def test_cards_where_the_only_shared_class_is_a_modifier_still_cluster_by_their_tag():
    cards = "".join(f'<li class="status-publish location-x{i}"><h3>Cottage number {i} by the lake</h3>'
                    f'<span>KES {i},500,000</span></li>' for i in range(1, 6))
    found = web_ui.auto_detect_selectors(f"<html><body><ul>{cards}</ul></body></html>")
    assert found["source"] == "auto_dom" and len(soup_of(f"<ul>{cards}</ul>").select(found["item_selector"])) == 5


# ============================================================== layer 2: tables with a details column

def car_table_html():
    rows = "".join(
        f'<tr class="{"odd" if i % 2 else "even"}"><td>{i}</td><td><a href="/c/{i}">Toyota Prado TX {2012 + i}</a></td>'
        f'<td>{["Nairobi", "Mombasa", "Nakuru", "Kisumu", "Eldoret", "Thika"][i - 1]} yard</td>'
        f'<td>KSh {3 + i}.5M</td></tr>' for i in range(1, 7))
    return (f'<html><body><table class="stock"><thead><tr><th>#</th><th>Car</th><th>Where</th><th>Price</th></tr>'
            f'</thead><tbody>{rows}</tbody></table></body></html>')


def test_a_stock_table_gives_title_price_and_a_details_column():
    html = car_table_html()
    found = web_ui.auto_detect_selectors(html)
    assert found["source"] == "auto_table"
    rows = soup_of(html).select(found["item_selector"])
    assert len(rows) == 7 and not rows[0].find("td")                 # the header row matches but carries no data
    row = rows[1]                                                    # (blank rows are skipped when the page is read)
    assert web_ui._card_field(row, found["title_selector"], True) == "Toyota Prado TX 2013"
    assert web_ui._card_field(row, found["price_selector"]) == "KSh 4.5M"
    assert web_ui._card_details(row, found["details_selectors"]) == "Nairobi yard"
    assert web_ui.parse_price("KSh 4.5M") == (4_500_000.0, "KES")


# ============================================ layer 1: details from structured data

def test_next_data_records_carry_a_details_line():
    items = [{"id": i, "name": f"Apartment {i}", "price": {"amount": 5000000 + i, "currency": "KES"},
              "location": "Kilimani, Nairobi", "bedrooms": 2 + i % 2, "status": "Available", "slug": f"a-{i}"}
             for i in range(1, 5)]
    html = ('<html><script id="__NEXT_DATA__" type="application/json">' +
            json.dumps({"props": {"pageProps": {"listings": items}}}) + "</script></html>")
    found = web_ui.auto_detect_selectors(html)
    assert found["source"] == "next_data"
    assert found["raw_items"][0].details == "Kilimani, Nairobi · 3 bedrooms · Available"
    assert found["raw_items"][0].price == "KES 5000001"


def test_structured_listings_carry_address_and_availability_as_details():
    nodes = ",".join(
        '{"@type":"RealEstateListing","name":"Plot %d","address":{"streetAddress":"Rd %d","addressLocality":"Vipingo"},'
        '"offers":{"@type":"Offer","price":"%d","priceCurrency":"KES","availability":"https://schema.org/InStock"}}'
        % (i, i, i * 1500000) for i in range(1, 5))
    found = web_ui.auto_detect_selectors(f'<html><script type="application/ld+json">[{nodes}]</script></html>')
    assert found["source"] == "json_ld"
    assert found["raw_items"][0].details == "Rd 1, Vipingo · In Stock"


def test_job_postings_show_the_location_as_details():
    jobs = ",".join(
        '{"@type":"JobPosting","title":"Driver %d","hiringOrganization":{"name":"Firm %d"},'
        '"jobLocation":{"address":{"addressLocality":"Nairobi"}},"employmentType":"FULL_TIME"}' % (i, i)
        for i in range(1, 5))
    found = web_ui.auto_detect_selectors(f'<html><script type="application/ld+json">[{jobs}]</script></html>')
    assert found["raw_items"][0].price == "Firm 1" and found["raw_items"][0].details == "Nairobi · FULL_TIME"


def test_unclassed_listing_cards_also_get_details():
    found = web_ui.auto_detect_selectors(unclassed_listing_html(), "https://shop.example.com/")
    assert found["source"] == "url_cluster" and "details_selectors" in found


# =================================================================== cleaning and exporting the third column

def test_details_are_tidied_deduplicated_and_trimmed():
    assert web_ui.clean_details("  Nairobi  ·  Nairobi · 3 acres ·  ") == "Nairobi · 3 acres"
    assert web_ui.clean_details("Plot A · KES 5M · Vipingo", title="Plot A", value="KES 5M") == "Vipingo"
    assert web_ui.clean_details("") == "" and web_ui.clean_details(None) == ""
    long_line = web_ui.clean_details(" · ".join(f"A fairly long fact number {i}" for i in range(30)))
    assert len(long_line) <= web_ui.MAX_DETAILS_LENGTH and long_line.endswith("\u2026")


def test_details_travel_through_cleaning_for_valid_and_quarantined_records():
    records = web_ui.clean_items([RawItem("A", "$5", 1, "In stock"), RawItem("B", "N/A", 1, "Badge")])
    assert [(r.status, r.details) for r in records] == [("valid", "In stock"), ("quarantined", "Badge")]
    assert records[0].as_dict()["details"] == "In stock"


def test_details_are_in_the_response_csv_json_and_excel(env, monkeypatch):
    monkeypatch.setattr(web_ui, "extract_items", lambda spec: [
        RawItem("Plot A", "KES 1.995M", 1, "Vipingo, Kilifi County · 5 acres"),
        RawItem("=HYPERLINK(\"http://evil\")", "KES 2M", 1, "=SUM(A1:A9)")])
    body = env.client.post("/api/demo-run", json={"preset": "books"}).json()
    assert body["items"][0]["details"] == "Vipingo, Kilifi County · 5 acres"
    assert body["items"][0]["price"] == 1_995_000.0 and body["count"] == 2

    csv_lines = env.client.get(body["downloads"]["csv"]).content.decode("utf-8-sig").splitlines()
    assert csv_lines[0].split(",")[3] == "details" and "5 acres" in csv_lines[1]
    assert "'=SUM(A1:A9)" in csv_lines[2]                              # formula text is defused in the file

    exported = json.loads(env.client.get(body["downloads"]["json"]).content)
    assert exported["records"][0]["details"] == "Vipingo, Kilifi County · 5 acres"

    sheet = load_workbook(io.BytesIO(env.client.get(body["downloads"]["xlsx"]).content))["Valid"]
    assert [c.value for c in sheet[1]][:3] == ["Title", "Price", "Details"]
    assert sheet["C2"].value == "Vipingo, Kilifi County · 5 acres"
    assert sheet["C3"].data_type == "s" and sheet["C3"].value == "=SUM(A1:A9)"          # stored as plain text


def test_the_presets_pick_up_their_details_field(env):
    run_books(env)
    assert env.calls[0].details_selectors == ("p.availability",)
    web_ui.ip_limiter.reset()
    env.client.post("/api/demo-run", json={"preset": "dynamic_js"})
    assert env.calls[-1].details_selectors == ("div.tags",)


def test_the_page_reader_asks_for_the_details_fields_and_reads_them_back(monkeypatch):
    seen = {}

    class Page(_FakePage):
        def eval_on_selector_all(self, selector, script, args):
            seen.update(args)
            return [{"title": "Plot A", "price": "KES 1.995M", "details": "Vipingo · 5 acres"}]

    _patch_browser(monkeypatch, Page("<html></html>", rows=[]))
    spec = web_ui.ExtractionSpec("https://shop.example.com/catalog", "div.item", "h2", "span.price", 1,
                                 details_selectors=("div.loc", "div.size"))
    items = web_ui.extract_items(spec)
    assert seen["details"] == ["div.loc", "div.size"]
    assert [(i.title, i.price, i.details) for i in items] == [("Plot A", "KES 1.995M", "Vipingo · 5 acres")]


# ========================================================= readable labels for the dashboard

def test_the_response_carries_plain_language_labels(env):
    detected = run_books(env).json()["detected_selectors"]
    assert detected["source_label"] == "A ready-made example"
    assert detected["price_label"] == "Price" and detected["columns"] == ["Title", "Price", "Details"]
    assert detected["summary"].startswith("Found ") and "item" in detected["summary"]


def test_a_text_catalog_labels_its_second_column_value(env):
    web_ui.ip_limiter.reset()
    body = env.client.post("/api/demo-run", json={"preset": "dynamic_js"}).json()
    assert body["detected_selectors"]["price_label"] == "Value"
    assert body["detected_selectors"]["columns"] == ["Title", "Value", "Details"]


def test_every_detected_source_has_a_label():
    for source in ("preset", "json_ld", "next_data", "auto_dom", "auto_table", "url_cluster", "manual"):
        assert web_ui.SOURCE_LABELS[source] and "_" not in web_ui.SOURCE_LABELS[source]


# ============================================================== plain English, no developer jargon

SPEC_FIREWALL = ("This website blocks public cloud servers or requires a member login password. Request a free "
                 "sample spreadsheet below and we'll extract it using our private setup.")
SPEC_NO_LIST = ("We couldn't find a repeating list of items on that page. Try pasting a category, shop, or "
                "search-results page that shows multiple items at once.")
JARGON = re.compile(r"selector|\bCSS\b|\bHTTP\b(?!s?://)|JSON|\bDOM\b|Playwright|preset|\bSSRF\b|\bAPI\b|run id|template|"
                    r"traceback|exception|\bproxy\b|\bIP\b|status code|\bUUID\b", re.IGNORECASE)


def test_the_two_customer_facing_messages_match_the_product_wording_exactly():
    assert web_ui.FIREWALL_MESSAGE == SPEC_FIREWALL and web_ui.NO_LIST_MESSAGE == SPEC_NO_LIST
    assert web_ui.TRIALS_EXHAUSTED_MESSAGE == ("All 3 free demo trials have been used. "
                                               "Choose a plan below to run unlimited extractions.")


def _message_strings_in_source():
    import ast
    import inspect
    tree = ast.parse(inspect.getsource(web_ui))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            if name in ("DemoRunError", "UnsafeURLError", "HTTPException"):
                values = [kw.value for kw in node.keywords if kw.arg == "detail"] + list(node.args)
                for value in values:
                    found += [c.value for c in ast.walk(value) if isinstance(c, ast.Constant) and isinstance(c.value, str)
                              and len(c.value) > 12]
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "").endswith("_MESSAGE") for t in node.targets):
            found += [c.value for c in ast.walk(node.value) if isinstance(c, ast.Constant) and isinstance(c.value, str)]
    return found


def test_no_customer_facing_message_in_the_code_contains_developer_jargon():
    messages = _message_strings_in_source()
    assert len(messages) > 15
    offenders = [m for m in messages if JARGON.search(m)]
    assert offenders == []


@pytest.mark.parametrize("status", [400, 403, 422, 429, 500, 502, 503, 504])
def test_error_answers_are_calm_sentences_without_jargon(env, monkeypatch, status):
    web_ui.ip_limiter.reset()
    monkeypatch.setattr(web_ui, "extract_items", lambda spec: (_ for _ in ()).throw(
        DemoRunError(status, {403: web_ui.FIREWALL_MESSAGE, 422: web_ui.NO_LIST_MESSAGE, 502: web_ui.SITE_ERROR_MESSAGE,
                              504: web_ui.SITE_SLOW_MESSAGE, 503: web_ui.SERVICE_DOWN_MESSAGE,
                              400: web_ui.CUSTOM_SETTINGS_MESSAGE, 500: web_ui.SOMETHING_WRONG_MESSAGE,
                              429: web_ui.TRIALS_EXHAUSTED_MESSAGE}[status])))
    detail = env.client.post("/api/demo-run", json={"preset": "books"}).json()["detail"]
    assert isinstance(detail, str) and detail.endswith((".", "?")) and not JARGON.search(detail)


@pytest.mark.parametrize("url", ["", "ftp://x.example.com", "http://user:pw@shop.example.com/", "http://127.0.0.1/",
                                 "http://shop.example.com:8081/", "https://" + "a" * 2100 + ".com",
                                 "http://no-such-host.example.invalid/"])
def test_unsafe_or_unusable_addresses_are_explained_in_plain_words(env, url):
    web_ui.ip_limiter.reset()
    response = env.client.post("/api/demo-run", json={"url": url, "preset": "custom"})
    assert response.status_code == 400 and not JARGON.search(response.json()["detail"])


def test_a_request_the_dashboard_could_not_send_is_a_plain_400_and_costs_no_trial(env):
    for payload in ({"url": ["not", "text"]}, {"url": 12}, {"preset": {"a": 1}}):
        response = env.client.post("/api/demo-run", json=payload)
        assert response.status_code == 400 and response.json() == {"detail": web_ui.BAD_REQUEST_MESSAGE}
        assert "X-Trials-Remaining" not in response.headers
    assert run_books(env).json()["trials_remaining"] == 2                     # none of the bad requests counted


def test_a_site_error_page_a_slow_site_and_an_unreachable_site_are_plain_502_and_504():
    for status, expected in ((500, web_ui.SITE_ERROR_MESSAGE), (404, web_ui.SITE_ERROR_MESSAGE)):
        with pytest.raises(DemoRunError) as info:
            web_ui._check_response(SimpleNamespace(status=status))
        assert info.value.status_code == 502 and info.value.message == expected


# ================================================ the proxy reaches every fetch and stays out of every message

def test_fetching_a_page_and_extracting_items_both_go_through_the_same_proxied_browser(monkeypatch):
    launches = []

    class Chromium:
        def launch(self, **options):
            launches.append(options)
            raise RuntimeError("stop after launch")

    class Playwright:
        chromium = Chromium()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(web_ui, "_load_playwright", lambda: (lambda: Playwright(), Exception, TimeoutError))
    monkeypatch.setattr(web_ui, "DEMO_PROXY_URL", SECRET_PROXY)
    for call in (lambda: web_ui.fetch_page_html("https://shop.example.com/", False),
                 lambda: web_ui.extract_items(_spec())):
        with pytest.raises(DemoRunError):
            call()
    assert len(launches) == 2 and all(o["proxy"]["server"] == "http://proxy.example.net:8080" for o in launches)


def test_a_browser_error_that_mentions_the_proxy_never_reaches_the_customer_or_the_log(env, monkeypatch, caplog):
    class Failing(_FakePage):
        def goto(self, url, wait_until=None):
            raise RuntimeError(f"net::ERR_TUNNEL_CONNECTION_FAILED via {SECRET_PROXY}")

    monkeypatch.setattr(web_ui, "DEMO_PROXY_URL", SECRET_PROXY)
    _patch_browser(monkeypatch, Failing("<html></html>", rows=[]))
    with pytest.raises(DemoRunError) as info:
        web_ui.fetch_page_html("https://shop.example.com/", False)
    assert info.value.message == web_ui.SITE_UNREACHABLE_MESSAGE
    assert "S3cretPassw0rd" not in info.value.message and "S3cretPassw0rd" not in caplog.text
    assert "http://***@proxy.example.net:8080" in caplog.text


def test_the_proxy_url_is_read_from_the_environment_variable_name_used_in_production():
    import inspect
    assert 'os.getenv("DEMO_PROXY_URL", "").strip()' in inspect.getsource(web_ui)