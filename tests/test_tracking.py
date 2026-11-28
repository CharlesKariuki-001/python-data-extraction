import json

import pytest

from src.tracking import TrackingSettings, make_item_key, normalize_key_part


def test_single_field_key():
    assert make_item_key({"name": "Blue Kettle"}, ["name"]) == '["blue kettle"]'


def test_multi_field_key_keeps_the_order_given():
    record = {"title": "Dune", "author": "Herbert"}
    assert make_item_key(record, ["title", "author"]) != make_item_key(record, ["author", "title"])


def test_extra_spaces_line_breaks_and_capitals_do_not_change_identity():
    a = make_item_key({"name": "Blue Kettle"}, ["name"])
    b = make_item_key({"name": "  BLUE\n  kettle "}, ["name"])
    assert a == b


def test_genuinely_different_names_stay_different():
    assert make_item_key({"name": "Blue Kettle"}, ["name"]) != \
           make_item_key({"name": "Red Kettle"}, ["name"])


def test_separator_characters_inside_values_cannot_cause_collisions():
    # If parts were glued with "|", both of these would become "a|b|c".
    one = make_item_key({"x": "a|b", "y": "c"}, ["x", "y"])
    two = make_item_key({"x": "a", "y": "b|c"}, ["x", "y"])
    assert one != two


def test_key_is_a_json_list_of_the_normalised_parts():
    key = make_item_key({"x": "A", "y": "B"}, ["x", "y"])
    assert json.loads(key) == ["a", "b"]


def test_non_english_text_is_kept_readable():
    assert make_item_key({"name": "Café Crème"}, ["name"]) == '["café crème"]'


def test_numbers_can_be_part_of_a_key():
    assert make_item_key({"sku": 4521}, ["sku"]) == '["4521"]'


@pytest.mark.parametrize("bad", [None, "", "   ", "\n"])
def test_a_missing_or_blank_key_value_is_an_error(bad):
    with pytest.raises(ValueError, match="name"):
        make_item_key({"name": bad}, ["name"])


def test_a_missing_key_field_is_an_error():
    with pytest.raises(ValueError, match="sku"):
        make_item_key({"name": "x"}, ["sku"])


def test_normalize_key_part_collapses_whitespace():
    assert normalize_key_part("  a \t b\n") == "a b"


def test_tracking_settings_are_frozen_and_have_safe_defaults():
    s = TrackingSettings(site="shop", key_fields=("name",), watch_fields=("price",))
    assert s.price_fields == ()
    assert s.min_price_change_percent == 0.0
    assert s.database == "data/monitor.db"
    with pytest.raises(Exception):
        s.site = "other"