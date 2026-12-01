"""
Guards for the workflow files in deploy/. They cannot run here, so these tests pin the properties
that make them safe, and fail if a later edit quietly weakens one. (The files are also checked with
`actionlint`, the official linter, when it is installed.)
"""
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from src.cli import build_parser, main

PROJECT = Path(__file__).resolve().parents[1]
DEPLOY = PROJECT / "deploy" / "github-actions"
FILES = {"monitor": DEPLOY / "monitor.yml", "watchdog": DEPLOY / "watchdog.yml"}


def load(name):
    return yaml.safe_load(FILES[name].read_text(encoding="utf-8"))


def triggers(workflow):
    return workflow.get("on") or workflow.get(True)        # YAML reads the bare word `on` as True


def steps(workflow):
    [job] = workflow["jobs"].values()
    return job["steps"]


def step(workflow, name_part):
    [found] = [s for s in steps(workflow) if name_part in s.get("name", "")]
    return found


@pytest.fixture(params=sorted(FILES))
def workflow(request):
    return load(request.param)


# ---------- every workflow ----------

def test_only_scheduled_and_manual_triggers_never_pull_requests_or_pushes(workflow):
    assert set(triggers(workflow)) == {"schedule", "workflow_dispatch"}


def test_permissions_are_stated_and_minimal(workflow):
    assert workflow["permissions"] in ({"contents": "read"}, {"contents": "write"})


def test_the_machine_image_is_pinned_and_a_timeout_stops_a_hung_job(workflow):
    [job] = workflow["jobs"].values()
    assert job["runs-on"] != "ubuntu-latest" and re.fullmatch(r"ubuntu-\d\d\.\d\d", job["runs-on"])
    assert 1 <= job["timeout-minutes"] <= 90


def test_no_schedule_fires_at_the_busy_top_of_the_hour(workflow):
    for entry in triggers(workflow)["schedule"]:
        assert entry["cron"].split()[0] not in ("0", "00", "*"), entry["cron"]


def test_secrets_appear_only_in_env_blocks_never_in_scripts_or_inputs(workflow):
    for s in steps(workflow):
        assert "secrets." not in s.get("run", "") and "secrets." not in str(s.get("with", ""))
    text = FILES["monitor"].read_text() + FILES["watchdog"].read_text()
    assert "secrets.GITHUB_TOKEN" not in text                 # the default token is used implicitly


def test_scripts_contain_no_expression_injection(workflow):
    """${{ }} inside a run: script is pasted into the shell BEFORE it runs. Values go through env: instead."""
    for s in steps(workflow):
        assert "${{" not in s.get("run", ""), s["name"]


def test_only_official_actions_pinned_to_a_version(workflow):
    for s in steps(workflow):
        if "uses" in s:
            owner, _, rest = s["uses"].partition("/")
            assert owner == "actions" and re.search(r"@(v\d+|[0-9a-f]{40})$", s["uses"]), s["uses"]


def test_the_tool_is_fetched_from_a_variable_you_can_pin_without_editing_the_workflow(workflow):
    fetch = step(workflow, "Check out the tool")
    assert fetch["with"]["ref"] == "${{ vars.TOOL_REF || 'main' }}"
    assert fetch["with"]["persist-credentials"] is False       # the tool's code never sees the write token
    assert fetch["with"]["path"] == "tool"


def test_every_command_the_workflows_run_uses_flags_that_really_exist(workflow):
    parser = build_parser()
    seen = 0
    for s in steps(workflow):
        script = s.get("run", "")
        for line in re.split(r"\n(?=python -m src )", script.replace(">\n", "\n").replace("\n          ", " ")):
            line = line.strip()
            if not line.startswith("python -m src ") or '"${args[@]}"' in line:
                continue
            parser.parse_args(shlex.split(line)[3:])           # raises SystemExit(2) on an unknown flag
            seen += 1
    assert seen >= 1


# ---------- the monitor ----------

def test_monitor_runs_one_at_a_time_so_two_runs_cannot_overwrite_each_others_notebooks():
    workflow = load("monitor")
    assert workflow["concurrency"] == {"group": "monitor-state", "cancel-in-progress": False}
    assert workflow["permissions"] == {"contents": "write"}


def test_monitor_never_saves_state_unless_the_restore_worked_and_the_check_passed():
    workflow = load("monitor")
    save = step(workflow, "Save the robot's memory")["if"]
    assert "!cancelled()" in save and "steps.restore.outcome == 'success'" in save
    assert "steps.check.outcome == 'success'" in save
    check = step(workflow, "Check the state before saving")
    assert check["id"] == "check" and "steps.restore.outcome == 'success'" in check["if"]


def test_monitor_steps_are_in_a_safe_order():
    names = [s["name"] for s in steps(load("monitor"))]
    order = ["Restore the robot's memory", "Load the client webhook secrets", "Check the configs", "Run every client",
             "Check the state before saving", "Save the robot's memory", "Turn the job red"]
    positions = [next(i for i, n in enumerate(names) if part in n) for part in order]
    assert positions == sorted(positions)


def test_the_fleet_step_cannot_stop_the_saving_steps_and_stops_before_the_job_times_out():
    workflow = load("monitor")
    fleet = step(workflow, "Run every client")
    [job] = workflow["jobs"].values()
    assert fleet["timeout-minutes"] < job["timeout-minutes"]
    assert "exit 0" in fleet["run"] and 'echo "code=$?" >> "$GITHUB_OUTPUT"' in fleet["run"]
    for flag in ("--state-dir state", "--log state/runs.jsonl", "--ops-webhook-env OPS_WEBHOOK",
                 "--ping-env HEALTHCHECK_URL", "--output-dir out"):
        assert flag in fleet["run"], flag


def test_a_manual_runs_client_name_goes_through_an_environment_variable_and_is_quoted():
    fleet = step(load("monitor"), "Run every client")
    assert fleet["env"]["ONLY"] == "${{ inputs.only }}" and 'args+=(--only "$ONLY")' in fleet["run"]


def test_the_job_turns_red_when_clients_need_attention_so_github_emails_you_too():
    red = step(load("monitor"), "Turn the job red")
    assert "steps.fleet.outputs.code != '0'" in red["if"] and "exit 1" in red["run"]


def test_the_fleet_flags_in_the_script_are_accepted_by_the_real_parser():
    run = step(load("monitor"), "Run every client")["run"]
    block = re.search(r"args=\((.*?)\)\n", run, re.S).group(1)
    tokens = shlex.split(block.replace("\n", " "))
    parsed = build_parser().parse_args(["run-all", *tokens])
    assert parsed.state_dir == "state" and parsed.ping_env == "HEALTHCHECK_URL" and parsed.delay == 2


def test_the_two_checkouts_differ_correctly_the_ops_repo_keeps_credentials_to_push_the_tool_does_not():
    first = steps(load("monitor"))[0]
    assert first["uses"].startswith("actions/checkout") and "persist-credentials" not in first.get("with", {})


def test_backups_include_hidden_files_but_never_the_git_folder():
    backup = step(load("monitor"), "14-day backup")
    assert backup["with"]["retention-days"] == 14 and "!state/.git" in backup["with"]["path"]
    assert backup["with"]["include-hidden-files"] is True


# ---------- the watchdog ----------

def test_watchdog_is_read_only_runs_separately_and_needs_no_browser():
    workflow = load("watchdog")
    assert workflow["permissions"] == {"contents": "read"}
    assert "playwright install" not in FILES["watchdog"].read_text()
    assert workflow["concurrency"]["group"] == "watchdog" and workflow["concurrency"]["group"] != "monitor-state"


def test_watchdog_reads_the_same_log_the_monitor_writes_with_a_limit_that_fits_a_daily_schedule():
    watchdog = step(load("watchdog"), "Is every client")["run"]
    monitor = step(load("monitor"), "Run every client")["run"]
    assert "--log state/runs.jsonl" in watchdog and "--log state/runs.jsonl" in monitor
    hours = int(re.search(r"--max-age-hours (\d+)", watchdog).group(1))
    assert 24 < hours <= 48                                    # a day plus room for GitHub's delays, not a week


def test_watchdog_runs_more_often_than_the_monitor_so_a_missed_run_is_noticed_the_same_day():
    def per_day(name):
        return len(triggers(load(name))["schedule"])
    assert "*/6" in triggers(load("watchdog"))["schedule"][0]["cron"]
    assert per_day("monitor") == 1


# ---------- the template and the real linter ----------

def test_the_client_template_is_a_valid_config_that_keeps_its_notebook_in_the_state_folder(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    shutil.copy(PROJECT / "deploy" / "ops-repo" / "clients" / "_template.yaml", tmp_path / "client.yaml")
    assert main(["validate", "client.yaml", "--state-dir", "state"]) == 0
    assert "OK" in capsys.readouterr().out


def test_the_ops_repo_ignore_file_keeps_per_run_folders_out_of_git():
    lines = (PROJECT / "deploy" / "ops-repo" / ".gitignore").read_text().split()
    assert {"/state/", "/out/", "/tool/", ".env"} <= set(lines)


@pytest.mark.skipif(shutil.which("actionlint") is None, reason="actionlint is not installed")
def test_the_official_workflow_linter_finds_nothing():
    done = subprocess.run(["actionlint", *map(str, FILES.values())], capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr