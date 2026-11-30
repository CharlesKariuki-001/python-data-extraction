import json
from pathlib import Path

import pytest

from src.fleet import (
    EXIT_CRASHED, EXIT_FLEET_ATTENTION, FleetError, check_config, check_fleet, discover_configs,
    format_summary, overall_code, run_fleet,
)


def config(path, name="shop", extra=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"""name: {name}
base_url: "http://127.0.0.1:1/"
item_selector: ".p"
field_selectors: {{name: ".n", price: ".pr"}}
{extra}""")
    return path


def tracked(db):
    return f"tracking:\n  key_fields: [name]\n  database: {db}\n"


def changes_file(counts=None, baseline=False):
    base = {"new": 0, "changed": 0, "removed": 0, "returned": 0, "held_back_removals": 0}
    base.update(counts or {})
    return {"baseline": baseline, "counts": base}


class FakeRunner:
    """Stands in for the real single-site run: records its arguments, can fail or crash on demand."""

    def __init__(self, codes=None, changes=None, crash=()):
        self.calls, self.codes, self.changes, self.crash = [], codes or {}, changes or {}, set(crash)

    def __call__(self, args):
        self.calls.append(args)
        stem = Path(args[args.index("--config") + 1]).stem
        if stem in self.crash:
            raise RuntimeError("boom")
        if stem in self.changes:
            target = Path(args[args.index("--changes-output") + 1])
            target.parent.mkdir(parents=True, exist_ok=True)         # the real run creates the folder too
            target.write_text(json.dumps(self.changes[stem]))
        return self.codes.get(stem, 0)

    def stems(self):
        return [Path(c[c.index("--config") + 1]).stem for c in self.calls]


def fleet(tmp_path, runner, names=("a", "b"), **kwargs):
    files = [config(tmp_path / "cfg" / f"{n}.yaml", name=n, extra=tracked(tmp_path / f"{n}.db")) for n in names]
    kwargs.setdefault("output_dir", str(tmp_path / "data"))
    return run_fleet(files, runner=runner, **kwargs)


# ---------- finding files ----------

def test_a_folder_gives_its_configs_sorted_and_skips_templates_and_junk(tmp_path):
    for name in ("b.yaml", "a.yml", "example_template.yaml", "_draft.yaml", ".hidden.yaml", "notes.txt"):
        (tmp_path / name).write_text("x")
    (tmp_path / "sub").mkdir()
    assert [p.name for p in discover_configs([tmp_path])] == ["a.yml", "b.yaml"]


def test_a_file_named_explicitly_is_used_even_if_it_looks_like_a_template(tmp_path):
    path = tmp_path / "example_shop.yaml"
    path.write_text("x")
    assert discover_configs([path]) == [path]


def test_the_same_file_given_twice_is_used_once(tmp_path):
    (tmp_path / "a.yaml").write_text("x")
    assert len(discover_configs([tmp_path, tmp_path / "a.yaml"])) == 1


def test_a_missing_path_and_an_empty_folder_are_clear_errors(tmp_path):
    with pytest.raises(FleetError, match="not found"):
        discover_configs([tmp_path / "nope"])
    with pytest.raises(FleetError, match="no config files found"):
        discover_configs([tmp_path])


# ---------- checking files ----------

def test_a_good_config_is_ok_and_named(tmp_path):
    check = check_config(config(tmp_path / "a.yaml", name="Shop A"))
    assert check.ok and check.name == "Shop A" and check.label == "Shop A"


def test_errors_are_short_and_readable_not_a_wall_of_pydantic(tmp_path):
    path = config(tmp_path / "a.yaml")
    path.write_text(path.read_text().replace('"http://127.0.0.1:1/"', '"ftp://x"'))
    check = check_config(path)
    assert not check.ok
    assert check.errors == ["base_url: base_url must start with http:// or https:// (got: 'ftp://x')"]
    assert "pydantic" not in " ".join(check.errors).lower()


@pytest.mark.parametrize("content", ["", "- just\n- a list\n", "name: [unclosed", "name: x\n"])
def test_every_kind_of_broken_file_is_a_finding_not_a_crash(tmp_path, content):
    path = tmp_path / "bad.yaml"
    path.write_text(content)
    check = check_config(path)
    assert not check.ok and check.errors and check.errors[0]


def test_missing_webhook_variables_are_warnings_not_errors(tmp_path):
    path = config(tmp_path / "a.yaml", extra=tracked(tmp_path / "a.db")
                  + "alerts:\n  format: generic\n  url_env: HOOK\n  secret_env: HOOK_SECRET\n")
    check = check_config(path, environ={})
    assert check.ok and len(check.warnings) == 2
    assert "HOOK is not set" in check.warnings[0] and "HOOK_SECRET" in check.warnings[1]
    assert check_config(path, environ={"HOOK": "https://x.example/a", "HOOK_SECRET": "s" * 20}).warnings == []


def test_warnings_never_contain_the_value(tmp_path):
    path = config(tmp_path / "a.yaml", extra=tracked(tmp_path / "a.db") + "alerts:\n  url_env: HOOK\n")
    check = check_config(path, environ={"HOOK": "   "})
    assert check.warnings and "https" not in check.warnings[0]


# ---------- clashes between configs ----------

def test_same_name_and_same_notebook_is_refused(tmp_path):
    a = config(tmp_path / "a.yaml", name="shop", extra=tracked(tmp_path / "shared.db"))
    b = config(tmp_path / "b.yaml", name="shop", extra=tracked(tmp_path / "shared.db"))
    found = check_fleet([a, b])
    assert not found.ok and "overwrite each other's history" in found.conflicts[0]


def test_same_name_in_different_notebooks_or_different_names_in_one_notebook_is_fine(tmp_path):
    a = config(tmp_path / "a.yaml", name="shop", extra=tracked(tmp_path / "one.db"))
    b = config(tmp_path / "b.yaml", name="shop", extra=tracked(tmp_path / "two.db"))
    c = config(tmp_path / "c.yaml", name="other", extra=tracked(tmp_path / "one.db"))
    assert check_fleet([a, b, c]).conflicts == []


def test_two_sites_exporting_the_same_files_are_refused(tmp_path):
    export = f"export:\n  directory: {tmp_path / 'out'}\n"
    a = config(tmp_path / "a.yaml", name="Shop", extra=export)
    b = config(tmp_path / "b.yaml", name="shop", extra=export)               # same slug
    assert "same export files" in check_fleet([a, b]).conflicts[0]
    c = config(tmp_path / "c.yaml", name="Shop", extra=f"export:\n  directory: {tmp_path / 'else'}\n")
    assert check_fleet([a, c]).conflicts == []


def test_two_files_with_the_same_name_in_different_folders_are_refused(tmp_path):
    a = config(tmp_path / "x" / "shop.yaml", name="one", extra=tracked(tmp_path / "1.db"))
    b = config(tmp_path / "y" / "shop.yaml", name="two", extra=tracked(tmp_path / "2.db"))
    assert "both called 'shop.yaml'" in check_fleet([a, b]).conflicts[0]


def test_an_invalid_config_cannot_cause_a_false_clash(tmp_path):
    a = config(tmp_path / "a.yaml", name="shop", extra=tracked(tmp_path / "s.db"))
    (tmp_path / "b.yaml").write_text("name: shop\n")
    found = check_fleet([a, tmp_path / "b.yaml"])
    assert found.conflicts == [] and not found.ok


# ---------- running ----------

def test_each_site_gets_its_own_output_files_and_the_shared_flags(tmp_path):
    runner = FakeRunner()
    fleet(tmp_path, runner, extra_args=["--no-alerts"])
    first = runner.calls[0]
    assert first[:2] == ["--config", str(tmp_path / "cfg" / "a.yaml")]
    assert first[first.index("--output") + 1] == str(tmp_path / "data" / "a.json")
    assert first[first.index("--changes-output") + 1] == str(tmp_path / "data" / "a_changes.json")
    assert first[-1] == "--no-alerts" and runner.calls[1][3] == str(tmp_path / "data" / "b.json")


def test_one_sites_trouble_never_stops_the_others(tmp_path):
    runner = FakeRunner(codes={"a": 3})
    results = fleet(tmp_path, runner, names=("a", "b", "c"))
    assert runner.stems() == ["a", "b", "c"]
    assert [r.code for r in results] == [3, 0, 0]
    assert results[0].label == "PARTIAL" and "some pages could not be loaded" in results[0].detail


def test_an_invalid_config_is_reported_for_that_site_and_not_run(tmp_path, capsys):
    good = config(tmp_path / "good.yaml", name="good", extra=tracked(tmp_path / "g.db"))
    bad = tmp_path / "bad.yaml"
    bad.write_text("name: bad\nbase_url: nope\nitem_selector: x\nfield_selectors: {a: b}\n")
    runner = FakeRunner()
    results = run_fleet([bad, good], runner=runner, output_dir=str(tmp_path / "data"))
    assert runner.stems() == ["good"]
    assert [(r.name, r.code) for r in results] == [("bad", 1), ("good", 0)]
    assert "base_url" in results[0].detail and "Config error" in capsys.readouterr().err


def test_a_crash_is_caught_reported_and_the_fleet_carries_on(tmp_path, capsys):
    runner = FakeRunner(crash=["a"])
    results = fleet(tmp_path, runner)
    assert [r.code for r in results] == [EXIT_CRASHED, 0]
    assert results[0].label == "CRASHED" and "RuntimeError: boom" in results[0].detail
    assert "Traceback" in capsys.readouterr().err                           # the developer can still debug it


def test_ctrl_c_stops_the_fleet_instead_of_being_swallowed(tmp_path):
    class Interrupt(FakeRunner):
        def __call__(self, args):
            raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        fleet(tmp_path, Interrupt())


def test_details_come_from_what_the_run_found(tmp_path):
    runner = FakeRunner(changes={
        "a": changes_file({"new": 3}, baseline=True),
        "b": changes_file({"changed": 2, "new": 1}),
        "c": changes_file(),
        "d": changes_file({"held_back_removals": 7}),
    })
    results = fleet(tmp_path, runner, names=("a", "b", "c", "d", "e"))
    assert [r.detail for r in results] == [
        "first run: 3 item(s) remembered", "2 changed · 1 new", "no changes",
        "7 removal(s) held back", "scraped"]                               # e: no tracking file written


def test_a_stale_changes_file_from_an_earlier_run_is_never_reported(tmp_path):
    stale = tmp_path / "data" / "a_changes.json"
    stale.parent.mkdir()
    stale.write_text(json.dumps(changes_file({"new": 99})))
    results = fleet(tmp_path, FakeRunner(codes={"a": 5}), names=("a",))
    assert "99" not in results[0].detail and results[0].label == "NOTEBOOK"


def test_delay_pauses_between_sites_but_not_after_the_last(tmp_path):
    pauses = []
    fleet(tmp_path, FakeRunner(), names=("a", "b", "c"), delay=2.5, sleep=pauses.append)
    assert pauses == [2.5, 2.5]
    pauses.clear()
    fleet(tmp_path, FakeRunner(), names=("a", "b"), delay=0, sleep=pauses.append)
    assert pauses == []


def test_only_and_skip_pick_sites_by_file_name_or_site_name(tmp_path):
    files = [config(tmp_path / "cfg" / "file-a.yaml", name="Alpha", extra=tracked(tmp_path / "a.db")),
             config(tmp_path / "cfg" / "file-b.yaml", name="Beta", extra=tracked(tmp_path / "b.db")),
             config(tmp_path / "cfg" / "file-c.yaml", name="Gamma", extra=tracked(tmp_path / "c.db"))]
    runner = FakeRunner()
    run_fleet(files, runner=runner, only=["Alpha", "file-c"], output_dir=str(tmp_path / "d"))
    assert runner.stems() == ["file-a", "file-c"]
    runner = FakeRunner()
    run_fleet(files, runner=runner, skip=["Beta"], output_dir=str(tmp_path / "d"))
    assert runner.stems() == ["file-a", "file-c"]


def test_a_name_that_matches_nothing_is_an_error_that_lists_the_real_ones(tmp_path):
    runner = FakeRunner()
    with pytest.raises(FleetError, match=r"--only 'typo' matches no site. Available: a, b"):
        fleet(tmp_path, runner, only=["typo"])
    with pytest.raises(FleetError, match="--skip 'typo'"):
        fleet(tmp_path, runner, skip=["typo"])
    with pytest.raises(FleetError, match="nothing left"):
        fleet(tmp_path, runner, skip=["a", "b"])
    assert runner.calls == []


def test_a_dangerous_clash_stops_everything_before_any_site_runs(tmp_path):
    a = config(tmp_path / "a.yaml", name="shop", extra=tracked(tmp_path / "s.db"))
    b = config(tmp_path / "b.yaml", name="shop", extra=tracked(tmp_path / "s.db"))
    runner = FakeRunner()
    with pytest.raises(FleetError, match="refusing to run"):
        run_fleet([a, b], runner=runner, output_dir=str(tmp_path / "d"))
    assert runner.calls == []


# ---------- the summary ----------

def test_overall_code_is_zero_only_when_every_site_is_fine(tmp_path):
    assert overall_code(fleet(tmp_path, FakeRunner())) == 0
    assert overall_code(fleet(tmp_path, FakeRunner(codes={"b": 7}))) == EXIT_FLEET_ATTENTION == 8


def test_the_summary_lists_every_site_and_counts_the_trouble(tmp_path):
    results = fleet(tmp_path, FakeRunner(codes={"b": 7}, changes={"a": changes_file({"changed": 1})}))
    text = format_summary(results, 12.34)
    assert "Fleet summary: 2 site(s) in 12.3s" in text
    assert "OK          a  1 changed" in text
    assert "ALERT       b  an alert could not be delivered; it will be retried next run" in text
    assert text.endswith("Result: 1 of 2 site(s) need attention.")
    assert format_summary(fleet(tmp_path, FakeRunner()), 1).endswith("Result: every site is fine.")



# ---------- Phase 5 step 2: the callback behind the run log ----------

def test_on_result_is_called_the_moment_each_site_finishes_and_before_the_next_starts(tmp_path):
    order = []

    class Watching(FakeRunner):
        def __call__(self, args):
            order.append(f"start {Path(args[1]).stem}")
            return super().__call__(args)

    bad = tmp_path / "cfg" / "bad.yaml"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("name: bad\n")
    good = [config(tmp_path / "cfg" / f"{n}.yaml", name=n, extra=tracked(tmp_path / f"{n}.db")) for n in ("a", "b")]
    results = run_fleet([good[0], bad, good[1]], runner=Watching(), output_dir=str(tmp_path / "data"),
                        on_result=lambda r: order.append(f"done {r.path.stem}"))
    assert order == ["start a", "done a", "done bad", "start b", "done b"]
    assert [r.path.stem for r in results] == ["a", "bad", "b"]


def test_a_crashing_site_is_still_reported_to_on_result(tmp_path):
    seen = []
    fleet(tmp_path, FakeRunner(crash=["a"]), on_result=seen.append)
    assert [(r.path.stem, r.code) for r in seen] == [("a", 9), ("b", 0)]


def test_no_pause_is_wasted_on_a_site_that_never_touched_the_network(tmp_path):
    bad = tmp_path / "cfg" / "a.yaml"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("name: a\n")
    good = config(tmp_path / "cfg" / "b.yaml", name="b", extra=tracked(tmp_path / "b.db"))
    pauses = []
    run_fleet([bad, good], runner=FakeRunner(), delay=1.5, sleep=pauses.append, output_dir=str(tmp_path / "d"))
    assert pauses == []