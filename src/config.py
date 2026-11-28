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
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.extractor import ExtractorConfig, ResilienceSettings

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
    resilience: ResilienceModel = Field(default_factory=ResilienceModel)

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