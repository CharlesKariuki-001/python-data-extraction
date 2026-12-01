"""
Config loader: turns a YAML file describing ONE client site into a
validated ExtractorConfig the engine can run.

This is what makes onboarding a new client site a two-minute job
instead of a new script: write a YAML file, do not touch any code.
Pydantic validates it up front, so a bad config fails loudly at
startup with a clear message instead of crashing mid-scrape.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from src.exporters import EXPORT_FORMATS, ExportSettings
from src.actions_and_xhr import XHRSettings, validate_actions
from src.browser import SessionSettings, validate_proxy_specs, validate_storage_state_path
from src.extractor import ExtractorConfig, HttpFastSettings, ResilienceSettings
from src.tracking import TrackingSettings
from src.alerts import ALERT_FORMATS, ALERT_TRIGGERS, AlertSettings
from src.healer import HealingSettings, validate_selector_spec

# Only resource types that are safe to skip. Blocking "script", "xhr" or
# "fetch" would break JavaScript-rendered sites, so we refuse those.
BLOCKABLE_RESOURCE_TYPES = {"image", "media", "font", "stylesheet"}


class ResilienceModel(BaseModel):
    """Schema and validation rules for the optional `resilience:` block."""
    model_config = ConfigDict(extra="forbid")

    max_attempts: int = Field(default=3, ge=1, le=10)
    retry_base_delay: float = Field(default=1.0, ge=0.0, le=60.0)
    navigation_timeout_ms: int = Field(default=30000, ge=1000, le=120000)
    page_delay_seconds: float = Field(default=1.0, ge=0.0, le=60.0)
    block_resources: bool = True
    blocked_resource_types: List[str] = Field(default=["image", "font", "media"])
    user_agent: str = "PythonDataExtraction/1.0 (+https://github.com)"
    on_page_failure: Literal["skip", "abort"] = "skip"

    @field_validator("blocked_resource_types")
    @classmethod
    def only_safe_resource_types(cls, v: list) -> list:
        bad = [t for t in v if t not in BLOCKABLE_RESOURCE_TYPES]
        if bad:
            raise ValueError(
                f"Cannot block resource type(s) {bad}. "
                f"Allowed: {sorted(BLOCKABLE_RESOURCE_TYPES)}"
            )
        return v

    def to_settings(self) -> ResilienceSettings:
        return ResilienceSettings(
            max_attempts=self.max_attempts,
            retry_base_delay=self.retry_base_delay,
            navigation_timeout_ms=self.navigation_timeout_ms,
            page_delay_seconds=self.page_delay_seconds,
            block_resources=self.block_resources,
            blocked_resource_types=tuple(self.blocked_resource_types),
            user_agent=self.user_agent,
            on_page_failure=self.on_page_failure,
        )


class ExportModel(BaseModel):
    """
    The optional `export:` block. Having this block makes every run write
    files a client can open (CSV, JSON). Leave it out for no export files.
    """
    model_config = ConfigDict(extra="forbid")

    directory: str = Field(default="exports", min_length=1)
    formats: List[str] = Field(default=["csv"], min_length=1)
    keep_history: bool = False       # True = one set of files per run, never overwritten

    @field_validator("directory")
    @classmethod
    def directory_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("export.directory cannot be blank")
        return v

    @field_validator("formats")
    @classmethod
    def only_supported_formats(cls, v: list) -> list:
        bad = [f for f in v if f not in EXPORT_FORMATS]
        if bad:
            raise ValueError(f"Unknown export format(s) {bad}. Supported: {list(EXPORT_FORMATS)}")
        if len(set(v)) != len(v):
            raise ValueError(f"export.formats must not repeat (got {v})")
        return v

    def to_settings(self) -> ExportSettings:
        return ExportSettings(
            directory=self.directory,
            formats=tuple(self.formats),
            keep_history=self.keep_history,
        )


class AlertsModel(BaseModel):
    """
    The optional `alerts:` block: tell the client when something happens.
    The webhook URL is a SECRET, so it is never written here. This block
    only names the environment variable that holds it.
    """
    model_config = ConfigDict(extra="forbid")

    format: str = "generic"
    url_env: str
    notify_on: List[str] = ["changes", "problems"]
    max_items: int = Field(default=10, ge=1, le=50)
    secret_env: Optional[str] = None
    timeout_seconds: float = Field(default=10.0, ge=1, le=60)
    max_attempts: int = Field(default=3, ge=1, le=6)
    heartbeat_days: Optional[int] = Field(default=None, ge=1, le=365)

    @field_validator("format")
    @classmethod
    def supported_format(cls, v: str) -> str:
        if v not in ALERT_FORMATS:
            raise ValueError(f"Unknown alert format {v!r}. Supported: {list(ALERT_FORMATS)}")
        return v

    @field_validator("url_env")
    @classmethod
    def name_not_url(cls, v: str) -> str:
        if "://" in v or v.lower().startswith("http"):
            raise ValueError(
                "alerts.url_env must be the NAME of an environment variable "
                "(like SHOP_ALERT_WEBHOOK), not the webhook URL itself. A URL written in "
                "a YAML file can end up on GitHub, and anyone who has it can post to your "
                "client's channel."
            )
        if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", v):
            raise ValueError(
                f"alerts.url_env {v!r} is not an environment variable name. Use capital "
                "letters, digits and underscores, for example SHOP_ALERT_WEBHOOK."
            )
        return v

    @field_validator("secret_env")
    @classmethod
    def secret_name_not_secret(cls, v):
        if v is not None and not re.fullmatch(r"[A-Z_][A-Z0-9_]*", v):
            raise ValueError(
                f"alerts.secret_env {v!r} is not an environment variable name. Write only "
                "the NAME (for example SHOP_ALERT_SECRET); the secret itself belongs in the "
                "environment, never in this file."
            )
        return v

    @model_validator(mode="after")
    def signing_only_for_generic(self):
        if self.secret_env is not None and self.format != "generic":
            raise ValueError(
                "alerts.secret_env only works with format: generic. Slack and Discord "
                "webhook URLs are themselves the secret and do not check signatures."
            )
        return self

    @field_validator("notify_on")
    @classmethod
    def valid_triggers(cls, v: list) -> list:
        if not v:
            raise ValueError("alerts.notify_on cannot be empty")
        bad = [t for t in v if t not in ALERT_TRIGGERS]
        if bad:
            raise ValueError(f"Unknown notify_on value(s) {bad}. Supported: {list(ALERT_TRIGGERS)}")
        if len(set(v)) != len(v):
            raise ValueError(f"alerts.notify_on must not repeat (got {v})")
        return v


class TrackingModel(BaseModel):
    """
    The optional `tracking:` block. Having this block switches change
    detection on; leaving it out keeps the tool a plain one-off scraper.
    """
    model_config = ConfigDict(extra="forbid")

    key_fields: List[str] = Field(min_length=1)
    watch_fields: Optional[List[str]] = None     # None = every non-key field
    price_fields: List[str] = []
    min_price_change_percent: float = Field(default=0.0, ge=0, le=100)
    database: str = Field(default="data/monitor.db", min_length=1)
    max_removed_percent: float = Field(default=50.0, ge=0, le=100)

    @field_validator("key_fields", "watch_fields", "price_fields")
    @classmethod
    def no_blank_or_duplicate_names(cls, v):
        if v is None:
            return v
        if any(not name.strip() for name in v):
            raise ValueError("field names cannot be blank")
        if len(set(v)) != len(v):
            raise ValueError(f"field names must not repeat (got {v})")
        return v


class HealingModel(BaseModel):
    """
    The optional `healing:` block. Having this block turns on block-page
    detection (set detect_blocks: false to opt out) and, when jsonld_fields
    is given, reading embedded JSON-LD product data if the CSS selectors
    find nothing usable. Fallback selector lists need no block at all.
    """
    model_config = ConfigDict(extra="forbid")

    detect_blocks: bool = True
    jsonld_fields: Dict[str, str] = Field(default_factory=dict)

    @field_validator("jsonld_fields")
    @classmethod
    def no_blank_paths(cls, v: dict) -> dict:
        blank = [k for k, p in v.items() if not k.strip() or not p.strip()]
        if blank:
            raise ValueError(f"healing.jsonld_fields has blank name or path for {blank}")
        return v

    def to_settings(self) -> HealingSettings:
        return HealingSettings(
            detect_blocks=self.detect_blocks,
            jsonld_fields=dict(self.jsonld_fields),
        )


class XHRCaptureModel(BaseModel):
    """
    The optional `xhr_capture:` block: read the JSON the page itself loads
    in the background (its own API calls) instead of the rendered HTML.
    `url_pattern` is a substring or regex for the API URL, `items_path` is a
    dot path to the list of items ("" = the payload is the list), and
    `field_map` maps each output field to a dot path inside one item.
    """
    model_config = ConfigDict(extra="forbid")

    url_pattern: str = Field(min_length=1)
    items_path: str = ""
    field_map: Dict[str, str] = Field(min_length=1)

    @field_validator("url_pattern")
    @classmethod
    def pattern_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("xhr_capture.url_pattern cannot be blank")
        return v

    @field_validator("items_path")
    @classmethod
    def clean_items_path(cls, v: str) -> str:
        v = v.strip()
        if v.startswith(".") or v.endswith(".") or ".." in v:
            raise ValueError(f"xhr_capture.items_path {v!r} is not a valid dot path")
        return v

    @field_validator("field_map")
    @classmethod
    def no_blank_names_or_paths(cls, v: dict) -> dict:
        blank = [k for k, p in v.items() if not k.strip() or not p.strip()]
        if blank:
            raise ValueError(f"xhr_capture.field_map has a blank name or path for {blank}")
        return v

    def to_settings(self) -> XHRSettings:
        return XHRSettings(
            url_pattern=self.url_pattern,
            field_map=dict(self.field_map),
            items_path=self.items_path,
        )


class SessionModel(BaseModel):
    """
    The optional `session:` block: reuse a login the CLIENT authorized.
    The saved browser state is a credential, so it must live in the local
    `sessions/` folder (which is kept out of Git). Create it once with
    `save-session`. If `logged_in_selector` is given and that element is
    missing after a page loads, the session has expired: the run stops
    and holds back removals until the operator refreshes it.
    """
    model_config = ConfigDict(extra="forbid")

    storage_state_path: str
    logged_in_selector: Optional[str] = None
    login_url: Optional[str] = None

    @field_validator("storage_state_path")
    @classmethod
    def safe_state_path(cls, v: str) -> str:
        return validate_storage_state_path(v)

    @field_validator("logged_in_selector")
    @classmethod
    def selector_not_blank(cls, v):
        if v is not None and not v.strip():
            raise ValueError("session.logged_in_selector cannot be blank")
        return v

    @field_validator("login_url")
    @classmethod
    def login_url_must_be_http(cls, v):
        if v is not None and not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError(f"session.login_url must start with http:// or https:// (got: {v!r})")
        return v

    def to_settings(self) -> SessionSettings:
        return SessionSettings(
            storage_state_path=self.storage_state_path,
            logged_in_selector=self.logged_in_selector,
            login_url=self.login_url,
        )


class HttpFastModel(BaseModel):
    """
    The optional `http_fast:` block (only with `mode: http_fast`). With a
    `page_url_template` containing {page}, pages are fetched in small
    concurrent batches; without one, the next_selector link is followed
    one page at a time.
    """
    model_config = ConfigDict(extra="forbid")

    max_concurrency: int = Field(default=5, ge=1, le=50)
    min_interval_seconds: float = Field(default=0.25, ge=0.0, le=60.0)
    page_url_template: Optional[str] = None
    first_page: int = Field(default=1, ge=0, le=1_000_000)
    parser: Literal["auto", "bs4", "selectolax"] = "auto"

    @field_validator("page_url_template")
    @classmethod
    def template_has_page_marker(cls, v):
        if v is None:
            return v
        if "{page}" not in v:
            raise ValueError("http_fast.page_url_template must contain {page}")
        if not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("http_fast.page_url_template must start with http:// or https://")
        return v

    def to_settings(self) -> HttpFastSettings:
        return HttpFastSettings(
            max_concurrency=self.max_concurrency,
            min_interval_seconds=self.min_interval_seconds,
            page_url_template=self.page_url_template,
            first_page=self.first_page,
            parser=self.parser,
        )


class SiteConfigModel(BaseModel):
    """Schema and validation rules for a site's YAML config."""
    # forbid = an unknown or misspelled key is an error, never silently ignored
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1)
    base_url: str
    item_selector: str = Field(..., min_length=1)
    field_selectors: dict
    next_selector: Optional[str] = None
    max_pages: int = Field(default=5, ge=1, le=100)
    wait_selector: Optional[str] = None
    # Fields that MUST have a value, or the item is dropped. Leave it out and
    # every field is required. List fewer to make the rest optional.
    required_fields: Optional[List[str]] = Field(default=None, min_length=1)
    resilience: ResilienceModel = Field(default_factory=ResilienceModel)
    tracking: Optional[TrackingModel] = None
    export: Optional[ExportModel] = None
    alerts: Optional[AlertsModel] = None
    healing: Optional[HealingModel] = None
    # Module 2 (all optional; leaving them out changes nothing)
    mode: Literal["browser", "http_fast"] = "browser"
    pre_extract_actions: List[dict] = []
    xhr_capture: Optional[XHRCaptureModel] = None
    session: Optional[SessionModel] = None
    proxies: List[str] = []
    http_fast: Optional[HttpFastModel] = None

    @field_validator("base_url")
    @classmethod
    def base_url_must_be_http(cls, v: str) -> str:
        if not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError(f"base_url must start with http:// or https:// (got: {v!r})")
        return v

    @field_validator("field_selectors")
    @classmethod
    def must_have_at_least_one_field(cls, v: dict) -> dict:
        if not v:
            raise ValueError("field_selectors cannot be empty - need at least one field to extract")
        # A value is one selector string (unchanged) or an ordered fallback list.
        for name, spec in v.items():
            validate_selector_spec(name, spec)
        return v

    @field_validator("pre_extract_actions")
    @classmethod
    def valid_pre_extract_actions(cls, v: list) -> list:
        return validate_actions(v)

    @field_validator("proxies")
    @classmethod
    def valid_proxies(cls, v: list) -> list:
        return validate_proxy_specs(v)

    @model_validator(mode="after")
    def deep_extraction_settings_must_fit(self):
        if self.xhr_capture is not None:
            fields = self.xhr_capture.field_map
            unknown = [n for n in fields if n not in self.field_selectors]
            if unknown:
                raise ValueError(
                    f"xhr_capture.field_map refers to unknown field(s) {unknown}. "
                    f"Fields defined in field_selectors: {sorted(self.field_selectors)}"
                )
            required = (
                self.required_fields if self.required_fields is not None
                else list(self.field_selectors)
            )
            missing = [n for n in required if n not in fields]
            if missing:
                raise ValueError(
                    f"xhr_capture.field_map must cover every required field, but {missing} "
                    "are missing, so those records would be dropped. Add them, or list only "
                    "the fields you need in required_fields."
                )

        if self.mode == "http_fast":
            if self.pre_extract_actions:
                raise ValueError(
                    "pre_extract_actions needs a browser; remove it or use mode: browser."
                )
            if self.wait_selector:
                raise ValueError("wait_selector needs a browser; remove it or use mode: browser.")
        elif self.http_fast is not None:
            raise ValueError("The http_fast: block only applies when mode: http_fast.")

        if self.http_fast is not None and self.http_fast.page_url_template is not None:
            if self.next_selector:
                raise ValueError(
                    "Use either http_fast.page_url_template or next_selector for pagination, not both."
                )
        return self

    @model_validator(mode="after")
    def alerts_need_tracking(self):
        if self.alerts is not None and self.tracking is None:
            raise ValueError(
                "alerts needs a tracking: block. Alerts are about what changed, and "
                "without tracking the tool has nothing to compare."
            )
        return self

    @model_validator(mode="after")
    def required_fields_must_be_real_fields(self):
        if self.required_fields is None:
            return self
        unknown = [n for n in self.required_fields if n not in self.field_selectors]
        if unknown:
            raise ValueError(
                f"required_fields refers to unknown field(s) {unknown}. "
                f"Fields defined in field_selectors: {sorted(self.field_selectors)}"
            )
        if self.tracking is not None:
            missing = [n for n in self.tracking.key_fields if n not in self.required_fields]
            if missing:
                raise ValueError(
                    f"tracking.key_fields {missing} must also be in required_fields: "
                    "an item without its key cannot be recognised next run."
                )
        return self

    @model_validator(mode="after")
    def healing_must_match_the_extracted_fields(self):
        h = self.healing
        if h is None or not h.jsonld_fields:
            return self
        unknown = [n for n in h.jsonld_fields if n not in self.field_selectors]
        if unknown:
            raise ValueError(
                f"healing.jsonld_fields refers to unknown field(s) {unknown}. "
                f"Fields defined in field_selectors: {sorted(self.field_selectors)}"
            )
        required = (
            self.required_fields if self.required_fields is not None
            else list(self.field_selectors)
        )
        missing = [n for n in required if n not in h.jsonld_fields]
        if missing:
            raise ValueError(
                f"healing.jsonld_fields must cover every required field, but {missing} "
                "are missing, so every JSON-LD record would be dropped. Add them, or "
                "list only the fields you need in required_fields."
            )
        return self

    @model_validator(mode="after")
    def tracking_must_match_the_extracted_fields(self):
        """
        Tracking refers to fields by name, and those names must be fields
        this config actually extracts. This check spans two blocks, so it
        runs after both are read.
        """
        t = self.tracking
        if t is None:
            return self

        available = set(self.field_selectors)

        def must_exist(setting: str, names) -> None:
            unknown = [n for n in names if n not in available]
            if unknown:
                raise ValueError(
                    f"tracking.{setting} refers to unknown field(s) {unknown}. "
                    f"Fields defined in field_selectors: {sorted(available)}"
                )

        must_exist("key_fields", t.key_fields)
        if t.watch_fields is not None:
            must_exist("watch_fields", t.watch_fields)
        must_exist("price_fields", t.price_fields)

        overlap = [n for n in t.key_fields if n in (t.watch_fields or [])]
        if overlap:
            raise ValueError(
                f"{overlap} are key fields, so they cannot also be watched. "
                "If a key changes, the robot sees a different item, not a change."
            )

        not_watched = [n for n in t.price_fields if n not in self._watch_fields()]
        if not_watched:
            raise ValueError(
                f"tracking.price_fields {not_watched} must be watched fields "
                "(and cannot be key fields)."
            )
        return self

    def _watch_fields(self) -> List[str]:
        """The fields whose changes are reported (default: all non-key fields)."""
        if self.tracking.watch_fields is not None:
            return list(self.tracking.watch_fields)
        return [f for f in self.field_selectors if f not in self.tracking.key_fields]

    def to_extractor_config(self) -> ExtractorConfig:
        return ExtractorConfig(
            name=self.name,
            base_url=self.base_url,
            item_selector=self.item_selector,
            field_selectors=self.field_selectors,
            next_selector=self.next_selector,
            max_pages=self.max_pages,
            wait_selector=self.wait_selector,
            resilience=self.resilience.to_settings(),
            required_fields=(
                tuple(self.required_fields) if self.required_fields is not None else None
            ),
            healing=self.to_healing_settings(),
            mode=self.mode,
            pre_extract_actions=tuple(self.pre_extract_actions),
            xhr_capture=self.xhr_capture.to_settings() if self.xhr_capture else None,
            session=self.session.to_settings() if self.session else None,
            proxies=tuple(self.proxies),
            http_fast=self.http_fast.to_settings() if self.http_fast else HttpFastSettings(),
        )

    def to_healing_settings(self) -> HealingSettings:
        """All-off defaults when the config has no healing block."""
        if self.healing is None:
            return HealingSettings()
        return self.healing.to_settings()

    def to_tracking_settings(self) -> Optional[TrackingSettings]:
        """None when the config has no tracking block (plain scrape)."""
        t = self.tracking
        if t is None:
            return None
        return TrackingSettings(
            site=self.name,
            key_fields=tuple(t.key_fields),
            watch_fields=tuple(self._watch_fields()),
            price_fields=tuple(t.price_fields),
            min_price_change_percent=t.min_price_change_percent,
            database=t.database,
            max_removed_percent=t.max_removed_percent,
        )

    def to_export_settings(self) -> Optional[ExportSettings]:
        """None when the config has no export block (no export files)."""
        e = self.export
        if e is None:
            return None
        return ExportSettings(
            directory=e.directory,
            formats=tuple(e.formats),
            keep_history=e.keep_history,
        )

    def to_alert_settings(self) -> Optional[AlertSettings]:
        """None when the config has no alerts block (no alerts)."""
        a = self.alerts
        if a is None:
            return None
        return AlertSettings(
            format=a.format,
            url_env=a.url_env,
            notify_on=tuple(a.notify_on),
            max_items=a.max_items,
            secret_env=a.secret_env or "",
            timeout_seconds=a.timeout_seconds,
            max_attempts=a.max_attempts,
            heartbeat_days=a.heartbeat_days,
        )


def load_config(path) -> SiteConfigModel:
    """
    Load and validate a YAML config file. Raises FileNotFoundError if
    the file is missing, ValueError if it is empty, and Pydantic's
    ValidationError if required fields are missing or the wrong type.
    """
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)

    if raw is None:
        raise ValueError(f"Config file is empty: {path}")

    return SiteConfigModel(**raw)