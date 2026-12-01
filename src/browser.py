"""
Browser setup: builds the browser "context" the extractor works inside.

A context is like a fresh, private browser profile. This is where we
decide three things before any page loads:

1. WHO we say we are  -> an honest, identifiable user agent.
2. HOW LONG we wait   -> timeouts come from the config, not hardcoded.
3. WHAT we download   -> skip images/fonts/media we never read, so pages
   load faster and use less of the site's bandwidth.

Note what this file does NOT do: it does not disguise the scraper as a
human visitor or try to dodge bot detection. We identify ourselves and
scrape public pages politely.

Module 2 adds two optional things on top, both off unless the config asks:

* Authorized session reuse. A client who gives us an account on their own
  portal logs in ONCE in a visible browser (`save-session`); the saved
  browser state (cookies) is then loaded into later runs so we do not log
  in again. If the saved session stops working, `SessionExpiredError` says
  so plainly and the run holds back removals until the operator refreshes it.
* A proxy pool for operators who must send traffic through an approved
  network egress point. Credentials come from environment variables, are
  masked in every log line, and an unhealthy proxy is benched for a while.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, Iterable, List, Mapping, Optional
from urllib.parse import unquote, urlsplit

if TYPE_CHECKING:  # only for type hints; avoids a circular import at runtime
    from src.extractor import ResilienceSettings

logger = logging.getLogger(__name__)

# Standard "compatible bot" format (same style search engines use): it
# says what we are and where to find out more.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (compatible; PythonDataExtraction/1.0; "
    "+https://github.com/CharlesKariuki-001/python-data-extraction)"
)


def resolve_user_agent(settings: "ResilienceSettings") -> str:
    """Use the user_agent from the config if given, else the honest default."""
    return settings.user_agent or DEFAULT_USER_AGENT


class ResourceBlocker:
    """
    Decides, for every request the page makes, "download it" or "skip it".

    Playwright calls this object once per request. It also counts both
    outcomes so we can log "blocked 42 requests" later.
    """

    def __init__(self, blocked_types: Iterable[str]):
        self.blocked_types = frozenset(blocked_types)
        self.blocked_count = 0
        self.allowed_count = 0

    def should_block(self, resource_type: str) -> bool:
        return resource_type in self.blocked_types

    def __call__(self, route) -> None:
        if self.should_block(route.request.resource_type):
            self.blocked_count += 1
            route.abort()
        else:
            self.allowed_count += 1
            route.continue_()


# --------------------------------------------------------------------------
# Authorized session reuse
# --------------------------------------------------------------------------

SESSIONS_DIR = "sessions"


@dataclass
class SessionSettings:
    """Engine-side settings for reusing a saved, authorized login session."""
    storage_state_path: str
    logged_in_selector: Optional[str] = None
    login_url: Optional[str] = None       # None = the site's base_url


class SessionExpiredError(Exception):
    """
    The saved login session no longer works: the page was loaded but the
    element that only appears when logged in is missing. The operator must
    refresh the session with `save-session`.
    """

    def __init__(self, message: str, *, url: Optional[str] = None, selector: str = ""):
        super().__init__(message)
        self.url = url
        self.selector = selector


def validate_storage_state_path(value: str) -> str:
    """
    A session file must be a relative `.json` path inside the local
    `sessions/` directory, which is kept out of Git. Raises ValueError.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError("session.storage_state_path cannot be blank")
    normalized = value.strip().replace("\\", "/")
    parts = PurePosixPath(normalized).parts
    if PurePosixPath(normalized).is_absolute() or (parts and parts[0].endswith(":")):
        raise ValueError(
            f"session.storage_state_path must be relative, inside {SESSIONS_DIR}/ (got {value!r})"
        )
    if ".." in parts:
        raise ValueError("session.storage_state_path must not contain '..'")
    if len(parts) < 2 or parts[0] != SESSIONS_DIR:
        raise ValueError(
            f"session.storage_state_path must live inside {SESSIONS_DIR}/, "
            f"for example {SESSIONS_DIR}/client_portal_state.json (got {value!r})"
        )
    if not normalized.lower().endswith(".json"):
        raise ValueError("session.storage_state_path must end in .json")
    return normalized


def ensure_logged_in(page, logged_in_selector: Optional[str], url: Optional[str] = None) -> None:
    """Raise SessionExpiredError if the signed-in marker is absent from the page."""
    if not logged_in_selector:
        return
    if page.query_selector(logged_in_selector) is None:
        raise SessionExpiredError(
            f"Saved session no longer works: {logged_in_selector!r} was not found at "
            f"{url or 'the page'}. Run save-session to log in again.",
            url=url, selector=logged_in_selector,
        )


def prepare_sessions_dir(state_path: Path) -> None:
    """Create the session folder with its own .gitignore so state files are never committed."""
    state_path.parent.mkdir(parents=True, exist_ok=True)
    guard = state_path.parent / ".gitignore"
    if not guard.exists():
        guard.write_text("*\n!.gitignore\n", encoding="utf-8")


# --------------------------------------------------------------------------
# Proxy pool
# --------------------------------------------------------------------------

_PLACEHOLDER = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")
_PLACEHOLDER_ONLY = re.compile(r"\$\{[A-Z_][A-Z0-9_]*\}")
_PROXY_SCHEME = re.compile(r"^(https?|socks5h?)://", re.IGNORECASE)


class ProxyConfigError(Exception):
    """A proxy entry is malformed or refers to an environment variable that is not set."""


class NoHealthyProxyError(Exception):
    """Every proxy in the pool is currently benched."""


def validate_proxy_specs(specs) -> List[str]:
    """
    Config-time check of the `proxies:` list. Each entry is either a single
    ${ENV_VAR} placeholder or a proxy URL (http, https, socks5). A URL may
    carry credentials only as ${ENV_VAR} placeholders, never as literal text.
    """
    if specs is None:
        return []
    if not isinstance(specs, (list, tuple)):
        raise ValueError("proxies must be a list")
    if len(specs) > 100:
        raise ValueError("proxies allows at most 100 entries")
    for index, spec in enumerate(specs, start=1):
        label = f"proxies[{index}]"
        if not isinstance(spec, str) or not spec.strip():
            raise ValueError(f"{label} must be non-blank text")
        if _PLACEHOLDER_ONLY.fullmatch(spec):
            continue
        if not _PROXY_SCHEME.match(spec):
            raise ValueError(
                f"{label} must be ${{ENV_VAR}} or a URL starting with http://, https:// or socks5://"
            )
        match = re.match(r"^[A-Za-z0-9+.-]+://([^/@]*)@", spec)
        if match:
            for part in match.group(1).split(":", 1):
                if part and not _PLACEHOLDER_ONLY.fullmatch(part):
                    raise ValueError(
                        f"{label} has literal credentials. Put the username and password in "
                        "environment variables and write them as ${NAME} placeholders, so "
                        "they never sit in a YAML file."
                    )
    if len(set(specs)) != len(specs):
        raise ValueError("proxies must not repeat an entry")
    return list(specs)


def resolve_proxy_specs(specs: Iterable[str], environ: Optional[Mapping[str, str]] = None) -> List[str]:
    """
    Substitute ${ENV_VAR} placeholders from the environment. Errors name the
    missing variables, never the values.
    """
    env = os.environ if environ is None else environ
    resolved: List[str] = []
    missing: List[str] = []
    for spec in specs:
        absent = [n for n in _PLACEHOLDER.findall(spec) if not env.get(n)]
        if absent:
            missing.extend(absent)
            continue
        value = _PLACEHOLDER.sub(lambda m: env[m.group(1)], spec).strip()
        if not _PROXY_SCHEME.match(value):
            raise ProxyConfigError(
                "A proxy entry does not resolve to a URL starting with http://, https:// or "
                "socks5:// (check the environment variable it uses)"
            )
        resolved.append(value)
    if missing:
        raise ProxyConfigError(
            f"Proxy environment variable(s) not set: {', '.join(sorted(set(missing)))}"
        )
    return resolved


def mask_proxy(proxy: str) -> str:
    """The proxy URL with any credentials replaced by ***, safe to log."""
    match = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*://)([^/@]*@)?(.*)$", proxy)
    if not match:
        return "<proxy>"
    scheme, userinfo, rest = match.groups()
    return f"{scheme}***@{rest}" if userinfo else f"{scheme}{rest}"


def playwright_proxy(proxy: str) -> dict:
    """The proxy as the dict Playwright's new_context(proxy=...) expects."""
    parts = urlsplit(proxy)
    hostport = parts.netloc.rsplit("@", 1)[-1]
    result = {"server": f"{parts.scheme}://{hostport}"}
    if parts.username:
        result["username"] = unquote(parts.username)
    if parts.password:
        result["password"] = unquote(parts.password)
    return result


class ProxyRotator:
    """
    Round-robin over a proxy pool. A proxy that fails `failure_threshold`
    times in a row is benched for `bench_seconds`, then rejoins the pool.
    A success resets its failure count. Thread-safe.

    Every log line uses `mask()`, and `scrub()` removes proxy URLs and
    credentials from any text (such as an error message) before it is logged.
    """

    def __init__(self, proxies: Iterable[str], *, failure_threshold: int = 2,
                 bench_seconds: float = 300.0, clock: Callable[[], float] = time.monotonic):
        unique = list(dict.fromkeys(proxies))
        if not unique:
            raise ProxyConfigError("ProxyRotator needs at least one proxy")
        self._proxies = unique
        self._threshold = failure_threshold
        self._bench_seconds = bench_seconds
        self._clock = clock
        self._failures = {p: 0 for p in unique}
        self._benched_until = {p: 0.0 for p in unique}
        self._cursor = 0
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._proxies)

    def __repr__(self) -> str:
        return f"ProxyRotator({[mask_proxy(p) for p in self._proxies]})"

    @classmethod
    def from_specs(cls, specs: Iterable[str], environ: Optional[Mapping[str, str]] = None, **kwargs):
        return cls(resolve_proxy_specs(specs, environ), **kwargs)

    @staticmethod
    def mask(proxy: str) -> str:
        return mask_proxy(proxy)

    def next(self) -> str:
        """The next healthy proxy. Raises NoHealthyProxyError if all are benched."""
        with self._lock:
            now = self._clock()
            for _ in range(len(self._proxies)):
                proxy = self._proxies[self._cursor]
                self._cursor = (self._cursor + 1) % len(self._proxies)
                benched = self._benched_until[proxy]
                if benched > now:
                    continue
                if benched > 0:        # bench time is over: fresh start
                    self._benched_until[proxy] = 0.0
                    self._failures[proxy] = 0
                return proxy
        raise NoHealthyProxyError("All proxies are benched after repeated failures")

    def report_success(self, proxy: str) -> None:
        with self._lock:
            if proxy in self._failures:
                self._failures[proxy] = 0

    def report_failure(self, proxy: str) -> None:
        with self._lock:
            if proxy not in self._failures:
                return
            self._failures[proxy] += 1
            if self._failures[proxy] >= self._threshold:
                self._benched_until[proxy] = self._clock() + self._bench_seconds
                logger.warning(
                    "Benched proxy %s for %.0fs after %d failures in a row",
                    mask_proxy(proxy), self._bench_seconds, self._failures[proxy],
                )

    def scrub(self, text: object) -> str:
        """Remove proxy URLs and credentials from `text`."""
        cleaned = str(text)
        for proxy in self._proxies:
            cleaned = cleaned.replace(proxy, mask_proxy(proxy))
            parts = urlsplit(proxy)
            for secret in (parts.username, parts.password):
                if secret and len(unquote(secret)) >= 4:
                    cleaned = cleaned.replace(unquote(secret), "***").replace(secret, "***")
        return cleaned

    def status(self) -> List[dict]:
        """Masked health summary, for logs and reports."""
        with self._lock:
            now = self._clock()
            return [
                {"proxy": mask_proxy(p), "failures": self._failures[p],
                 "benched": self._benched_until[p] > now}
                for p in self._proxies
            ]


# --------------------------------------------------------------------------
# Context creation
# --------------------------------------------------------------------------

def create_context(browser, settings: "ResilienceSettings", *,
                   storage_state_path: Optional[str] = None,
                   proxy: Optional[str] = None):
    """
    Open a browser context configured from the resilience settings.
    Returns (context, blocker) so the caller can read the blocker's
    counts for logging.

    Optional extras (omitted = exactly the original behaviour):
      storage_state_path  load saved cookies if that file exists
      proxy               route this context through that proxy URL
    """
    kwargs = {"user_agent": resolve_user_agent(settings)}
    if storage_state_path:
        if Path(storage_state_path).is_file():
            kwargs["storage_state"] = storage_state_path
        else:
            logger.warning(
                "Session file %s does not exist yet; running without a saved login. "
                "Create it with save-session.", storage_state_path,
            )
    if proxy:
        kwargs["proxy"] = playwright_proxy(proxy)

    context = browser.new_context(**kwargs)
    context.set_default_timeout(settings.navigation_timeout_ms)
    context.set_default_navigation_timeout(settings.navigation_timeout_ms)

    blocked = settings.blocked_resource_types if settings.block_resources else ()
    blocker = ResourceBlocker(blocked)
    if settings.block_resources:
        context.route("**/*", blocker)

    return context, blocker


# --------------------------------------------------------------------------
# save-session helper (operator logs in once, in a visible browser)
# --------------------------------------------------------------------------

def capture_session(config_path, *, input_fn: Callable[[str], str] = input,
                    out: Callable[[str], None] = print, playwright_factory=None) -> Path:
    """
    Open the config's login page in a visible browser, wait for the operator
    to sign in to their own authorized account (including any second
    factor), then save the browser state to session.storage_state_path when
    they press Enter. Returns the path written.
    """
    from src.config import load_config   # imported here: config.py imports this module

    config = load_config(config_path)
    if config.session is None:
        raise ValueError(
            f"{config_path} has no session: block, so there is nowhere to save a login. "
            "Add session.storage_state_path first."
        )
    state_path = Path(config.session.storage_state_path)
    login_url = config.session.login_url or config.base_url
    prepare_sessions_dir(state_path)

    if playwright_factory is None:
        from playwright.sync_api import sync_playwright as playwright_factory

    with playwright_factory() as p:
        browser = p.chromium.launch(headless=False)
        try:
            context = browser.new_context(user_agent=DEFAULT_USER_AGENT)
            page = context.new_page()
            page.goto(login_url)
            out(f"Opened {login_url}")
            out("Log in to your authorized account in the browser window (finish any 2FA).")
            input_fn("When you are fully logged in, press Enter here to save the session... ")
            context.storage_state(path=str(state_path))
        finally:
            browser.close()

    try:
        os.chmod(state_path, 0o600)    # cookies are credentials: owner-only
    except OSError:
        pass
    out(f"Session saved to {state_path}. Keep it private; it is excluded from Git.")
    return state_path


def main(argv=None) -> int:
    """`python -m src.browser save-session CONFIG`"""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m src.browser")
    sub = parser.add_subparsers(dest="command", required=True)
    save = sub.add_parser("save-session", help="log in once and save the session for later runs")
    save.add_argument("config", help="path to the site's YAML config")
    args = parser.parse_args(argv)
    try:
        capture_session(args.config)
    except (ValueError, FileNotFoundError) as exc:
        print(f"error: {exc}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())