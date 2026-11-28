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

    # ---------- Phase 3, step 2: tracking settings ----------

TRACK_YAML = """
name: shop
base_url: "https://example.com"
item_selector: ".item"
field_selectors:
  name: ".n"
  price: ".p"
  stock: ".s"
"""


def load_track(tmp_path, tracking_block):
    return load_config(write_yaml(tmp_path, TRACK_YAML + tracking_block))


def test_no_tracking_block_means_plain_scrape(tmp_path):
    config = load_config(write_yaml(tmp_path, TRACK_YAML))
    assert config.tracking is None
    assert config.to_tracking_settings() is None


def test_valid_tracking_block_becomes_settings(tmp_path):
    config = load_track(tmp_path, """
tracking:
  key_fields: [name]
  watch_fields: [price, stock]
  price_fields: [price]
  min_price_change_percent: 2.5
  database: data/shop.db
""")
    s = config.to_tracking_settings()
    assert s.site == "shop"                       # filed under the config's name
    assert s.key_fields == ("name",)
    assert s.watch_fields == ("price", "stock")
    assert s.price_fields == ("price",)
    assert s.min_price_change_percent == 2.5
    assert s.database == "data/shop.db"


def test_watch_fields_default_to_every_non_key_field_in_order(tmp_path):
    s = load_track(tmp_path, "tracking:\n  key_fields: [name]\n").to_tracking_settings()
    assert s.watch_fields == ("price", "stock")


def test_defaults_for_database_and_threshold(tmp_path):
    s = load_track(tmp_path, "tracking:\n  key_fields: [name]\n").to_tracking_settings()
    assert s.database == "data/monitor.db"
    assert s.min_price_change_percent == 0.0
    assert s.price_fields == ()


def test_everything_can_be_a_key_so_only_new_and_removed_are_tracked(tmp_path):
    s = load_track(tmp_path, "tracking:\n  key_fields: [name, price, stock]\n").to_tracking_settings()
    assert s.watch_fields == ()


def test_unknown_key_field_is_rejected_and_lists_the_real_fields(tmp_path):
    with pytest.raises(ValidationError, match="unknown field.*pricee"):
        load_track(tmp_path, "tracking:\n  key_fields: [pricee]\n")
    with pytest.raises(ValidationError, match="name.*price.*stock"):
        load_track(tmp_path, "tracking:\n  key_fields: [pricee]\n")


def test_unknown_watch_field_is_rejected(tmp_path):
    with pytest.raises(ValidationError, match="watch_fields"):
        load_track(tmp_path, "tracking:\n  key_fields: [name]\n  watch_fields: [colour]\n")


def test_unknown_price_field_is_rejected(tmp_path):
    with pytest.raises(ValidationError, match="price_fields"):
        load_track(tmp_path, "tracking:\n  key_fields: [name]\n  price_fields: [cost]\n")


def test_a_key_field_cannot_also_be_watched(tmp_path):
    with pytest.raises(ValidationError, match="cannot also be watched"):
        load_track(tmp_path, "tracking:\n  key_fields: [name]\n  watch_fields: [name, price]\n")


def test_a_price_field_must_be_watched(tmp_path):
    with pytest.raises(ValidationError, match="must be watched"):
        load_track(tmp_path, "tracking:\n  key_fields: [name]\n  watch_fields: [stock]\n  price_fields: [price]\n")


def test_a_price_field_cannot_be_a_key_field(tmp_path):
    with pytest.raises(ValidationError, match="must be watched"):
        load_track(tmp_path, "tracking:\n  key_fields: [name, price]\n  price_fields: [price]\n")


def test_tracking_needs_at_least_one_key_field(tmp_path):
    with pytest.raises(ValidationError):
        load_track(tmp_path, "tracking:\n  key_fields: []\n")


def test_tracking_block_without_key_fields_is_rejected(tmp_path):
    with pytest.raises(ValidationError):
        load_track(tmp_path, "tracking:\n  database: data/x.db\n")


def test_repeated_field_names_are_rejected(tmp_path):
    with pytest.raises(ValidationError, match="must not repeat"):
        load_track(tmp_path, "tracking:\n  key_fields: [name, name]\n")


@pytest.mark.parametrize("bad", ["-1", "101"])
def test_price_threshold_must_be_a_percentage(tmp_path, bad):
    with pytest.raises(ValidationError):
        load_track(tmp_path, f"tracking:\n  key_fields: [name]\n  min_price_change_percent: {bad}\n")


def test_typo_inside_the_tracking_block_is_rejected(tmp_path):
    with pytest.raises(ValidationError):
        load_track(tmp_path, "tracking:\n  key_field: [name]\n")      # missing the s


def test_misspelled_tracking_block_is_rejected(tmp_path):
    with pytest.raises(ValidationError):
        load_track(tmp_path, "trackin:\n  key_fields: [name]\n")


def test_every_yaml_file_in_configs_is_valid():
    # Protects against config files drifting out of date as the schema grows.
    from pathlib import Path
    files = sorted(Path("configs").glob("*.yaml"))
    assert files, "expected at least one example config"
    for f in files:
        load_config(f)

        # ---------- Phase 3, step 4: required fields and the removal guard ----------

def test_required_fields_default_to_none_meaning_all(tmp_path):
    config = load_config(write_yaml(tmp_path, TRACK_YAML))
    assert config.required_fields is None
    assert config.to_extractor_config().required_fields is None


def test_required_fields_flow_to_the_extractor(tmp_path):
    config = load_config(write_yaml(tmp_path, TRACK_YAML + "required_fields: [name, price]\n"))
    assert config.to_extractor_config().required_fields == ("name", "price")


def test_unknown_required_field_is_rejected(tmp_path):
    with pytest.raises(ValidationError, match="required_fields"):
        load_config(write_yaml(tmp_path, TRACK_YAML + "required_fields: [colour]\n"))


def test_empty_required_fields_is_rejected(tmp_path):
    with pytest.raises(ValidationError):
        load_config(write_yaml(tmp_path, TRACK_YAML + "required_fields: []\n"))


def test_key_fields_must_be_required_when_required_fields_is_set(tmp_path):
    text = TRACK_YAML + "required_fields: [price]\ntracking:\n  key_fields: [name]\n"
    with pytest.raises(ValidationError, match="must also be in required_fields"):
        load_config(write_yaml(tmp_path, text))


def test_max_removed_percent_default_and_custom(tmp_path):
    default = load_track(tmp_path, "tracking:\n  key_fields: [name]\n").to_tracking_settings()
    assert default.max_removed_percent == 50.0
    custom = load_track(tmp_path, "tracking:\n  key_fields: [name]\n  max_removed_percent: 20\n")
    assert custom.to_tracking_settings().max_removed_percent == 20.0


@pytest.mark.parametrize("bad", ["-1", "101"])
def test_max_removed_percent_must_be_a_percentage(tmp_path, bad):
    with pytest.raises(ValidationError):
        load_track(tmp_path, f"tracking:\n  key_fields: [name]\n  max_removed_percent: {bad}\n")

        # ---------- Phase 2, step 5: unknown keys fail loudly ----------

def test_unknown_top_level_key_rejected(tmp_path):
    # `item_selecter` is a typo. It must fail, not be silently ignored.
    path = write_yaml(tmp_path, """
name: demo
base_url: "https://example.com"
item_selecter: ".item"
field_selectors:
  title: ".t"
""")
    with pytest.raises(ValidationError):
        load_config(path)


def test_misspelled_resilience_block_rejected(tmp_path):
    # `resilence` (missing an i) must not quietly fall back to defaults.
    with pytest.raises(ValidationError):
        load_config(write_yaml(tmp_path, BASE_YAML + "resilence:\n  max_attempts: 5\n"))