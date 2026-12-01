"""
Demo mode: show what the robot does, in about a minute, with no internet and no secrets.

`python -m src demo` builds a pretend coffee-gear shop on your own computer, then lets the REAL
tool (a real browser, the real notebook, the real alerts) watch it through five scenes:

    day 1   the robot starts watching          -> client gets a "monitoring started" message
    day 2   prices drop, stock changes         -> client gets the news, biggest price drop first
    day 3   the shop redesigns its pages       -> robot refuses to say "everything vanished"; you are told
    day 4   the shop is fixed                  -> a quiet day: nobody is bothered
    day 11  a quiet week has passed            -> client gets "still monitoring"

The days are pretend: the calendar is moved forward, so the weekly message does not need a week.
Everything lands in one folder (the files a client receives, the messages, the robot's diary), ready
to show a prospect or to put in a portfolio.

Safety:
  * It only writes inside the folder you name, and only into an EMPTY folder or one that a previous
    demo made (it leaves a marker file). It will not touch any other folder.
  * It uses its own two fake chat servers on your computer. No real webhook is ever contacted.
"""
from __future__ import annotations

import contextlib
import html
import io
import json
import logging
import os
import re
import shutil
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Optional
from unittest.mock import patch

MARKER = ".demo-output"
OWN_ENTRIES = ("config", "deliverables", "alerts", "robot", "README.md", MARKER)
CLIENT_ENV, OPS_ENV = "DEMO_CLIENT_WEBHOOK", "DEMO_OPS_WEBHOOK"
SITE = "brewhaus-demo"
PER_PAGE = 6


class DemoError(Exception):
    """The demo cannot run, with a message that says what to do."""


# ------------------------------------------------------------- the pretend shop

START_CATALOGUE = [
    ("Pour-Over Kettle 1L", "$89.00", "In stock"),
    ("Burr Grinder Pro", "$129.00", "In stock"),
    ("Ceramic Dripper", "$24.50", "In stock"),
    ("Paper Filters (100)", "$8.90", "In stock"),
    ("Digital Scale", "$39.00", "In stock"),
    ("French Press 600ml", "$27.00", "In stock"),
    ("Cold Brew Jar", "$18.00", "In stock"),
    ("Milk Frother", "$15.50", "In stock"),
    ("Travel Mug", "$22.00", "In stock"),
    ("Espresso Cups (set of 4)", "$19.90", "In stock"),
    ("Cleaning Tablets", "$9.50", "In stock"),
    ("Gift Card", "$50.00", "In stock"),
]


class DemoShop:
    """A small web shop served from your own computer. The scenes change what it shows."""

    def __init__(self):
        self.items = [{"name": n, "price": p, "stock": s} for n, p, s in START_CATALOGUE]
        self.redesigned = False
        self.base = ""
        self._server = None

    # -- what the scenes can do
    def _find(self, name):
        for item in self.items:
            if item["name"] == name:
                return item
        raise KeyError(name)

    def set_price(self, name, price):
        self._find(name)["price"] = price

    def set_stock(self, name, stock):
        self._find(name)["stock"] = stock

    def add(self, name, price, stock="In stock"):
        self.items.append({"name": name, "price": price, "stock": stock})

    def remove(self, name):
        self.items.remove(self._find(name))

    # -- what a visitor sees
    def page(self, number: int) -> Optional[bytes]:
        start = (number - 1) * PER_PAGE
        chunk = self.items[start:start + PER_PAGE]
        if number < 1 or not chunk:
            return None
        card = "card" if self.redesigned else "product"           # the redesign renames every class
        title, price, stock = (("name", "cost", "avail") if self.redesigned
                               else ("title", "price", "stock"))
        boxes = "".join(
            f'<div class="{card}"><h3 class="{title}">{html.escape(i["name"])}</h3>'
            f'<span class="{price}">{html.escape(i["price"])}</span>'
            f'<span class="{stock}">{html.escape(i["stock"])}</span></div>' for i in chunk)
        more = "" if start + PER_PAGE >= len(self.items) else (
            f'<a class="{"older" if self.redesigned else "next"}" href="/products?page={number + 1}">More</a>')
        body = (f'<!doctype html><html><head><meta charset="utf-8"><title>Brewhaus (demo shop)</title>'
                f'<style>body{{font-family:sans-serif;max-width:520px;margin:2em auto}}'
                f'.product,.card{{border-bottom:1px solid #ddd;padding:.6em 0}}'
                f'.price,.cost{{float:right;font-weight:bold}}.stock,.avail{{color:#777;margin-left:1em}}'
                f'</style></head><body><h1>Brewhaus coffee gear</h1>{boxes}{more}</body></html>')
        return body.encode("utf-8")

    def start(self):
        shop = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path, _, query = self.path.partition("?")
                number = 1
                if query.startswith("page="):
                    number = int(query[5:]) if query[5:].isdigit() else 0
                body = shop.page(number) if path == "/products" else None
                self.send_response(200 if body is not None else 404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body or b"not found")

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02},
                         daemon=True).start()
        self.base = f"http://127.0.0.1:{self._server.server_port}"
        return self

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


class Inbox:
    """A fake chat channel on your computer. It keeps every message it receives."""

    def __init__(self):
        self.messages = []
        inbox = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                try:
                    inbox.messages.append(json.loads(body))
                except ValueError:
                    inbox.messages.append({"raw": body.decode("utf-8", "replace")})
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02},
                         daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}/hook"

    def stop(self):
        self._server.shutdown()
        self._server.server_close()


# ------------------------------------------------------------------ rendering

def render_message(payload: dict, channel: str) -> str:
    """A chat message as plain text, the way a person would read it. Handles slack and discord shapes."""
    title, parts = "", []
    if "blocks" in payload:                                        # slack
        for block in payload["blocks"]:
            text = block.get("text", {}).get("text", "")
            if block["type"] == "header":
                title = text
            elif text:
                parts.append(text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">"))
    elif "embeds" in payload:                                      # discord
        embed = payload["embeds"][0]
        title = embed.get("title", "").replace("\\", "").replace("\u200b", "")
        parts = [embed.get("description", "").replace("\\", "").replace("\u200b", "")]
        if embed.get("footer"):
            parts.append(f"({embed['footer']['text']})")
    else:
        title, parts = payload.get("title", "message"), [json.dumps(payload, indent=2, ensure_ascii=False)]
    parts = [re.sub(r"\*{1,2}([^*\n]+)\*{1,2}", r"\1", part) for part in parts]     # show bold as plain text
    width = 74
    lines = [f"+-- {channel} " + "-" * (width - len(channel) - 5), f"| {title}", "|"]
    for part in parts:
        for line in part.split("\n"):
            lines.append(f"| {line}".rstrip())
        lines.append("|")
    lines[-1] = "+" + "-" * (width - 1)
    return "\n".join(lines)


# --------------------------------------------------------------------- scenes

@dataclass
class Scene:
    key: str
    day: int
    title: str
    story: str                              # what happens on the shop, in plain words
    change: Callable                        # takes the DemoShop and changes it
    expect_code: int                        # what run-all should return
    expect_client: int                      # how many messages the client should receive
    expect_owner: int                       # how many messages YOU should receive


def _day_two(shop):
    shop.set_price("Pour-Over Kettle 1L", "$71.20")
    shop.set_price("Burr Grinder Pro", "$119.00")
    shop.set_stock("Digital Scale", "Out of stock")
    shop.add("Hand Grinder Mini", "$45.00")
    shop.remove("Gift Card")


SCENES = [
    Scene("start", 0, "The robot starts watching",
          "Nothing has changed yet. The robot memorises all 12 products as the starting point and "
          "tells the client that monitoring has begun.",
          lambda shop: None, 0, 1, 0),
    Scene("news", 1, "Prices drop and stock changes",
          "Overnight the shop cut the kettle by 20% and the grinder by 8%, sold out of the scale, "
          "added a hand grinder and dropped the gift card.",
          _day_two, 0, 1, 0),
    Scene("redesign", 2, "The shop redesigns its pages",
          "The shop's developers rename every part of the page. The robot can no longer find a single "
          "product. A naive script would announce that all 12 products were removed. This one refuses, "
          "tells the client the check could not be trusted, tells YOU the robot needs fixing, and leaves "
          "yesterday's good files in place instead of replacing them with empty ones.",
          lambda shop: setattr(shop, "redesigned", True), 8, 1, 1),
    Scene("fixed", 3, "The shop is fixed (a quiet day)",
          "The shop undoes the redesign. Nothing is different from day 2, so nobody is messaged. "
          "The notebook never lost its memory, so there is no false 'all products are back' flood.",
          lambda shop: setattr(shop, "redesigned", False), 0, 0, 0),
    Scene("heartbeat", 10, "A quiet week passes",
          "Nothing changes for a week. After 7 days of silence the robot sends one calm message, "
          "so the client knows monitoring is alive and does not have to ask.",
          lambda shop: None, 0, 1, 0),
]


@dataclass
class SceneResult:
    scene: Scene
    code: int
    summary: str
    client: list = field(default_factory=list)       # rendered messages
    owner: list = field(default_factory=list)
    files: list = field(default_factory=list)
    log: str = ""

    @property
    def as_scripted(self) -> bool:
        s = self.scene
        return (self.code == s.expect_code and len(self.client) == s.expect_client
                and len(self.owner) == s.expect_owner)


# ------------------------------------------------------------------ the folder

def check_output_dir(path, force: bool = False) -> None:
    """Refuse a bad output folder. Changes nothing, so it can run before anything expensive."""
    path = Path(path)
    if path.is_symlink():
        raise DemoError(f"{path} is a shortcut (symlink). Choose a normal folder name.")
    if path.exists():
        if not path.is_dir():
            raise DemoError(f"{path} is a file, not a folder.")
        marked = (path / MARKER).exists()
        if any(path.iterdir()) and not marked:
            raise DemoError(f"{path} is not empty and was not made by the demo, so it will not be touched. "
                            "Choose another folder, for example --output demo-output")
        if marked and not force:
            raise DemoError(f"{path} already holds a previous demo. Add --force to replace it "
                            "(only the demo's own files are removed).")


def prepare_output_dir(path, force: bool = False) -> Path:
    """
    Make the output folder ready. Refuses any folder the demo did not make (unless it is empty), and
    removes only the demo's own entries from a previous run. Nothing else is ever deleted.
    """
    path = Path(path)
    check_output_dir(path, force)
    if (path / MARKER).exists():                                    # a previous demo, and --force was given
        for name in OWN_ENTRIES:
            target = path / name
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            elif target.exists() or target.is_symlink():
                target.unlink()
    path.mkdir(parents=True, exist_ok=True)
    (path / MARKER).write_text("Made by `python -m src demo`. Safe to delete this whole folder.\n",
                               encoding="utf-8")
    return path


def browser_ready() -> Optional[str]:
    """None if a browser can be started, otherwise what to do about it."""
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            p.chromium.launch().close()
    except Exception as e:                                          # any failure means: not ready
        first = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
        return ("The demo needs the browser the tool uses. Install it with:  playwright install chromium"
                f"\n(the browser said: {first})")
    return None


def _config_text(shop: DemoShop, fmt: str, deliver_to: Path, database: Path) -> str:
    return f"""\
name: {SITE}
base_url: "{shop.base}/products"
item_selector: ".product"
field_selectors:
  name: ".title"
  price: ".price"
  availability: ".stock"
next_selector: "a.next"
required_fields: [name, price]
resilience: {{page_delay_seconds: 0, retry_base_delay: 0.05, navigation_timeout_ms: 8000, max_attempts: 2}}
tracking:
  key_fields: [name]
  watch_fields: [price, availability]
  price_fields: [price]
  database: "{database}"
export:
  directory: "{deliver_to}"
  formats: [csv, json, xlsx]
alerts:
  format: {fmt}
  url_env: {CLIENT_ENV}
  notify_on: [changes, problems, baseline]
  max_attempts: 1
  heartbeat_days: 7
"""


def _capture(function, *args):
    """Run a function, return (its result, everything it printed)."""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
        result = function(*args)
    return result, buffer.getvalue()


def _fleet_line(text: str) -> str:
    """The one line the fleet summary prints for the site, spaces tidied."""
    lines = text.splitlines()
    for number, line in enumerate(lines):
        if line.startswith("Fleet summary:") and number + 1 < len(lines):
            return " ".join(lines[number + 1].split())
    return "(no summary)"


# ------------------------------------------------------------------------ run

def run_demo(output, fmt: str = "slack", force: bool = False, show_output: bool = False,
             out=print, start: Optional[datetime] = None, check_browser: bool = True) -> int:
    from src.cli import main as cli_main

    if fmt not in ("slack", "discord"):
        raise DemoError("--format must be slack or discord")
    check_output_dir(output, force)                                 # cheap checks first: no browser needed to say no
    problem = browser_ready() if check_browser else None
    if problem:
        raise DemoError(problem)
    root = prepare_output_dir(output, force)
    config_dir, robot = root / "config", root / "robot"
    for folder in (config_dir, robot, root / "alerts", root / "deliverables"):
        folder.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / f"{SITE}.yaml"
    log_path = robot / "runs.jsonl"
    start = start or (datetime.now(timezone.utc).replace(hour=7, minute=23, second=0, microsecond=0)
                      - timedelta(days=10))

    shop, client, owner = DemoShop().start(), Inbox(), Inbox()
    results, channel = [], f"#client-alerts ({fmt})"
    out(f"Demo shop running on your computer at {shop.base} (nobody else can reach it).")
    out(f"Everything will be written to: {root}\n")
    previous_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)                               # the robot's chatter is kept for --show-output
    try:
        with patch.dict(os.environ, {CLIENT_ENV: client.url, OPS_ENV: owner.url}):
            for number, scene in enumerate(SCENES, start=1):
                when = start + timedelta(days=scene.day)
                scene.change(shop)
                folder = root / "deliverables" / f"day-{scene.day + 1:02d}"
                config_path.write_text(_config_text(shop, fmt, folder, robot / f"{SITE}.db"), encoding="utf-8")
                seen_client, seen_owner = len(client.messages), len(owner.messages)
                with patch("src.main._now", return_value=when), patch("src.cli._now", return_value=when):
                    code, text = _capture(cli_main, [
                        "run-all", str(config_dir), "--output-dir", str(robot / "data"),
                        "--log", str(log_path), "--ops-webhook-env", OPS_ENV, "--ops-format", fmt])
                result = SceneResult(
                    scene, code, _fleet_line(text),
                    client=[render_message(m, channel) for m in client.messages[seen_client:]],
                    owner=[render_message(m, f"#ops-only ({fmt})") for m in owner.messages[seen_owner:]],
                    files=sorted(str(p.relative_to(root)) for p in folder.glob("*")) if folder.exists() else [],
                    log=text)
                results.append(result)
                _tell(result, number, out, show_output)
                for index, message in enumerate(client.messages[seen_client:], start=1):
                    _save_message(root / "alerts", scene, "client", index, message, results[-1].client[index - 1])
                for index, message in enumerate(owner.messages[seen_owner:], start=1):
                    _save_message(root / "alerts", scene, "owner", index, message, results[-1].owner[index - 1])

            end = start + timedelta(days=SCENES[-1].day, hours=1)
            with patch("src.cli._now", return_value=end):
                _, status_text = _capture(cli_main, ["status", str(config_dir), "--log", str(log_path)])
            _, history_text = _capture(cli_main, ["history", str(config_path), "--limit", "10"])
    finally:
        logging.disable(previous_logging)
        shop.stop(), client.stop(), owner.stop()

    (robot / "status.txt").write_text(status_text, encoding="utf-8")
    (robot / "history.txt").write_text(history_text, encoding="utf-8")
    (root / "README.md").write_text(_readme(results, status_text, history_text, fmt), encoding="utf-8")

    out("The robot's own view after five days:")
    out(status_text.rstrip() + "\n")
    off_script = [r for r in results if not r.as_scripted]
    if off_script:
        out("The demo did NOT go as scripted:")
        for r in off_script:
            out(f"  - {r.scene.title}: exit code {r.code} (expected {r.scene.expect_code}), "
                f"{len(r.client)} client message(s) (expected {r.scene.expect_client}), "
                f"{len(r.owner)} owner message(s) (expected {r.scene.expect_owner})")
        out("Run again with --show-output to see what the robot printed.")
        return 1
    out(f"Done. Open {root / 'README.md'} for the whole story, and the files in "
        f"{root / 'deliverables'} to see what a client receives.")
    return 0


def _tell(result: SceneResult, number: int, out, show_output: bool) -> None:
    scene = result.scene
    out(f"--- Scene {number} of {len(SCENES)} · day {scene.day + 1}: {scene.title} ---")
    out(scene.story)
    out(f"Robot: {result.summary}")
    for message in result.client:
        out("\nThe client receives:\n" + message)
    for message in result.owner:
        out("\nYOU receive (private channel):\n" + message)
    if not result.client and not result.owner:
        out("Nobody is messaged.")
    if show_output:
        out("\n[robot output]\n" + result.log.rstrip())
    out("")


def _save_message(folder: Path, scene: Scene, who: str, index: int, payload: dict, text: str) -> None:
    stem = f"day-{scene.day + 1:02d}-{scene.key}-{who}" + (f"-{index}" if index > 1 else "")
    (folder / f"{stem}.txt").write_text(text + "\n", encoding="utf-8")
    (folder / f"{stem}.json").write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                                         encoding="utf-8")


def _readme(results, status_text: str, history_text: str, fmt: str) -> str:
    lines = [
        "# Demo: what the monitoring robot does",
        "",
        "Generated by `python -m src demo`. A pretend coffee-gear shop ran on this computer and the real tool",
        "watched it for five pretend days (the calendar was moved forward). Nothing here is a real client.",
        "",
        "| Day | What happened | Robot's result | Client messages | Your messages |",
        "|---|---|---|---|---|",
    ]
    for r in results:
        lines.append(f"| {r.scene.day + 1} | {r.scene.title} | {r.summary} | {len(r.client)} | {len(r.owner)} |")
    lines.append("")
    for r in results:
        lines += [f"## Day {r.scene.day + 1}: {r.scene.title}", "", r.scene.story, ""]
        for label, messages in (("The client receives", r.client), ("You receive (private)", r.owner)):
            for message in messages:
                lines += [f"**{label}:**", "", "```text", message, "```", ""]
        if not r.client and not r.owner:
            lines += ["Nobody is messaged.", ""]
        if r.files:
            lines += ["Files for the client: " + ", ".join(f"`{f}`" for f in r.files), ""]
    lines += ["## The robot's own view", "", "```text", status_text.rstrip(), "```", "",
              "```text", history_text.rstrip(), "```", "",
              "## What is in this folder", "",
              "| Folder | Contents |", "|---|---|",
              "| `deliverables/day-NN/` | the files a client receives each day: Excel workbook, CSV and JSON |",
              f"| `alerts/` | every chat message, as readable text (`.txt`) and as the exact {fmt} payload (`.json`) |",
              "| `robot/` | the notebook (`.db`), the run diary (`runs.jsonl`), `status.txt`, `history.txt` |",
              "| `config/` | the one small YAML file that describes this client's site |", ""]
    return "\n".join(lines)