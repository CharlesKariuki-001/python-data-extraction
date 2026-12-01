"""
Fleet: look after MANY client sites at once.

A freelancer with ten monitoring clients does not want ten commands. This
file finds the config files, checks them, runs every site one after the
other, and prints one summary of who is fine and who needs attention.

Three rules shape everything here:

  1. One site's trouble never stops the others. A broken config, a crash
     or a down website is reported for THAT site, and the rest still run.
  2. Mistakes that could damage data stop the whole fleet BEFORE anything
     runs: two configs sharing one notebook under the same site name would
     overwrite each other's history, so that is refused up front.
  3. Nothing here touches the network or a browser except by calling the
     normal single-site run (src.main.main). Checking configs is free.
"""
from __future__ import annotations

import json
import os
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from pydantic import ValidationError

from src.config import load_config
from src.exporters import slugify
from src.main import (
    EXIT_ABORTED, EXIT_ALERT_ERROR, EXIT_CONFIG_ERROR, EXIT_EXPORT_ERROR, EXIT_OK,
    EXIT_PARTIAL, EXIT_STORE_ERROR, EXIT_SUSPICIOUS, main as run_one,
)

EXIT_FLEET_ATTENTION = 8        # at least one site did not finish cleanly
EXIT_CRASHED = 9                # a site's run crashed unexpectedly (a bug); the fleet carried on

CONFIG_SUFFIXES = (".yaml", ".yml")
# Files that are templates or hidden are skipped when a FOLDER is given.
# A file named explicitly is always used.
SKIPPED_PREFIXES = ("example", "_", ".")

LABELS = {
    EXIT_OK: "OK", EXIT_CONFIG_ERROR: "CONFIG", EXIT_ABORTED: "ABORTED", EXIT_PARTIAL: "PARTIAL",
    EXIT_SUSPICIOUS: "SUSPICIOUS", EXIT_STORE_ERROR: "NOTEBOOK", EXIT_EXPORT_ERROR: "EXPORT",
    EXIT_ALERT_ERROR: "ALERT", EXIT_CRASHED: "CRASHED",
}
HINTS = {
    EXIT_CONFIG_ERROR: "the config or a webhook setting is invalid",
    EXIT_ABORTED: "a page failed and the config says abort",
    EXIT_PARTIAL: "some pages could not be loaded",
    EXIT_SUSPICIOUS: "most items vanished at once; removals held back",
    EXIT_STORE_ERROR: "the notebook could not be used",
    EXIT_EXPORT_ERROR: "the export files could not be written",
    EXIT_ALERT_ERROR: "an alert could not be delivered; it will be retried next run",
}


class FleetError(Exception):
    """The fleet cannot start (nothing found, a name matches nothing, a dangerous clash)."""


# ------------------------------------------------------------- finding files

def discover_configs(paths) -> list:
    """
    Turn the paths the user typed into a list of config files.
    A folder gives its .yaml/.yml files (not templates, not hidden ones),
    sorted by name. A file is used as given. Duplicates are dropped.
    """
    found, seen = [], set()
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            candidates = sorted(p for p in path.iterdir()
                                if p.is_file() and p.suffix.lower() in CONFIG_SUFFIXES
                                and not p.name.startswith(SKIPPED_PREFIXES))
        elif path.is_file():
            candidates = [path]
        else:
            raise FleetError(f"not found: {raw}")
        for candidate in candidates:
            key = candidate.resolve()
            if key not in seen:
                seen.add(key)
                found.append(candidate)
    if not found:
        raise FleetError("no config files found (looked for .yaml/.yml files; "
                         "templates named example* and files starting with _ or . are skipped)")
    return found


# ------------------------------------------------------------ checking files

def explain_error(exc: Exception) -> list:
    """A readable list of problems instead of a wall of Pydantic text."""
    if isinstance(exc, ValidationError):
        lines = []
        for err in exc.errors():
            where = ".".join(str(part) for part in err["loc"])
            message = err["msg"].removeprefix("Value error, ")
            lines.append(f"{where}: {message}" if where else message)
        return lines or ["invalid configuration"]
    text = str(exc).strip()
    return [text.splitlines()[0] if text else type(exc).__name__]


@dataclass
class ConfigCheck:
    path: Path
    name: str = ""
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    model: Optional[object] = None

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def label(self) -> str:
        return self.name or self.path.stem


@dataclass
class FleetCheck:
    checks: list
    conflicts: list

    @property
    def ok(self) -> bool:
        return not self.conflicts and all(c.ok for c in self.checks)


def check_config(path: Path, environ=None, state_dir=None) -> ConfigCheck:
    environ = os.environ if environ is None else environ
    check = ConfigCheck(path=Path(path))
    try:
        model = load_config(path)
    except Exception as exc:                       # any kind of bad file is a finding, not a crash
        check.errors = explain_error(exc)
        return check
    check.model, check.name = model, model.name
    if state_dir is not None and model.tracking is not None:
        # On a fresh machine (a CI runner) only the state folder is brought back. A notebook kept anywhere
        # else is forgotten after every run, so EVERY run looks like a first run and nothing is ever reported.
        notebook, root = Path(model.tracking.database).resolve(), Path(state_dir).resolve()
        if not notebook.is_relative_to(root):
            check.errors.append(
                f"tracking.database '{model.tracking.database}' is outside the state folder "
                f"'{state_dir}'. A scheduled run on a fresh machine would forget it and treat every run "
                f"as the first one. Put the notebook under {state_dir}/")
    if model.alerts is not None:
        if not environ.get(model.alerts.url_env, "").strip():
            check.warnings.append(f"alerts: environment variable {model.alerts.url_env} is not set "
                                  "(a real run will refuse to start until it is)")
        if model.alerts.secret_env and not environ.get(model.alerts.secret_env, ""):
            check.warnings.append(f"alerts: environment variable {model.alerts.secret_env} is not set")
    return check


def _conflicts(checks) -> list:
    """Clashes BETWEEN configs that would make them damage each other."""
    problems = []
    valid = [c for c in checks if c.model is not None]

    def clash(key_of, describe):
        seen = {}
        for check in valid:
            key = key_of(check)
            if key is None:
                continue
            if key in seen:
                problems.append(describe(seen[key], check, key))
            else:
                seen[key] = check

    clash(lambda c: (c.path.stem.lower(), "stem"),
          lambda a, b, k: f"two config files are both called '{a.path.name}' ({a.path} and {b.path}); "
                          "run-all names each site's output file after the file name, so rename one")
    clash(lambda c: (c.name, str(Path(c.model.tracking.database).resolve())) if c.model.tracking else None,
          lambda a, b, k: f"{a.path.name} and {b.path.name} share the site name '{b.name}' AND the "
                          f"notebook {k[1]}: they would overwrite each other's history")
    clash(lambda c: (slugify(c.name), str(Path(c.model.export.directory).resolve())) if c.model.export else None,
          lambda a, b, k: f"{a.path.name} and {b.path.name} would write the same export files "
                          f"into {k[1]}")
    return problems


def check_fleet(files, environ=None, state_dir=None) -> FleetCheck:
    checks = [check_config(path, environ, state_dir) for path in files]
    return FleetCheck(checks, _conflicts(checks))


# ----------------------------------------------------------------- running

@dataclass
class SiteResult:
    path: Path
    name: str
    code: int
    seconds: float = 0.0
    detail: str = ""

    @property
    def label(self) -> str:
        return LABELS.get(self.code, f"EXIT {self.code}")


def _news(changes_path: Path) -> str:
    """One short phrase about what the run found, read from its changes file."""
    try:
        data = json.loads(changes_path.read_text(encoding="utf-8"))
        counts = data["counts"]
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    if data.get("baseline"):
        return f"first run: {counts.get('new', 0)} item(s) remembered"
    parts = [f"{counts[k]} {k}" for k in ("changed", "new", "removed", "returned") if counts.get(k)]
    if counts.get("held_back_removals"):
        parts.append(f"{counts['held_back_removals']} removal(s) held back")
    return " · ".join(parts) if parts else "no changes"


def _matches(check: ConfigCheck, names) -> bool:
    return check.path.stem in names or (check.name and check.name in names)


def select(checks, only=(), skip=()) -> list:
    """Narrow the fleet by file name or site name. A name that matches nothing is an error."""
    available = sorted({n for c in checks for n in (c.path.stem, c.name) if n})
    for option, names in (("--only", only), ("--skip", skip)):
        for name in names:
            if not any(_matches(c, {name}) for c in checks):
                raise FleetError(f"{option} {name!r} matches no site. Available: {', '.join(available)}")
    chosen = [c for c in checks if not only or _matches(c, set(only))]
    chosen = [c for c in chosen if not (skip and _matches(c, set(skip)))]
    if not chosen:
        raise FleetError("nothing left to run after --only/--skip")
    return chosen


def run_fleet(files, output_dir="data", extra_args=(), only=(), skip=(), delay: float = 0.0,
              runner=None, sleep=time.sleep, clock=time.monotonic, out=print, environ=None,
              on_result=None, state_dir=None) -> list:
    """
    Run every selected site in turn and return one SiteResult each.

    extra_args are passed to every site's run (for example --no-alerts).
    The output files are named after the config file, so sites never share
    an output: <output_dir>/<file-stem>.json and <file-stem>_changes.json.

    on_result is called with each SiteResult THE MOMENT that site finishes
    (the run log uses it), so a Ctrl-C or a crash later in the fleet cannot
    lose the record of the sites that already ran.
    """
    runner = runner or run_one
    fleet = check_fleet(files, environ, state_dir)
    if fleet.conflicts:
        raise FleetError("refusing to run, because these configs would damage each other:\n  - "
                         + "\n  - ".join(fleet.conflicts))
    chosen = select(fleet.checks, only, skip)

    results = []

    def finished(result):
        results.append(result)
        if on_result is not None:
            on_result(result)

    for index, check in enumerate(chosen, start=1):
        out(f"\n=== [{index}/{len(chosen)}] {check.label} ({check.path}) ===")
        started = clock()

        if not check.ok:
            more = f" (+{len(check.errors) - 1} more)" if len(check.errors) > 1 else ""
            print(f"Config error: {check.errors[0]}{more}", file=sys.stderr)
            finished(SiteResult(check.path, check.label, EXIT_CONFIG_ERROR, clock() - started,
                                check.errors[0] + more))
            continue                                # no request was made, so no politeness pause

        stem = check.path.stem
        changes_path = Path(output_dir) / f"{stem}_changes.json"
        changes_path.unlink(missing_ok=True)        # never read a leftover from an earlier run
        args = ["--config", str(check.path), "--output", str(Path(output_dir) / f"{stem}.json"),
                "--changes-output", str(changes_path), *extra_args]
        try:
            code = runner(args)
            detail = ""
        except KeyboardInterrupt:
            raise
        except Exception as exc:                    # a bug in one site must not stop the others
            traceback.print_exc()
            code, detail = EXIT_CRASHED, f"crashed: {type(exc).__name__}: {exc}"

        news = _news(changes_path)
        if not detail:
            hint = HINTS.get(code, "")
            detail = " · ".join(part for part in (news, hint) if part) if code != EXIT_OK else \
                (news or "scraped")
        finished(SiteResult(check.path, check.label, code, clock() - started, detail))

        if delay > 0 and index < len(chosen):
            sleep(delay)
    return results


def overall_code(results) -> int:
    return EXIT_OK if all(r.code == EXIT_OK for r in results) else EXIT_FLEET_ATTENTION


def format_summary(results, seconds: float) -> str:
    width = max((len(r.name) for r in results), default=0)
    lines = [f"Fleet summary: {len(results)} site(s) in {seconds:.1f}s"]
    for r in results:
        lines.append(f"  {r.label:<11} {r.name:<{width}}  {r.detail}".rstrip())
    bad = sum(1 for r in results if r.code != EXIT_OK)
    lines.append("Result: every site is fine." if not bad
                 else f"Result: {bad} of {len(results)} site(s) need attention.")
    return "\n".join(lines)