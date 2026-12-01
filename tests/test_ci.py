import shutil
import sqlite3

import pytest

from src import ci
from src.ci import (
    check_state, escape_command_data, is_reserved, parse_env_block, write_github_env,
)
from src.cli import main
from src.extractor import RunReport
from src.monitor import apply_run
from src.store import Store
from src.tracking import TrackingSettings

URL = "https://hooks.slack.com/services/T0/B0/TOKEN123"
SETTINGS = TrackingSettings(site="shop", key_fields=("name",), watch_fields=("price",), price_fields=("price",))
OK = RunReport(pages_scraped=1)


# ---------- the secret block ----------

def test_a_normal_block_is_read_in_order_ignoring_blank_lines_and_comments():
    block = parse_env_block(f"# clients\n\nSHOP_HOOK={URL}\n  OTHER_HOOK = 'https://x.example/b'  \nQ=\"v\"\n")
    assert block.errors == []
    assert block.pairs == [("SHOP_HOOK", URL), ("OTHER_HOOK", "https://x.example/b"), ("Q", "v")]


def test_windows_line_endings_are_fine_and_values_may_contain_equals_signs():
    block = parse_env_block("A=https://x.example/?a=1&b=2\r\nB=two\r\n")
    assert block.pairs == [("A", "https://x.example/?a=1&b=2"), ("B", "two")] and block.errors == []


def test_only_the_expected_names_are_accepted():
    block = parse_env_block("SHOP_HOOK=https://a.example\nSHOP_HOOKK=https://b.example\n", allowed={"SHOP_HOOK"})
    assert [n for n, _ in block.pairs] == ["SHOP_HOOK"]
    assert block.errors == ["line 2: SHOP_HOOKK is not used by any config (typo? or a variable that should not be here)"]


@pytest.mark.parametrize("name", ["PATH", "PYTHONPATH", "LD_PRELOAD", "GITHUB_ENV", "GITHUB_PATH",
                                  "RUNNER_TEMP", "NODE_OPTIONS", "HTTPS_PROXY", "BASH_ENV"])
def test_names_that_change_how_the_machine_behaves_are_refused_even_if_a_config_asks(name):
    assert is_reserved(name)
    block = parse_env_block(f"{name}=something\n", allowed={name})
    assert block.pairs == [] and "reserved" in block.errors[0]


def test_errors_never_contain_a_value_even_when_the_line_is_a_pasted_secret():
    text = f"{URL}\nlowercase={URL}\nGOOD=\nTWO=a\nTWO=b\nBAD=ctrl\x01char\nhttps://x/y?z={URL}\n"
    block = parse_env_block(text, allowed={"GOOD", "TWO", "BAD"})
    assert len(block.errors) == 6
    assert "TOKEN123" not in " ".join(block.errors) and "https" not in " ".join(block.errors)
    assert [e.split(":")[0] for e in block.errors] == [f"line {i}" for i in (1, 2, 3, 5, 6, 7)]
    assert "no value" in block.errors[2] and "appears twice" in block.errors[3] and "control character" in block.errors[4]


def test_empty_text_gives_nothing_and_no_error():
    assert parse_env_block("").pairs == [] and parse_env_block(None).errors == []


@pytest.mark.parametrize("raw, escaped", [("a%2Fb", "a%252Fb"), ("100%", "100%25"), ("a\nb", "a%0Ab"), ("a\rb", "a%0Db"),
                                          ("plain", "plain")])
def test_mask_commands_escape_percent_and_line_breaks_so_the_mask_is_exact(raw, escaped):
    assert escape_command_data(raw) == escaped


def test_values_are_masked_before_they_are_exported_and_the_file_is_appended_to(tmp_path):
    env_file = tmp_path / "github_env"
    env_file.write_text("EXISTING=1\n")
    lines = []
    write_github_env([("A_HOOK", URL), ("B_HOOK", "https://x.example/100%")], env_file, out=lines.append)
    assert lines == [f"::add-mask::{URL}", "::add-mask::https://x.example/100%25"]
    assert env_file.read_text() == f"EXISTING=1\nA_HOOK={URL}\nB_HOOK=https://x.example/100%\n"


# ---------- the ci-env command ----------

def config(path, hook="SHOP_HOOK", secret=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    extra = f"  secret_env: {secret}\n  format: generic\n" if secret else "  format: slack\n"
    path.write_text(f"""name: {path.stem}
base_url: "http://127.0.0.1:1/"
item_selector: ".p"
field_selectors: {{name: ".n", price: ".pr"}}
tracking:
  key_fields: [name]
  database: {path.parent / (path.stem + ".db")}
alerts:
  url_env: {hook}
{extra}""")
    return str(path)


@pytest.fixture
def secret_block(monkeypatch):
    def set_block(text):
        monkeypatch.setenv("CLIENT_ENV", text)
    return set_block


def test_ci_env_exports_what_the_configs_use_and_never_prints_a_value_in_its_summary(tmp_path, secret_block, capsys):
    configs = tmp_path / "clients"
    config(configs / "a.yaml", "A_HOOK")
    config(configs / "b.yaml", "B_HOOK", secret="B_SECRET")
    secret_block(f"A_HOOK={URL}\nB_HOOK=https://hooks.slack.com/services/T1/B1/TOKEN456\nB_SECRET=a-long-signing-secret-1\n")
    env_file = tmp_path / "ghenv"
    assert main(["ci-env", "--from-env", "CLIENT_ENV", "--configs", str(configs), "--github-env", str(env_file)]) == 0
    out = capsys.readouterr().out
    summary = out.strip().splitlines()[-1]
    assert summary == "Exported 3 variable(s) (values are masked in the logs): A_HOOK, B_HOOK, B_SECRET"
    assert out.count("::add-mask::") == 3 and "TOKEN123" not in summary
    assert env_file.read_text().splitlines()[0] == f"A_HOOK={URL}"


def test_ci_env_uses_the_github_env_variable_by_default(tmp_path, secret_block, monkeypatch):
    configs = tmp_path / "clients"
    config(configs / "a.yaml")
    secret_block(f"SHOP_HOOK={URL}\n")
    monkeypatch.setenv("GITHUB_ENV", str(tmp_path / "ghenv"))
    assert main(["ci-env", "--from-env", "CLIENT_ENV", "--configs", str(configs)]) == 0
    assert (tmp_path / "ghenv").read_text() == f"SHOP_HOOK={URL}\n"


def test_check_only_exports_nothing_so_you_can_test_the_block_on_your_own_computer(tmp_path, secret_block, capsys, monkeypatch):
    monkeypatch.delenv("GITHUB_ENV", raising=False)
    configs = tmp_path / "clients"
    config(configs / "a.yaml")
    secret_block(f"SHOP_HOOK={URL}\n")
    assert main(["ci-env", "--from-env", "CLIENT_ENV", "--configs", str(configs), "--check-only"]) == 0
    out = capsys.readouterr().out
    assert "Checked 1 variable(s): SHOP_HOOK. Nothing was exported." in out and "add-mask" not in out


def test_any_problem_exports_nothing_at_all(tmp_path, secret_block, capsys):
    configs = tmp_path / "clients"
    config(configs / "a.yaml")
    secret_block(f"SHOP_HOOK={URL}\nTYPO_HOOK={URL}\n")
    env_file = tmp_path / "ghenv"
    assert main(["ci-env", "--from-env", "CLIENT_ENV", "--configs", str(configs), "--github-env", str(env_file)]) == 1
    captured = capsys.readouterr()
    assert not env_file.exists() and "TYPO_HOOK is not used by any config" in captured.err
    assert "Nothing was exported." in captured.err and "TOKEN123" not in captured.err + captured.out


def test_a_missing_or_empty_secret_is_a_clear_error(tmp_path, secret_block, capsys, monkeypatch):
    configs = tmp_path / "clients"
    config(configs / "a.yaml")
    monkeypatch.delenv("CLIENT_ENV", raising=False)
    assert main(["ci-env", "--from-env", "CLIENT_ENV", "--configs", str(configs), "--check-only"]) == 1
    assert "empty or not set" in capsys.readouterr().err
    secret_block("  \n")
    assert main(["ci-env", "--from-env", "CLIENT_ENV", "--configs", str(configs), "--check-only"]) == 1


def test_it_will_not_run_without_a_list_of_expected_names(tmp_path, secret_block, capsys):
    secret_block(f"SHOP_HOOK={URL}\n")
    assert main(["ci-env", "--from-env", "CLIENT_ENV", "--check-only"]) == 1
    assert "--configs" in capsys.readouterr().err
    assert main(["ci-env", "--from-env", "CLIENT_ENV", "--allow", "SHOP_HOOK", "--check-only"]) == 0


def test_a_config_whose_variable_is_missing_from_the_secret_is_a_warning_not_a_failure(tmp_path, secret_block, capsys):
    configs = tmp_path / "clients"
    config(configs / "a.yaml", "A_HOOK")
    config(configs / "b.yaml", "B_HOOK")
    secret_block(f"A_HOOK={URL}\n")
    assert main(["ci-env", "--from-env", "CLIENT_ENV", "--configs", str(configs), "--check-only"]) == 0
    assert "warning: B_HOOK is used by a config but is not in the secret" in capsys.readouterr().err


def test_outside_github_actions_it_refuses_to_export(tmp_path, secret_block, capsys, monkeypatch):
    monkeypatch.delenv("GITHUB_ENV", raising=False)
    configs = tmp_path / "clients"
    config(configs / "a.yaml")
    secret_block(f"SHOP_HOOK={URL}\n")
    assert main(["ci-env", "--from-env", "CLIENT_ENV", "--configs", str(configs)]) == 1
    assert "GITHUB_ENV is not set" in capsys.readouterr().err


def test_the_from_env_option_takes_a_name_not_the_secret(tmp_path, capsys):
    assert main(["ci-env", "--from-env", f"X={URL}", "--allow", "X", "--check-only"]) == 1
    assert "TOKEN123" not in capsys.readouterr().err


# ---------- state-check ----------

def notebook(path, runs=1):
    with Store(path) as store:
        for _ in range(runs):
            apply_run(store, SETTINGS, [{"name": "A", "price": "$1.00"}], OK)


def test_a_healthy_notebook_is_ok_and_counts_its_runs(tmp_path):
    notebook(tmp_path / "a.db", runs=3)
    [item] = check_state(tmp_path).files
    assert (item.status, item.note) == ("OK", "3 run(s)")


def test_the_notebook_file_alone_holds_everything_after_the_check(tmp_path):
    """SQLite keeps recent writes in a side file. If only the .db were saved, they would be lost."""
    live = tmp_path / "live"
    live.mkdir()
    store = Store(live / "a.db")                                    # left OPEN on purpose: the side file has data
    apply_run(store, SETTINGS, [{"name": "A", "price": "$1.00"}], OK)
    apply_run(store, SETTINGS, [{"name": "A", "price": "$2.00"}], OK)
    report = check_state(live)
    saved = tmp_path / "saved"
    saved.mkdir()
    shutil.copy(live / "a.db", saved / "a.db")                      # exactly what gets committed
    store.close()
    assert report.ok
    assert sqlite3.connect(saved / "a.db").execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 2


@pytest.mark.parametrize("damage", ["garbage", "truncated"])
def test_a_damaged_notebook_is_corrupt_and_blocks_saving(tmp_path, damage):
    path = tmp_path / "a.db"
    notebook(path, runs=5)
    if damage == "garbage":
        path.write_bytes(b"this is not a database at all" * 50)
    else:
        path.write_bytes(path.read_bytes()[:150])
    report = check_state(tmp_path)
    assert not report.ok and report.files[0].status == "CORRUPT"


def test_a_notebook_that_opens_fine_but_is_inconsistent_is_still_corrupt(tmp_path):
    """The sneaky kind of damage: no error on opening, wrong data inside. Only the integrity check sees it."""
    path = tmp_path / "a.db"
    notebook(path)
    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute("PRAGMA ignore_check_constraints = ON")
    raw.execute("INSERT INTO items (site, item_key, data, status, first_seen_run, last_seen_run) "
                "VALUES ('shop', 'k', '{}', 'bogus', 1, 1)")
    raw.close()                                                     # a NEW connection: the pragma above is gone
    check = sqlite3.connect(path)
    verdict = check.execute("PRAGMA integrity_check").fetchall()
    check.close()
    if verdict == [("ok",)]:
        pytest.skip("this SQLite version does not check constraints in integrity_check")
    [item] = check_state(tmp_path).files
    assert item.status == "CORRUPT" and "integrity check failed" in item.note


def test_a_notebook_from_a_newer_tool_version_is_refused(tmp_path):
    path = tmp_path / "a.db"
    notebook(path)
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA user_version = 99")
    raw.commit()
    raw.close()
    [item] = check_state(tmp_path).files
    assert item.status == "CORRUPT" and "newer version" in item.note


def test_some_other_database_is_skipped_not_judged(tmp_path):
    raw = sqlite3.connect(tmp_path / "other.db")
    raw.execute("CREATE TABLE x (a)")
    raw.commit()
    raw.close()
    report = check_state(tmp_path)
    assert report.ok and report.files[0].status == "SKIPPED"


def test_files_too_big_for_github_are_refused_and_large_ones_warned(tmp_path, monkeypatch):
    notebook(tmp_path / "a.db")
    monkeypatch.setattr(ci, "WARN_FILE_BYTES", 1)
    report = check_state(tmp_path)
    assert report.ok and report.files[0].status == "WARN"
    monkeypatch.setattr(ci, "FAIL_FILE_BYTES", 1)
    report = check_state(tmp_path)
    assert not report.ok and "too big for GitHub" in report.files[0].note


def test_notebooks_in_sub_folders_are_found_and_the_git_folder_is_ignored(tmp_path):
    notebook(tmp_path / "deep" / "a.db")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "weird.db").write_bytes(b"junk")
    assert [f.path.name for f in check_state(tmp_path).files] == ["a.db"]


def test_the_run_log_is_checked_too(tmp_path):
    (tmp_path / "runs.jsonl").write_text("garbage\n")
    [item] = check_state(tmp_path).files
    assert item.status == "WARN" and "1 unreadable line(s)" in item.note
    assert check_state(tmp_path, log_name=None).files == []


def test_state_check_command(tmp_path, capsys):
    assert main(["state-check", str(tmp_path / "nope")]) == 1
    assert main(["state-check", str(tmp_path)]) == 0
    assert "Nothing to check yet" in capsys.readouterr().out
    notebook(tmp_path / "a.db")
    assert main(["state-check", str(tmp_path)]) == 0
    assert "State is safe to save." in capsys.readouterr().out
    (tmp_path / "a.db").write_bytes(b"x" * 500)
    assert main(["state-check", str(tmp_path)]) == 5
    assert "Do NOT save this state" in capsys.readouterr().err