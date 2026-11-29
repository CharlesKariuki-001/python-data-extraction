"""
Notifier: actually deliver an alert to a webhook, safely.

alerts.py builds the message. This file sends it. Sending is where real
life gets messy, so the rules are strict:

  1. The webhook URL is a SECRET. It comes from an environment variable,
     must be https (plain http only for your own computer, for testing),
     and is NEVER printed, logged or put in an error message.
  2. Every network call has a timeout. A hung chat server cannot hang the robot.
  3. Temporary trouble (timeouts, dropped connections, HTTP 5xx, HTTP 429)
     is retried with growing waits. Permanent trouble (HTTP 404, 401, 403,
     a bad certificate, a redirect) is NOT retried: asking again will not help.
  4. Redirects are refused. A redirect could forward the message somewhere else.
  5. Generic webhooks can be SIGNED (HMAC-SHA256) so the receiver can prove the
     message really came from this robot and was not altered or replayed.
  6. A failed delivery NEVER loses the alert. The notebook has already
     recorded this run, so the same change will not be reported again.
     Failed alerts are therefore saved in an "outbox" folder and re-sent on
     the next run, oldest first.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import logging
import os
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from src.exporters import slugify
from src.retry import compute_delay

logger = logging.getLogger(__name__)

LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
MAX_PAYLOAD_BYTES = 200_000
MAX_RESPONSE_BYTES = 1_000
MAX_RESEND_PER_RUN = 5
MIN_SECRET_LENGTH = 16
USER_AGENT = "python-data-extraction-monitor/1.0"

SIGNATURE_HEADER = "X-Monitor-Signature"
TIMESTAMP_HEADER = "X-Monitor-Timestamp"


class NotifyError(Exception):
    """A configuration problem. The message never contains the webhook URL."""


@dataclass(frozen=True)
class SendResult:
    sent: bool
    attempts: int
    status: Optional[int] = None
    error: str = ""


# ------------------------------------------------------------ the secrets

def check_url(url: str) -> str:
    """
    Accept only a URL that is safe to post a message to. Error messages
    describe the problem without repeating the URL (it is a secret).
    """
    url = (url or "").strip()
    if not url:
        raise NotifyError("the webhook URL is empty")
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise NotifyError("the webhook URL contains spaces or control characters")
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        parts.port                                  # raises ValueError if the port is not a number
    except ValueError:
        raise NotifyError("the webhook URL is not a valid web address") from None
    if not host:
        raise NotifyError("the webhook URL has no host name")
    if parts.username or parts.password:
        raise NotifyError("the webhook URL must not contain a user name or password")
    if parts.scheme == "https":
        return url
    if parts.scheme == "http" and host in LOOPBACK_HOSTS:
        return url                                  # your own computer: nothing crosses a network
    raise NotifyError("the webhook URL must start with https:// "
                      "(plain http is only allowed for localhost)")


def load_webhook_url(env_name: str, environ=None) -> str:
    environ = os.environ if environ is None else environ
    value = environ.get(env_name, "")
    if not value.strip():
        raise NotifyError(
            f"environment variable {env_name} is not set. Put the webhook URL there, "
            f"for example: export {env_name}='https://...' (never in the YAML file)."
        )
    try:
        return check_url(value)
    except NotifyError as e:
        raise NotifyError(f"environment variable {env_name}: {e}") from None


def load_signing_secret(env_name: str, environ=None) -> Optional[str]:
    """None when no signing is configured."""
    if not env_name:
        return None
    environ = os.environ if environ is None else environ
    value = environ.get(env_name, "")
    if not value:
        raise NotifyError(f"environment variable {env_name} is not set (it holds the signing secret)")
    if len(value) < MIN_SECRET_LENGTH:
        raise NotifyError(f"environment variable {env_name} is too short to be a safe signing "
                          f"secret (use at least {MIN_SECRET_LENGTH} characters)")
    return value


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """HMAC-SHA256 over "<timestamp>.<body>". The timestamp lets receivers reject replays."""
    message = timestamp.encode("ascii") + b"." + body
    return "sha256=" + hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


# ---------------------------------------------------------- one attempt

class _Transient(Exception):
    """Worth trying again."""

    def __init__(self, message: str, status: Optional[int] = None, retry_after: Optional[float] = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class _Permanent(Exception):
    """Trying again will not help."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None                                 # makes urllib raise HTTPError for the 3xx


def _snippet(raw: bytes, url: str) -> str:
    text = " ".join(raw[:MAX_RESPONSE_BYTES].decode("utf-8", "replace").split())
    text = text.replace(url, "<webhook>")
    return text[:120]


def _retry_after_seconds(headers) -> Optional[float]:
    value = headers.get("Retry-After") if headers else None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if seconds >= 0 else None


def _attempt(opener, request, timeout: float, url: str) -> int:
    """One POST. Returns the HTTP status, or raises _Transient / _Permanent."""
    try:
        with opener.open(request, timeout=timeout) as response:
            response.read(MAX_RESPONSE_BYTES)
            return response.status
    except urllib.error.HTTPError as e:
        status = e.code
        detail = _snippet(e.read(MAX_RESPONSE_BYTES) if e.fp else b"", url)
        suffix = f": {detail}" if detail else ""
        if status == 429:
            raise _Transient(f"the service said it is busy (HTTP 429){suffix}", status,
                             _retry_after_seconds(e.headers)) from None
        if status == 408 or 500 <= status < 600:
            raise _Transient(f"the service had a problem (HTTP {status}){suffix}", status) from None
        if 300 <= status < 400:
            raise _Permanent(f"the webhook redirected us (HTTP {status}); redirects are refused "
                             "because they could send the message somewhere else", status) from None
        raise _Permanent(f"the webhook rejected the message (HTTP {status}){suffix}. "
                         "The URL may be wrong or revoked.", status) from None
    except urllib.error.URLError as e:
        reason = e.reason
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise _Permanent("the server's security certificate could not be verified") from None
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise _Transient(f"no answer within {timeout:g} seconds") from None
        raise _Transient(f"could not connect ({type(reason).__name__})") from None
    except (socket.timeout, TimeoutError):
        raise _Transient(f"no answer within {timeout:g} seconds") from None
    except (OSError, http.client.HTTPException) as e:
        raise _Transient(f"connection problem ({type(e).__name__})") from None


# ----------------------------------------------------------- send + retry

def send_webhook(url: str, payload: dict, secret: Optional[str] = None, timeout: float = 10.0,
                 max_attempts: int = 3, base_delay: float = 1.0, max_delay: float = 30.0,
                 sleep=time.sleep, opener=None) -> SendResult:
    """
    POST the payload as JSON. Never raises for delivery trouble: the answer
    is a SendResult, so the caller can decide what to do. The URL never
    appears in the result, in logs, or in errors.
    """
    check_url(url)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(body) > MAX_PAYLOAD_BYTES:
        return SendResult(False, 0, None, f"the message is too large ({len(body)} bytes)")

    headers = {"Content-Type": "application/json; charset=utf-8", "User-Agent": USER_AGENT}
    if secret:
        timestamp = str(int(time.time()))
        headers[TIMESTAMP_HEADER] = timestamp
        headers[SIGNATURE_HEADER] = sign(secret, timestamp, body)

    opener = opener or urllib.request.build_opener(_NoRedirects)
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")

    last_error, last_status = "", None
    for attempt in range(1, max_attempts + 1):
        try:
            status = _attempt(opener, request, timeout, url)
            return SendResult(True, attempt, status)
        except _Permanent as e:
            return SendResult(False, attempt, e.status, str(e))
        except _Transient as e:
            last_error, last_status = str(e), e.status
            if attempt == max_attempts:
                break
            delay = compute_delay(attempt, base_delay, max_delay)
            if e.retry_after is not None:
                if e.retry_after > max_delay:
                    return SendResult(False, attempt, e.status,
                                      f"{last_error}; it asked us to wait {e.retry_after:g}s, too long")
                delay = max(delay, e.retry_after)
            logger.warning("Alert attempt %d/%d failed (%s). Retrying in %.1fs",
                           attempt, max_attempts, last_error, delay)
            sleep(delay)
    return SendResult(False, max_attempts, last_status, last_error)


# -------------------------------------------------------------- the outbox

class Outbox:
    """
    A folder of alerts that could not be delivered. Each is one small JSON
    file holding the message (never the URL). Oldest are re-sent first.
    """

    def __init__(self, directory):
        self.directory = Path(directory)

    def _prefix(self, site: str) -> str:
        return f"{slugify(site)}__run"

    def save(self, site: str, run_id: int, payload: dict) -> Path:
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{self._prefix(site)}{int(run_id):06d}.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"site": site, "run_id": run_id, "payload": payload},
                                        ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)
        return path

    def pending(self, site: str) -> list:
        if not self.directory.is_dir():
            return []
        return sorted(self.directory.glob(f"{self._prefix(site)}*.json"))

    def load(self, path: Path) -> Optional[dict]:
        """The saved payload, or None if the file is damaged (it is set aside, not deleted)."""
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            payload = data["payload"]
            if not isinstance(payload, dict):
                raise ValueError("payload is not an object")
            return payload
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning("Ignoring a damaged outbox file: %s", Path(path).name)
            try:
                os.replace(path, Path(path).with_suffix(".damaged"))
            except OSError:
                pass
            return None

    def remove(self, path: Path) -> None:
        Path(path).unlink(missing_ok=True)


# --------------------------------------------------------------- delivery

@dataclass
class DeliveryReport:
    sent: bool = False                  # the new alert went out
    resent: int = 0                     # older alerts that went out this time
    saved: Optional[Path] = None        # the new alert, kept in the outbox for the next run
    error: str = ""
    attempts: int = 0
    still_pending: int = 0

    @property
    def failed(self) -> bool:
        return bool(self.error)


def deliver(url: str, site: str, run_id: int, payload: Optional[dict], outbox: Outbox,
            secret: Optional[str] = None, timeout: float = 10.0, max_attempts: int = 3,
            base_delay: float = 1.0, sleep=time.sleep) -> DeliveryReport:
    """
    1. Re-send alerts that failed on earlier runs (oldest first, a few per run).
       If the webhook is still down, stop: do not hammer it.
    2. Send this run's alert, if there is one.
    3. If anything could not be sent, keep it in the outbox for next time.
    """
    report = DeliveryReport()

    def send(body: dict) -> SendResult:
        return send_webhook(url, body, secret=secret, timeout=timeout,
                            max_attempts=max_attempts, base_delay=base_delay, sleep=sleep)

    webhook_down = False

    waiting = outbox.pending(site)
    for path in waiting[:MAX_RESEND_PER_RUN]:
        old = outbox.load(path)
        if old is None:
            continue
        result = send(old)
        report.attempts += result.attempts
        if not result.sent:
            report.error, webhook_down = result.error, True
            break
        outbox.remove(path)
        report.resent += 1

    if payload is not None:
        if webhook_down:
            result = SendResult(False, 0, None, report.error)
        else:
            result = send(payload)
            report.attempts += result.attempts
        if result.sent:
            report.sent = True
        else:
            report.error = result.error or report.error
            try:
                report.saved = outbox.save(site, run_id, payload)
            except OSError as e:
                report.error += f" (and the alert could not be saved for later: {e.strerror or e})"

    report.still_pending = len(outbox.pending(site))
    return report