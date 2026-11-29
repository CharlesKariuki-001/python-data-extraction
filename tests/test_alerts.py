import json

import pytest

from src.alerts import (
    ALERT_FORMATS, ALERT_TRIGGERS, DISCORD_DESCRIPTION_LIMIT, DISCORD_TITLE_LIMIT,
    SLACK_HEADER_LIMIT, SLACK_SECTION_LIMIT, AlertSettings, build_alert, escape_discord,
    escape_slack, format_alert, format_discord, format_generic, format_slack,
)
from src.extractor import RunReport
from src.monitor import apply_run, changes_to_dict
from src.store import Store
from src.tracking import TrackingSettings

TRACK = TrackingSettings(site="Example Shop", key_fields=("name",), watch_fields=("price", "stock"),
                         price_fields=("price",))
OK = RunReport(pages_scraped=1)
BAD = RunReport(pages_scraped=1, failed_urls=["https://x/p2"])


def rec(name, price="$10.00", stock="In stock"):
    return {"name": name, "price": price, "stock": stock}


def run_pair(first, second, report=OK):
    """Two real runs through the real notebook; returns the SECOND run's changes dict."""
    with Store(":memory:") as store:
        apply_run(store, TRACK, first, OK)
        out = apply_run(store, TRACK, second, report)
    return changes_to_dict(out, TRACK)


def first_run(records, report=OK):
    with Store(":memory:") as store:
        out = apply_run(store, TRACK, records, report)
    return changes_to_dict(out, TRACK)


def settings(**overrides):
    base = dict(format="generic", url_env="HOOK", notify_on=("changes", "problems"), max_items=10)
    base.update(overrides)
    return AlertSettings(**base)


def news():
    """kettle price drop, Mug stock change, Lamp removed, Fan new."""
    return run_pair(
        [rec("Kettle", "$100.00"), rec("Mug"), rec("Lamp", "$30.00")],
        [rec("Kettle", "$84.00"), rec("Mug", stock="Low"), rec("Fan", "$50.00")],
    )


# ---------- the decision: when to speak ----------

def test_a_quiet_run_sends_nothing():
    changes = run_pair([rec("A")], [rec("A")])
    assert build_alert(changes, settings()) is None


def test_changes_make_an_alert():
    alert = build_alert(news(), settings())
    assert alert.kind == "changes"
    assert alert.title == "Example Shop: changes detected"
    assert alert.summary == "2 changed · 1 new · 1 removed"


def test_the_first_run_is_silent_by_default_even_though_everything_is_new():
    assert build_alert(first_run([rec("A"), rec("B")]), settings()) is None


def test_the_first_run_can_announce_that_monitoring_started():
    alert = build_alert(first_run([rec("A"), rec("B")]),
                        settings(notify_on=("changes", "problems", "baseline")))
    assert alert.kind == "baseline"
    assert alert.title == "✅ Example Shop: monitoring started"
    assert "2 item(s) remembered" in alert.summary
    assert alert.sections == ()


def test_changes_trigger_can_be_left_out():
    assert build_alert(news(), settings(notify_on=("problems",))) is None


def test_a_suspicious_run_is_a_problem_alert():
    ten = [rec(f"i{n}") for n in range(10)]
    changes = run_pair(ten, [])
    alert = build_alert(changes, settings())
    assert alert.kind == "problem"
    assert alert.title.startswith("⚠️")
    assert "held back" in alert.problems[0]
    assert "No changes were reported" in alert.summary


def test_an_incomplete_scrape_is_a_problem_alert():
    changes = run_pair([rec("A")], [rec("A")], report=BAD)
    alert = build_alert(changes, settings())
    assert alert.kind == "problem"
    assert "could not be loaded" in alert.problems[0]


def test_problems_can_be_switched_off():
    changes = run_pair([rec("A")], [rec("A")], report=BAD)
    assert build_alert(changes, settings(notify_on=("changes",))) is None


def test_problem_and_news_arrive_together_in_one_alert():
    changes = run_pair([rec("A", "$10.00"), rec("B")], [rec("A", "$8.00"), rec("B")], report=BAD)
    alert = build_alert(changes, settings())
    assert alert.kind == "problem"
    assert alert.summary == "1 changed"
    assert [s.key for s in alert.sections] == ["changed"]


def test_an_incomplete_first_run_still_warns():
    alert = build_alert(first_run([rec("A")], report=BAD), settings())
    assert alert.kind == "problem"
    assert alert.sections == ()


def test_problem_without_the_changes_trigger_leaves_the_news_out():
    changes = run_pair([rec("A", "$10.00")], [rec("A", "$8.00")], report=BAD)
    alert = build_alert(changes, settings(notify_on=("problems",)))
    assert alert.kind == "problem" and alert.sections == ()


# ---------- the content ----------

def test_sections_follow_a_fixed_order_and_skip_empty_ones():
    alert = build_alert(news(), settings())
    assert [s.heading for s in alert.sections] == ["Changed", "New", "Removed"]


def test_changed_line_shows_field_old_new_and_percent():
    alert = build_alert(news(), settings())
    texts = [i.text for i in alert.sections[0].items]
    assert "Kettle: price $100.00 → $84.00 (-16.0%)" in texts
    assert "Mug: stock In stock → Low" in texts


def test_biggest_price_drop_is_listed_first():
    changes = run_pair(
        [rec("Small", "$100.00"), rec("Big", "$100.00"), rec("Rise", "$100.00"), rec("Text")],
        [rec("Small", "$95.00"), rec("Big", "$50.00"), rec("Rise", "$120.00"), rec("Text", stock="Low")])
    order = [i.label for i in build_alert(changes, settings()).sections[0].items]
    assert order == ["Big", "Small", "Rise", "Text"]


def test_new_and_removed_show_the_glance_fields():
    alert = build_alert(news(), settings(), glance_fields=("price",))
    new = alert.sections[1].items[0]
    assert new.text == "Fan (price: $50.00)" and new.details == {"price": "$50.00"}
    removed = alert.sections[2].items[0]
    assert removed.text == "Lamp (price: $30.00)"


def test_empty_fields_are_skipped_in_the_glance():
    changes = run_pair([rec("A")], [rec("A"), rec("B", stock="")])
    item = build_alert(changes, settings(), glance_fields=("price", "stock")).sections[0].items[0]
    assert item.text == "B (price: $10.00)"


def test_empty_values_are_written_as_empty_not_blank():
    changes = run_pair([rec("A", stock="")], [rec("A", stock="Low")])
    assert build_alert(changes, settings()).sections[0].items[0].text == "A: stock (empty) → Low"


def test_long_lists_are_capped_and_the_rest_counted():
    changes = run_pair([rec("seed")], [rec("seed")] + [rec(f"n{i}") for i in range(25)])
    section = build_alert(changes, settings(max_items=10)).sections[0]
    assert section.total == 25 and len(section.items) == 10 and section.hidden == 15


def test_line_breaks_in_scraped_text_cannot_break_the_layout():
    changes = run_pair([rec("A")], [rec("A"), rec("Line\none\r\ntwo")])
    assert build_alert(changes, settings()).sections[0].items[0].label == "Line one two"


def test_a_very_long_item_is_clipped():
    changes = run_pair([rec("A")], [rec("A"), rec("x" * 2000)])
    assert len(build_alert(changes, settings()).sections[0].items[0].text) <= 300


# ---------- Slack ----------

def test_slack_payload_has_header_summary_and_sections():
    payload = format_slack(build_alert(news(), settings(format="slack"), glance_fields=("price",)))
    blocks = payload["blocks"]
    assert blocks[0]["type"] == "header" and blocks[0]["text"]["text"] == "Example Shop: changes detected"
    assert blocks[1]["text"]["text"] == "2 changed · 1 new · 1 removed"
    section_texts = [b["text"]["text"] for b in blocks[2:]]
    assert section_texts[0].startswith("*Changed (2)*\n• Kettle: price $100.00 → $84.00 (-16.0%)")
    assert any(t.startswith("*New (1)*") for t in section_texts)
    assert "Example Shop" in payload["text"]
    json.dumps(payload)


def test_slack_problem_section_is_shown():
    changes = run_pair([rec("A")], [rec("A")], report=BAD)
    texts = [b["text"]["text"] for b in format_slack(build_alert(changes, settings()))["blocks"]]
    assert any(t.startswith("*Needs attention*") for t in texts)


def test_slack_cannot_be_made_to_ping_everyone():
    changes = run_pair([rec("A")], [rec("A"), rec("<!channel> <!here> free <https://evil.test|click> &co")])
    payload = format_slack(build_alert(changes, settings()))
    text = json.dumps(payload)
    assert "<!channel>" not in text and "<!here>" not in text and "<https://evil.test" not in text
    assert "&lt;!channel&gt;" in text and "&amp;co" in text


def test_slack_text_blocks_stay_under_slacks_limits():
    changes = run_pair([rec("seed")], [rec("seed")] + [rec("y" * 280 + str(i)) for i in range(50)])
    payload = format_slack(build_alert(changes, settings(max_items=50)))
    assert len(payload["blocks"][0]["text"]["text"]) <= SLACK_HEADER_LIMIT
    assert all(len(b["text"]["text"]) <= SLACK_SECTION_LIMIT for b in payload["blocks"][1:])
    assert len(payload["blocks"]) <= 50


def test_slack_header_is_clipped_for_a_very_long_site_name():
    changes = dict(news(), site="S" * 400)
    payload = format_slack(build_alert(changes, settings()))
    assert len(payload["blocks"][0]["text"]["text"]) <= SLACK_HEADER_LIMIT


# ---------- Discord ----------

def test_discord_payload_is_one_coloured_embed():
    payload = format_discord(build_alert(news(), settings(format="discord")))
    embed = payload["embeds"][0]
    assert embed["title"] == "Example Shop: changes detected"
    assert embed["color"] == 0x2ECC71
    assert "**Changed (2)**" in embed["description"]
    assert embed["footer"] == {"text": "Run 2"}
    json.dumps(payload)


def test_discord_colours_show_the_kind_of_alert():
    problem = format_discord(build_alert(run_pair([rec("A")], [rec("A")], report=BAD), settings()))
    baseline = format_discord(build_alert(first_run([rec("A")]),
                                          settings(notify_on=("baseline",))))
    assert problem["embeds"][0]["color"] == 0xE74C3C
    assert baseline["embeds"][0]["color"] == 0x3498DB


def test_discord_message_can_never_ping_anyone():
    changes = run_pair([rec("A")], [rec("A"), rec("@everyone @here <@123456> <@&999> sale")])
    payload = format_discord(build_alert(changes, settings()))
    assert payload["allowed_mentions"] == {"parse": []}
    description = payload["embeds"][0]["description"]
    assert "@everyone" not in description and "@here" not in description and "<@123456>" not in description


def test_discord_links_and_formatting_in_scraped_text_are_defused():
    changes = run_pair([rec("A")], [rec("A"), rec("[Click here](http://evil.test) **bold** `code`")])
    description = format_discord(build_alert(changes, settings()))["embeds"][0]["description"]
    assert "[Click here](http" not in description
    assert "\\[Click here\\]" in description and "\\*\\*bold\\*\\*" in description


def test_discord_embed_stays_under_discords_limits():
    changes = run_pair([rec("seed")], [rec("seed")] + [rec("z" * 280 + str(i)) for i in range(50)])
    embed = format_discord(build_alert(changes, settings(max_items=50)))["embeds"][0]
    assert len(embed["description"]) <= DISCORD_DESCRIPTION_LIMIT
    assert len(embed["title"]) <= DISCORD_TITLE_LIMIT


# ---------- generic ----------

def test_generic_payload_is_a_stable_json_shape():
    payload = format_generic(build_alert(news(), settings(), glance_fields=("price",)))
    assert payload["event"] == "monitor.run" and payload["kind"] == "changes"
    assert payload["site"] == "Example Shop" and payload["run_id"] == 2
    assert payload["counts"] == {"new": 1, "changed": 2, "removed": 1, "returned": 0,
                                 "held_back_removals": 0}
    kettle = next(i for i in payload["items"]["changed"] if i["label"] == "Kettle")
    assert kettle["changes"][0]["percent"] == -16.0
    assert payload["items"]["new"][0]["details"] == {"price": "$50.00"}
    assert payload["not_listed"] == {}
    json.dumps(payload)


def test_generic_reports_how_many_items_were_not_listed():
    changes = run_pair([rec("seed")], [rec("seed")] + [rec(f"n{i}") for i in range(15)])
    payload = format_generic(build_alert(changes, settings(max_items=5)))
    assert len(payload["items"]["new"]) == 5 and payload["not_listed"] == {"new": 10}


def test_generic_values_are_not_escaped():
    changes = run_pair([rec("A")], [rec("A"), rec("<b>Tom & Jerry</b>")])
    payload = format_generic(build_alert(changes, settings()))
    assert payload["items"]["new"][0]["label"] == "<b>Tom & Jerry</b>"


# ---------- escaping and dispatch ----------

def test_escape_slack():
    assert escape_slack("<!channel> & <b>") == "&lt;!channel&gt; &amp; &lt;b&gt;"


def test_escape_discord():
    assert escape_discord("@everyone") == "@\u200beveryone"
    assert escape_discord("[a](b)") == "\\[a\\](b)"
    assert escape_discord("a_b*c") == "a\\_b\\*c"


@pytest.mark.parametrize("fmt", ALERT_FORMATS)
def test_every_format_produces_json_serialisable_output(fmt):
    alert = build_alert(news(), settings(format=fmt))
    json.dumps(format_alert(alert, fmt), ensure_ascii=False)


def test_unknown_format_is_refused():
    with pytest.raises(ValueError, match="Unknown alert format"):
        format_alert(build_alert(news(), settings()), "telegram")


def test_supported_lists():
    assert ALERT_FORMATS == ("slack", "discord", "generic")
    assert ALERT_TRIGGERS == ("changes", "problems", "baseline")