"""
The whole scheduled-run story with REAL git and the REAL tool, minus only the browser:

    day 1  fresh machine: restore (nothing yet) -> secrets -> run -> check -> save
    day 2  ANOTHER fresh machine: the notebook comes back, so a price drop is noticed and alerted
    day 3  ANOTHER fresh machine: the same change is not reported twice
    later  the watchdog, on yet another machine, sees that nothing has run for days

Every "machine" is a brand-new clone. The only thing that survives between them is the `state` branch.
"""
import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from src.cli import main
from src.extractor import RunReport
from tests.webhook_server import WebhookServer

PROJECT = Path(__file__).resolve().parents[1]
SCRIPTS = PROJECT / "deploy" / "github-actions" / "scripts"
ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_TERMINAL_PROMPT": "0"}

pytestmark = pytest.mark.skipif(shutil.which("git") is None or shutil.which("bash") is None,
                                reason="needs git and bash")

CONFIG = """name: shop
base_url: "https://example.com"
item_selector: ".p"
field_selectors: {name: ".n", price: ".pr"}
tracking:
  key_fields: [name]
  price_fields: [price]
  database: state/shop.db
alerts:
  format: slack
  url_env: SHOP_HOOK
  max_attempts: 1
"""


def sh(cwd, *args):
    done = subprocess.run(args, cwd=cwd, env=ENV, capture_output=True, text=True)
    assert done.returncode == 0, f"{args}\n{done.stdout}\n{done.stderr}"
    return done


class World:
    """The GitHub side: one remote, one client chat, one outside 'dead-man's switch' service."""

    def __init__(self, tmp_path, monkeypatch, capsys):
        self.tmp, self.monkeypatch, self.capsys = tmp_path, monkeypatch, capsys
        self.chat, self.outside = WebhookServer().start(), WebhookServer().start()
        self.origin = tmp_path / "origin.git"
        sh(tmp_path, "git", "init", "--bare", "-q", "-b", "main", str(self.origin))
        seed = tmp_path / "seed"
        sh(tmp_path, "git", "clone", "-q", str(self.origin), str(seed))
        (seed / "clients").mkdir()
        (seed / "clients" / "shop.yaml").write_text(CONFIG)
        shutil.copy(PROJECT / "deploy" / "ops-repo" / ".gitignore", seed / ".gitignore")
        sh(seed, "git", "add", "-A")
        sh(seed, "git", "commit", "-q", "-m", "ops repo")
        sh(seed, "git", "push", "-q", "origin", "HEAD:main")
        self.count = 0

    def stop(self):
        self.chat.stop()
        self.outside.stop()

    def new_machine(self):
        self.count += 1
        path = self.tmp / f"machine{self.count}"
        sh(self.tmp, "git", "clone", "-q", str(self.origin), str(path))
        self.monkeypatch.chdir(path)
        for name in ("SHOP_HOOK", "HEALTHCHECK_URL", "CLIENT_ENV"):
            self.monkeypatch.delenv(name, raising=False)
        return path

    def restore(self, machine):
        return sh(machine, "bash", str(SCRIPTS / "state_pull.sh"), "state").stdout

    def secrets(self):
        """What the workflow's secrets step does: one block in, masked variables out."""
        self.monkeypatch.setenv("CLIENT_ENV", f"SHOP_HOOK={self.chat.url}\n")
        env_file = Path("ghenv")
        assert main(["ci-env", "--from-env", "CLIENT_ENV", "--configs", "clients/", "--github-env", str(env_file)]) == 0
        for line in env_file.read_text().splitlines():          # GitHub would apply these to the later steps
            name, _, value = line.partition("=")
            self.monkeypatch.setenv(name, value)
        self.monkeypatch.setenv("HEALTHCHECK_URL", self.outside.url)

    def run_fleet(self, records, day=0):
        with patch("src.main.DynamicExtractor") as extractor:
            extractor.return_value.run.return_value = records
            extractor.return_value.last_run = RunReport(pages_scraped=1)
            return main(["run-all", "clients/", "--state-dir", "state", "--output-dir", "out",
                         "--log", "state/runs.jsonl", "--ping-env", "HEALTHCHECK_URL"])

    def save(self, machine):
        assert main(["state-check", "state"]) == 0
        return sh(machine, "bash", str(SCRIPTS / "state_push.sh"), "state").stdout

    def day(self, records):
        machine = self.new_machine()
        restored = self.restore(machine)
        self.secrets()
        code = self.run_fleet(records)
        saved = self.save(machine)
        return machine, code, restored, saved

    def alerts(self):
        return [json.dumps(b, ensure_ascii=False) for b in self.chat.bodies()]


@pytest.fixture
def world(tmp_path, monkeypatch, capsys):
    w = World(tmp_path, monkeypatch, capsys)
    yield w
    w.stop()


def shelf(price):
    return [{"name": "Kettle", "price": price}, {"name": "Mug", "price": "$12.00"}]


def test_the_notebook_survives_three_brand_new_machines_and_each_change_is_reported_once(world):
    # Day 1: nothing exists yet. A silent baseline, and the memory is saved.
    machine, code, restored, saved = world.day(shelf("$100.00"))
    assert code == 0 and "first run" in restored and "State saved" in saved
    assert world.alerts() == []

    # Day 2: a different machine. The notebook came back, so the price drop is NOTICED and sent to the client.
    machine, code, restored, saved = world.day(shelf("$80.00"))
    assert "State restored" in restored and code == 0
    [alert] = world.alerts()
    assert "shop: changes detected" in alert and "Kettle: price $100.00 → $80.00 (-20.0%)" in alert

    # Day 3: another machine, the same prices. The change is not reported twice.
    machine, code, restored, saved = world.day(shelf("$80.00"))
    assert code == 0 and len(world.alerts()) == 1
    capsys_out = world.capsys.readouterr().out
    assert "no changes" in capsys_out

    # The outside service heard from the robot on every day, and the history is still ONE commit.
    assert len(world.outside.requests) == 3
    assert sh(world.origin, "git", "rev-list", "--count", "state").stdout.strip() == "1"

    # The diary and the notebook both survived: the history command (a 4th machine) tells the whole story.
    check = world.new_machine()
    world.restore(check)
    world.capsys.readouterr()                                  # forget the earlier output
    assert main(["history", "clients/shop.yaml"]) == 0
    history = world.capsys.readouterr().out
    assert history.count("\n     ") == 3 and "first run: 2 item(s) remembered" in history and "1 changed" in history


def test_without_the_restore_step_every_run_looks_like_the_first_which_is_why_the_workflow_has_it(world):
    world.day(shelf("$100.00"))
    machine = world.new_machine()                              # day 2, but the restore step is skipped
    world.secrets()
    assert world.run_fleet(shelf("$80.00")) == 0
    assert world.alerts() == []                                # the drop was never noticed: it was a "first run" again
    refused = subprocess.run(["bash", str(SCRIPTS / "state_push.sh"), "state"], cwd=machine, env=ENV,
                             capture_output=True, text=True)
    assert refused.returncode == 1 and "not the state checkout" in refused.stderr    # and it cannot be saved over the real one
    check = world.new_machine()
    world.restore(check)
    world.capsys.readouterr()                                                        # forget the earlier output
    assert main(["history", "clients/shop.yaml"]) == 0
    history = world.capsys.readouterr().out
    assert history.count("first run") == 1 and history.count("\n     ") == 1        # the real history: one run, intact


def test_a_corrupted_notebook_is_caught_before_it_can_be_saved_over_the_good_one(world):
    world.day(shelf("$100.00"))
    machine = world.new_machine()
    world.restore(machine)
    (machine / "state" / "shop.db").write_bytes(b"damaged" * 100)        # something went wrong during the run
    assert main(["state-check", "state"]) == 5                           # the workflow stops here: no save step runs
    check = world.new_machine()
    world.restore(check)
    assert main(["state-check", "state"]) == 0                           # the saved notebook is still the good one


def test_the_watchdog_on_yet_another_machine_notices_when_the_monitor_stopped_running(world):
    world.day(shelf("$100.00"))
    watch = world.new_machine()
    world.restore(watch)
    log = "state/runs.jsonl"
    assert main(["status", "clients/", "--log", log, "--max-age-hours", "36"]) == 0
    assert "HEALTHY" in world.capsys.readouterr().out
    later = datetime.now(timezone.utc) + timedelta(days=3)                # three days pass and nobody runs the monitor
    with patch("src.cli._now", return_value=later):
        world.monkeypatch.setenv("OPS_WEBHOOK", world.chat.url)
        assert main(["status", "clients/", "--log", log, "--max-age-hours", "36",
                     "--ops-webhook-env", "OPS_WEBHOOK"]) == 8
    out = world.capsys.readouterr().out
    assert "STALE" in out and "no run for 3 days" in out
    assert "Health check: 1 of 1 site(s) need attention" in world.alerts()[-1]