"""
CI helpers: the small pieces a scheduled run on a fresh cloud machine needs.

A scheduled run starts on a BRAND NEW machine every time. Two things follow:

  1. Secrets (webhook URLs) must be handed over safely. `load_env_block`
     reads them from ONE secret and exports them to the later steps, masked
     in the logs, accepting only names that a config actually asks for.

  2. The robot's memory (the notebooks and the run log) must be saved at the
     end and brought back at the start. Saving a DAMAGED notebook would
     poison every future run, so `check_state` inspects them first.

Nothing here prints a secret value. Error messages quote line NUMBERS and
variable NAMES only, because a malformed line might itself be a pasted URL.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from src.runlog import read_records
from src.store import SCHEMA_VERSION

NAME_PATTERN = re.compile(r"[A-Z_][A-Z0-9_]*")
# Names that would change how the machine itself behaves, never a client's webhook.
RESERVED_PREFIXES = ("GITHUB_", "RUNNER_", "ACTIONS_", "INPUT_")
RESERVED_NAMES = frozenset({
    "PATH", "HOME", "USER", "SHELL", "IFS", "ENV", "BASH_ENV", "CI", "TMPDIR",
    "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE", "PYTHONWARNINGS",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES", "NODE_OPTIONS",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE",
    "PLAYWRIGHT_BROWSERS_PATH",
})
WARN_FILE_BYTES = 50 * 1024 * 1024        # GitHub refuses files over 100 MB; warn long before that
FAIL_FILE_BYTES = 90 * 1024 * 1024


def is_reserved(name: str) -> bool:
    return name in RESERVED_NAMES or name.startswith(RESERVED_PREFIXES)


# ------------------------------------------------------------ secrets block

@dataclass
class EnvBlock:
    pairs: list = field(default_factory=list)       # [(NAME, value)] in file order
    errors: list = field(default_factory=list)      # readable, never contain a value


def parse_env_block(text: str, allowed=None) -> EnvBlock:
    """
    Read lines of NAME=value. Blank lines and lines starting with # are ignored.
    One layer of matching quotes around a value is removed.
    allowed: if given, only these names are accepted (anything else is an error:
             a typo would silently do nothing, and a stray name could be an attack).
    """
    block, seen = EnvBlock(), set()
    for number, raw in enumerate((text or "").replace("\r\n", "\n").split("\n"), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, value = line.partition("=")
        name, value = name.strip(), value.strip()
        if not separator:
            block.errors.append(f"line {number}: expected NAME=value")
            continue
        if not NAME_PATTERN.fullmatch(name):
            block.errors.append(f"line {number}: the name is not a valid variable name "
                                "(capital letters, digits and underscores)")
            continue
        if is_reserved(name):
            block.errors.append(f"line {number}: {name} is reserved and cannot be set from secrets")
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if not value:
            block.errors.append(f"line {number}: {name} has no value")
            continue
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            block.errors.append(f"line {number}: {name} contains a control character")
            continue
        if name in seen:
            block.errors.append(f"line {number}: {name} appears twice")
            continue
        if allowed is not None and name not in allowed:
            block.errors.append(f"line {number}: {name} is not used by any config "
                                "(typo? or a variable that should not be here)")
            continue
        seen.add(name)
        block.pairs.append((name, value))
    return block


def escape_command_data(value: str) -> str:
    """GitHub's workflow commands treat % and line breaks specially; escape them so the mask is exact."""
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def write_github_env(pairs, env_file, out=print) -> None:
    """Mask every value in the logs FIRST, then export the variables to the later steps."""
    for _, value in pairs:
        out(f"::add-mask::{escape_command_data(value)}")
    with open(env_file, "a", encoding="utf-8") as f:
        for name, value in pairs:
            f.write(f"{name}={value}\n")


def referenced_names(checks) -> set:
    """The environment variable NAMES the (valid) configs ask for."""
    names = set()
    for check in checks:
        if check.model is not None and check.model.alerts is not None:
            names.add(check.model.alerts.url_env)
            if check.model.alerts.secret_env:
                names.add(check.model.alerts.secret_env)
    return names


# --------------------------------------------------------------- state check

@dataclass
class FileCheck:
    path: Path
    status: str             # OK, WARN, SKIPPED, CORRUPT
    note: str = ""


@dataclass
class StateReport:
    files: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(f.status == "CORRUPT" for f in self.files)


def _check_notebook(path: Path) -> FileCheck:
    size = path.stat().st_size
    if size > FAIL_FILE_BYTES:
        return FileCheck(path, "CORRUPT", f"{size // 1024 // 1024} MB: too big for GitHub (limit 100 MB)")
    conn = None
    try:
        conn = sqlite3.connect(str(path), isolation_level=None)
        verdict = conn.execute("PRAGMA integrity_check").fetchall()
        if verdict != [("ok",)]:
            return FileCheck(path, "CORRUPT", "integrity check failed: " + str(verdict[0][0])[:100])
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "runs" not in tables or "items" not in tables:
            return FileCheck(path, "SKIPPED", "not one of this tool's notebooks")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            return FileCheck(path, "CORRUPT", f"made by a newer version of the tool (schema {version})")
        # Fold the write-ahead log into the main file so that ONE file holds everything we save.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        count = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    except sqlite3.Error as e:
        return FileCheck(path, "CORRUPT", f"cannot be read: {e}")
    finally:
        if conn is not None:
            conn.close()
    for extra in (path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
        if extra.exists() and extra.stat().st_size == 0:
            extra.unlink()
    if size > WARN_FILE_BYTES:
        return FileCheck(path, "WARN", f"{count} run(s); {size // 1024 // 1024} MB is getting large")
    return FileCheck(path, "OK", f"{count} run(s)")


def check_state(root, log_name: Optional[str] = "runs.jsonl") -> StateReport:
    """Inspect everything about to be saved. Any CORRUPT file means: do NOT save."""
    root = Path(root)
    report = StateReport()
    for path in sorted(root.rglob("*.db")):
        if ".git" in path.parts:
            continue
        report.files.append(_check_notebook(path))
    log = root / log_name if log_name else None
    if log is not None and log.exists():
        try:
            read = read_records(log)
        except OSError as e:
            report.files.append(FileCheck(log, "CORRUPT", f"cannot be read: {e}"))
        else:
            status = "WARN" if read.skipped else "OK"
            note = f"{len(read.entries)} entr{'y' if len(read.entries) == 1 else 'ies'}"
            if read.skipped:
                note += f"; {read.skipped} unreadable line(s) are ignored"
            report.files.append(FileCheck(log, status, note))
    return report