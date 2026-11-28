import pytest
from pydantic import ValidationError

from src.config import load_config


def write_yaml(tmp_path, content):
    p = tmp_path / "config.yaml"
    p.write_text(content)
    return p


def test_load_valid_config(tmp_path):
    path = write_yaml(tmp_path, """
name: demo
base_url: "https://quotes.toscrape.com/js/"
item_selector: ".quote"
field_selectors:
  text: ".text"
  author: ".author"
next_selector: "li.next a"
max_pages: 3
""")
    config = load_config(path)
    assert config.name == "demo"
    assert config.max_pages == 3
    extractor_config = config.to_extractor_config()
    assert extractor_config.base_url == "https://quotes.toscrape.com/js/"


def test_missing_file_raises():
    with pytest.raises(FileNotFoundError):
        load_config("does/not/exist.yaml")


def test_empty_file_raises(tmp_path):
    path = write_yaml(tmp_path, "")
    with pytest.raises(ValueError):
        load_config(path)


def test_invalid_url_rejected(tmp_path):
    path = write_yaml(tmp_path, """
name: demo
base_url: "not-a-url"
item_selector: ".quote"
field_selectors:
  text: ".text"
""")
    with pytest.raises(ValidationError):
        load_config(path)


def test_empty_field_selectors_rejected(tmp_path):
    path = write_yaml(tmp_path, """
name: demo
base_url: "https://example.com"
item_selector: ".quote"
field_selectors: {}
""")
    with pytest.raises(ValidationError):
        load_config(path)


def test_max_pages_out_of_range_rejected(tmp_path):
    path = write_yaml(tmp_path, """
name: demo
base_url: "https://example.com"
item_selector: ".quote"
field_selectors:
  text: ".text"
max_pages: 500
""")
    with pytest.raises(ValidationError):
        load_config(path)
        
# ---------- Phase 2, step 2: resilience settings ----------

BASE_YAML = """
name: demo
base_url: "https://example.com"
item_selector: ".item"
field_selectors:
  title: ".t"
"""


def test_resilience_defaults_when_block_missing(tmp_path):
    config = load_config(write_yaml(tmp_path, BASE_YAML))
    r = config.to_extractor_config().resilience
    assert r.max_attempts == 3
    assert r.navigation_timeout_ms == 30000
    assert r.block_resources is True
    assert r.on_page_failure == "skip"
    assert r.blocked_resource_types == ("image", "font", "media")


def test_resilience_custom_values_flow_through(tmp_path):
    yaml_text = BASE_YAML + """
resilience:
  max_attempts: 5
  page_delay_seconds: 2.5
  block_resources: false
  blocked_resource_types: [image]
  on_page_failure: abort
"""
    r = load_config(write_yaml(tmp_path, yaml_text)).to_extractor_config().resilience
    assert r.max_attempts == 5
    assert r.page_delay_seconds == 2.5
    assert r.block_resources is False
    assert r.blocked_resource_types == ("image",)
    assert r.on_page_failure == "abort"


def test_resilience_zero_attempts_rejected(tmp_path):
    with pytest.raises(ValidationError):
        load_config(write_yaml(tmp_path, BASE_YAML + "resilience:\n  max_attempts: 0\n"))


def test_resilience_timeout_too_small_rejected(tmp_path):
    with pytest.raises(ValidationError):
        load_config(write_yaml(tmp_path, BASE_YAML + "resilience:\n  navigation_timeout_ms: 10\n"))


def test_resilience_typo_in_key_rejected(tmp_path):
    with pytest.raises(ValidationError):
        load_config(write_yaml(tmp_path, BASE_YAML + "resilience:\n  max_attemps: 5\n"))


def test_resilience_blocking_scripts_rejected(tmp_path):
    with pytest.raises(ValidationError):
        load_config(write_yaml(tmp_path, BASE_YAML + "resilience:\n  blocked_resource_types: [script]\n"))


def test_resilience_bad_failure_mode_rejected(tmp_path):
    with pytest.raises(ValidationError):
        load_config(write_yaml(tmp_path, BASE_YAML + "resilience:\n  on_page_failure: ignore\n"))


def test_demo_yaml_still_loads():
    config = load_config("configs/quotes_demo.yaml")
    assert config.resilience.max_attempts == 3