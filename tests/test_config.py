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
