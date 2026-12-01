"""
The documentation is part of the product, so it is tested.

A README that names a command which no longer exists, or an exit code the tool does not use, is worse than no
README: a client or an employer follows it and it fails. These tests keep the words and the program in step.
"""
import re
from pathlib import Path

from src.cli import build_parser, main

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
CASE = (ROOT / "docs" / "CASE_STUDY.md").read_text(encoding="utf-8")
PUBLIC_DOCS = [ROOT / "README.md", ROOT / "docs" / "CASE_STUDY.md", ROOT / "deploy" / "README.md"]


def subcommands():
    parser = build_parser()
    action = next(a for a in parser._actions if a.dest == "command")
    return sorted(action.choices) + ["run"]


def test_every_command_is_documented_in_the_readme():
    table = README.split("## The commands", 1)[1].split("##", 1)[0]
    missing = [c for c in set(subcommands()) if f"| `{c}" not in table]
    assert not missing, f"commands missing from the README table: {missing}"


def test_the_readme_does_not_document_commands_that_do_not_exist():
    table = README.split("## The commands", 1)[1].split("##", 1)[0]
    named = set(re.findall(r"^\| `([a-z-]+)", table, flags=re.M))
    assert named and named <= set(subcommands()), named - set(subcommands())


def test_every_exit_code_is_in_the_readme():
    section = README.split("## Exit codes", 1)[1].split("## One site at a time", 1)[0]
    for code in ("0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "130"):
        assert re.search(rf"^\| {code} \|", section, flags=re.M), f"exit code {code} is not documented"


def test_the_help_text_agrees_with_the_readme_about_the_special_codes(capsys):
    try:
        main(["--help"])
    except SystemExit:
        pass
    help_text = " ".join(capsys.readouterr().out.split())
    for fragment in ("run-all returns 8", "shows as 9", "130 after Ctrl-C"):
        assert fragment in help_text


def test_the_documented_run_all_options_exist():
    sub = next(a for a in build_parser()._actions if a.dest == "command").choices["run-all"]
    real = {flag for action in sub._actions for flag in action.option_strings}
    line = README.split("Useful `run-all` options:", 1)[1].split("`python -m src COMMAND --help`", 1)[0]
    named = set(re.findall(r"`(--[a-z-]+)", line))
    assert named and named <= real, named - real


def test_every_relative_link_points_at_a_real_file():
    for doc in PUBLIC_DOCS:
        text = doc.read_text(encoding="utf-8")
        for target in re.findall(r"\]\(([^)#\s]+)\)", text):
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            assert (doc.parent / target).exists(), f"{doc.name} links to a missing file: {target}"


def test_files_the_readme_names_in_backticks_exist():
    for path in re.findall(r"`((?:configs|deploy|docs|src)/[A-Za-z0-9_./-]+\.(?:yaml|md|py))`", README):
        assert (ROOT / path).exists(), f"README names a file that does not exist: {path}"


def test_every_module_in_src_is_in_the_layout_section():
    layout = README.split("## Project layout", 1)[1].split("## Tests", 1)[0]
    for module in sorted((ROOT / "src").glob("*.py")):
        if module.name in ("__init__.py", "__main__.py"):
            continue
        assert module.name in layout, f"{module.name} is missing from the README layout"


def test_the_public_docs_make_no_claims_the_project_has_not_earned():
    for doc in (ROOT / "README.md", ROOT / "docs" / "CASE_STUDY.md"):
        text = doc.read_text(encoding="utf-8").lower()
        for phrase in ("production-ready", "bypass", "undetectable", "stealth", "100% reliable", "guaranteed"):
            assert phrase not in text, f"{doc.name} uses '{phrase}'"


def test_no_real_looking_secrets_or_local_paths_in_the_docs():
    patterns = [r"hooks\.slack\.com/services/[A-Z0-9]{6,}/", r"discord(?:app)?\.com/api/webhooks/\d{6,}",
                r"hc-ping\.com/[0-9a-f-]{16,}", r"/home/[a-z][\w-]+/", r"/Users/[A-Za-z][\w-]+/", r"C:\\Users"]
    for doc in PUBLIC_DOCS + [ROOT / ".env.example"]:
        text = doc.read_text(encoding="utf-8")
        for pattern in patterns:
            assert not re.search(pattern, text), f"{doc.name} matches {pattern}"


def test_the_case_study_is_honest_about_having_no_client_yet():
    assert "No live client yet" in CASE and "portfolio build" in CASE


def test_the_example_env_file_names_variables_not_urls():
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.partition("=")
            assert re.fullmatch(r"[A-Z_][A-Z0-9_]*", name) and value == ""


def test_the_public_tests_workflow_runs_only_what_needs_no_browser():
    text = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    assert 'pytest -q -m "not integration"' in text and "pyflakes" in text
    assert "secrets." not in text                          # a public repo's tests must not need any secret