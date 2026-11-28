"""
Config loader: turns a YAML file describing ONE client site into a
validated ExtractorConfig the engine can run.

This is what makes onboarding a new client site a two-minute job
instead of a new script: write a YAML file, do not touch any code.
Pydantic validates it up front, so a bad config fails loudly at
startup with a clear message instead of crashing mid-scrape.
"""
from __future__ import annotations

from pathlib import Path
from typing import List, Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.extractor import ExtractorConfig, ResilienceSettings
from src.tracking import TrackingSettings

# Only resource types that are safe to skip. Blocking "script", "xhr" or
# "fetch" would break JavaScript-rendered sites, so we refuse those.
BLOCKABLE_RESOURCE_TYPES = {"image", "media", "font", "stylesheet"}


class ResilienceModel(BaseModel):
    """The optional `resilience:` block in a site's YAML config."""
    # forbid = a typo like `max_attemps` is an error, not silently ignored
    model_config = ConfigDict(extra="forbid")

    max_attempts: int = Field(default=3, ge=1, le=10)
    retry_base_delay: float = Field(default=1.0, ge=0, le=60)
    navigation_timeout_ms: int = Field(default=30000, ge=1000, le=120000)
    page_delay_seconds: float = Field(default=1.0, ge=0, le=60)
    block_resources: bool = True
    blocked_resource_types: List[str] = ["image", "font", "media"]
    user_agent: Optional[str] = None
    on_page_failure: Literal["skip", "abort"] = "skip"

    @field_validator("blocked_resource_types")
    @classmethod
    def only_safe_types(cls, v: list) -> list:
        bad = [t for t in v if t not in BLOCKABLE_RESOURCE_TYPES]
        if bad:
            raise ValueError(
                f"Cannot block {bad}. Allowed: {sorted(BLOCKABLE_RESOURCE_TYPES)}. "
                "Blocking scripts or data requests would break JavaScript sites."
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
        return v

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
        )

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