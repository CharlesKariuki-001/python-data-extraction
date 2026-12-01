"""
The scripts that save and restore the robot's memory between scheduled runs, tested with REAL git:
a bare "remote" on this computer, and every simulated "fresh machine" is a separate clone.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
SCRIPTS = PROJECT / "deploy" / "github-actions" / "scripts"
PULL, PUSH = SCRIPTS / "state_pull.sh", SCRIPTS / "state_push.sh"

pytestmark = pytest.mark.skipif(shutil.which("git") is None or shutil.which("bash") is None,
                                reason="needs git and bash")

ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_TERMINAL_PROMPT": "0"}


def sh(cwd, *args, check=True):
    done = subprocess.run(args, cwd=cwd, env=ENV, capture_output=True, text=True)
    if check and done.returncode != 0:
        raise AssertionError(f"{args} failed:\n{done.stdout}\n{done.stderr}")
    return done


@pytest.fixture
def origin(tmp_path):
    """A remote with an ops repo on main: client configs, as in real life."""
    bare = tmp_path / "origin.git"
    sh(tmp_path, "git", "init", "--bare", "-q", "-b", "main", str(bare))
    seed = tmp_path / "seed"
    sh(tmp_path, "git", "clone", "-q", str(bare), str(seed))
    (seed / "clients").mkdir()
    (seed / "clients" / "shop.yaml").write_text("name: shop\n")
    (seed / ".gitignore").write_text("/state/\n")
    sh(seed, "git", "add", "-A")
    sh(seed, "git", "commit", "-q", "-m", "ops repo")
    sh(seed, "git", "push", "-q", "origin", "HEAD:main")
    return bare


def machine(origin, tmp_path, name):
    """A brand-new machine: nothing on it except a fresh clone."""
    path = tmp_path / name
    sh(tmp_path, "git", "clone", "-q", str(origin), str(path))
    return path


def pull(machine_dir, check=True):
    return sh(machine_dir, "bash", str(PULL), "state", check=check)


def push(machine_dir, check=True):
    return sh(machine_dir, "bash", str(PUSH), "state", check=check)


def remote_files(origin):
    done = sh(origin, "git", "ls-tree", "-r", "--name-only", "state", check=False)
    return sorted(done.stdout.split())


def remote_commits(origin):
    return int(sh(origin, "git", "rev-list", "--count", "state").stdout)


def test_the_first_run_starts_empty_and_saves_a_branch_with_only_state_files(origin, tmp_path):
    a = machine(origin, tmp_path, "m1")
    assert "first run" in pull(a).stdout
    assert not (a / "state" / "clients").exists()                 # the ops repo's files must not leak in
    (a / "state" / "shop.db").write_text("notebook v1")
    (a / "state" / "runs.jsonl").write_text('{"a": 1}\n')
    assert "State saved" in push(a).stdout
    assert remote_files(origin) == [".gitignore", "runs.jsonl", "shop.db"]       # no clients/shop.yaml
    assert sh(origin, "git", "log", "-1", "--format=%s", "state").stdout.startswith("state: ")


def test_the_next_machine_gets_the_memory_back_and_history_stays_one_commit(origin, tmp_path):
    a = machine(origin, tmp_path, "m1")
    pull(a)
    (a / "state" / "shop.db").write_text("v1")
    push(a)

    b = machine(origin, tmp_path, "m2")
    assert "State restored" in pull(b).stdout
    assert (b / "state" / "shop.db").read_text() == "v1"
    (b / "state" / "shop.db").write_text("v2")
    (b / "state" / "runs.jsonl").write_text("line\n")
    push(b)
    assert remote_commits(origin) == 1                            # replaced, not piled up

    c = machine(origin, tmp_path, "m3")
    pull(c)
    assert (c / "state" / "shop.db").read_text() == "v2" and (c / "state" / "runs.jsonl").read_text() == "line\n"


def test_an_unchanged_state_saves_nothing(origin, tmp_path):
    a = machine(origin, tmp_path, "m1")
    pull(a)
    (a / "state" / "shop.db").write_text("v1")
    push(a)
    before = sh(origin, "git", "rev-parse", "state").stdout
    b = machine(origin, tmp_path, "m2")
    pull(b)
    assert "unchanged" in push(b).stdout
    assert sh(origin, "git", "rev-parse", "state").stdout == before


def test_sqlite_side_files_are_never_saved(origin, tmp_path):
    a = machine(origin, tmp_path, "m1")
    pull(a)
    (a / "state" / "shop.db").write_text("v1")
    (a / "state" / "shop.db-wal").write_text("side file")
    (a / "state" / "shop.db-shm").write_text("side file")
    push(a)
    assert remote_files(origin) == [".gitignore", "shop.db"]


def test_a_remote_that_cannot_be_reached_is_NOT_treated_as_a_first_run(origin, tmp_path):
    """The dangerous case: 'no branch' and 'cannot ask' must not look the same, or the real history gets erased."""
    a = machine(origin, tmp_path, "m1")
    sh(a, "git", "remote", "set-url", "origin", str(tmp_path / "does-not-exist.git"))
    done = pull(a, check=False)
    assert done.returncode == 1 and "Not starting from empty state" in done.stderr
    assert not (a / "state").exists()


def test_pull_never_overwrites_an_existing_folder(origin, tmp_path):
    a = machine(origin, tmp_path, "m1")
    (a / "state").mkdir()
    (a / "state" / "precious.txt").write_text("keep me")
    done = pull(a, check=False)
    assert done.returncode == 1 and "refusing to overwrite" in done.stderr
    assert (a / "state" / "precious.txt").read_text() == "keep me"


def test_two_runs_at_once_the_second_save_is_refused_and_nothing_is_overwritten(origin, tmp_path):
    seed = machine(origin, tmp_path, "m0")
    pull(seed)
    (seed / "state" / "shop.db").write_text("v0")
    push(seed)

    a, b = machine(origin, tmp_path, "m1"), machine(origin, tmp_path, "m2")
    pull(a)
    pull(b)
    (a / "state" / "shop.db").write_text("from A")
    (b / "state" / "shop.db").write_text("from B")
    push(a)
    refused = push(b, check=False)
    assert refused.returncode == 1 and "REFUSED" in refused.stderr
    c = machine(origin, tmp_path, "m3")
    pull(c)
    assert (c / "state" / "shop.db").read_text() == "from A"        # A's save survived


def test_two_first_runs_at_once_the_second_cannot_erase_the_first(origin, tmp_path):
    a, b = machine(origin, tmp_path, "m1"), machine(origin, tmp_path, "m2")
    pull(a)
    pull(b)                                                         # both think they are the first run
    (a / "state" / "shop.db").write_text("from A")
    (b / "state" / "shop.db").write_text("from B")
    push(a)
    assert push(b, check=False).returncode == 1
    c = machine(origin, tmp_path, "m3")
    pull(c)
    assert (c / "state" / "shop.db").read_text() == "from A"


def test_the_ops_repo_itself_is_untouched_by_saving_state(origin, tmp_path):
    a = machine(origin, tmp_path, "m1")
    pull(a)
    (a / "state" / "shop.db").write_text("v1")
    push(a)
    assert sh(a, "git", "status", "--porcelain").stdout.strip() == ""        # state/ is ignored by the ops repo
    assert sh(origin, "git", "rev-list", "--count", "main").stdout.strip() == "1"
    assert (a / "clients" / "shop.yaml").exists()


def test_pushing_a_missing_folder_is_an_error(origin, tmp_path):
    a = machine(origin, tmp_path, "m1")
    done = push(a, check=False)
    assert done.returncode == 1 and "not found" in done.stderr


def test_the_scripts_pass_a_syntax_check_and_the_workflows_start_them_through_bash():
    """
    The workflows run `bash <script>`, so the scripts do not need the executable bit. That bit is lost whenever
    a file is pasted into an editor, unzipped on Windows or copied between machines, so a test that demanded it
    would fail for a reason that never matters.
    """
    workflows = (PULL.parent.parent / "monitor.yml").read_text() + (PULL.parent.parent / "watchdog.yml").read_text()
    for script in (PULL, PUSH):
        assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
        for line in workflows.splitlines():
            if script.name in line and "run:" in line:
                assert "run: bash " in line, line


def test_a_plain_folder_is_refused_so_the_ops_repos_own_history_is_never_rewritten(origin, tmp_path):
    """If the restore step failed or was skipped, state/ is just a folder inside the ops repo."""
    a = machine(origin, tmp_path, "m1")
    (a / "state").mkdir()
    (a / "state" / "shop.db").write_text("written by a run that never restored anything")
    head_before = sh(a, "git", "rev-parse", "HEAD").stdout
    done = push(a, check=False)
    assert done.returncode == 1 and "not the state checkout" in done.stderr
    assert sh(a, "git", "rev-parse", "HEAD").stdout == head_before           # main's history untouched
    assert sh(origin, "git", "rev-parse", "--verify", "--quiet", "state", check=False).returncode != 0