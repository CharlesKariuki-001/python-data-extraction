"""Demo mode: the pretend shop, the message rendering, the folder safety and the scripted story."""

import json
import logging
import os
import urllib.error
import urllib.request
from unittest.mock import patch

import pytest

from src.cli import main
from src.demo import (
    CLIENT_ENV,
    MARKER,
    OPS_ENV,
    OWN_ENTRIES,
    SCENES,
    DemoError,
    DemoShop,
    Inbox,
    prepare_output_dir,
    render_message,
    run_demo,
)


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, ""


@pytest.fixture
def shop():
    s = DemoShop().start()
    yield s
    s.stop()


# ------------------------------------------------------------------ the shop


def test_the_shop_has_two_pages_and_the_first_links_to_the_second(shop):
    status, first = get(shop.base + "/products")
    assert (
        status == 200
        and first.count('class="product"') == 6
        and 'class="next"' in first
    )
    status, second = get(shop.base + "/products?page=2")
    assert (
        status == 200
        and second.count('class="product"') == 6
        and 'class="next"' not in second
    )


def test_unknown_pages_are_404(shop):
    assert get(shop.base + "/products?page=3")[0] == 404
    assert get(shop.base + "/products?page=abc")[0] == 404
    assert get(shop.base + "/admin")[0] == 404


def test_the_scenes_can_change_the_shop(shop):
    shop.set_price("Gift Card", "$40.00")
    shop.set_stock("Gift Card", "Out of stock")
    shop.add("Teapot", "$30.00")
    shop.remove("Travel Mug")
    _, page = get(shop.base + "/products?page=2")
    assert (
        "$40.00" in page
        and "Out of stock" in page
        and "Teapot" in page
        and "Travel Mug" not in page
    )


def test_an_unknown_product_is_an_error_not_a_silent_no_op(shop):
    with pytest.raises(KeyError):
        shop.set_price("Nope", "$1.00")


def test_the_redesign_renames_every_class_the_config_uses(shop):
    shop.redesigned = True
    _, page = get(shop.base + "/products")
    for old in (
        'class="product"',
        'class="title"',
        'class="price"',
        'class="stock"',
        'class="next"',
    ):
        assert old not in page
    assert 'class="card"' in page


def test_product_names_are_escaped(shop):
    shop.add(
        "<script>alert(1)</script>", "$1.00"
    )  # the 13th product lands on a third page
    _, page = get(shop.base + "/products?page=3")
    assert "<script>" not in page and "&lt;script&gt;" in page


def test_the_shop_listens_on_this_computer_only(shop):
    assert shop.base.startswith("http://127.0.0.1:")


def test_the_inbox_keeps_every_message_and_survives_bad_input():
    inbox = Inbox()
    try:
        for body in (b'{"a": 1}', b"not json"):
            request = urllib.request.Request(inbox.url, data=body, method="POST")
            assert urllib.request.urlopen(request, timeout=5).status == 200
        assert inbox.messages == [{"a": 1}, {"raw": "not json"}]
    finally:
        inbox.stop()


# --------------------------------------------------------------- rendering

SLACK = {
    "text": "x",
    "blocks": [
        {"type": "header", "text": {"type": "plain_text", "text": "Title here"}},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*Changed (1)*\n• A &amp; B: price $1 → $2",
            },
        },
    ],
}
DISCORD = {
    "embeds": [
        {
            "title": "T\\_x",
            "description": "**Needs attention**\n• a\u200b@b",
            "footer": {"text": "Run 3"},
        }
    ]
}


def test_a_slack_message_reads_like_text():
    text = render_message(SLACK, "#client")
    assert "Title here" in text and "Changed (1)" in text and "*" not in text
    assert "A & B" in text and "&amp;" not in text


def test_a_discord_message_reads_like_text():
    text = render_message(DISCORD, "#client")
    assert (
        "Needs attention" in text
        and "**" not in text
        and "\u200b" not in text
        and "(Run 3)" in text
    )


def test_an_unknown_shape_is_shown_not_lost():
    assert "monitor.ping" in render_message(
        {"event": "monitor.ping", "title": "t"}, "#x"
    )


def test_every_line_of_a_box_is_framed():
    lines = render_message(SLACK, "#client").splitlines()
    assert lines[0].startswith("+--") and lines[-1].startswith("+--")
    assert all(line.startswith("|") for line in lines[1:-1])


# ------------------------------------------------------------------ folders


def test_an_empty_or_new_folder_is_accepted_and_marked(tmp_path):
    folder = prepare_output_dir(tmp_path / "new")
    assert (folder / MARKER).exists()
    (tmp_path / "empty").mkdir()
    assert (prepare_output_dir(tmp_path / "empty") / MARKER).exists()


def test_a_folder_with_other_files_is_refused_and_left_alone(tmp_path):
    (tmp_path / "mine.txt").write_text("precious")
    with pytest.raises(DemoError, match="not made by the demo"):
        prepare_output_dir(
            tmp_path, force=True
        )  # even --force cannot open an unmarked folder
    assert (tmp_path / "mine.txt").read_text() == "precious" and not (
        tmp_path / MARKER
    ).exists()


def test_a_previous_demo_needs_force(tmp_path):
    prepare_output_dir(tmp_path / "d")
    with pytest.raises(DemoError, match="--force"):
        prepare_output_dir(tmp_path / "d")


def test_force_removes_only_the_demos_own_entries(tmp_path):
    folder = prepare_output_dir(tmp_path / "d")
    for name in OWN_ENTRIES:
        if name != MARKER:
            (
                (folder / name).mkdir()
                if "." not in name
                else (folder / name).write_text("old")
            )
    (folder / "config" / "inner.txt").write_text("old")
    (folder / "my-notes.txt").write_text("keep me")
    prepare_output_dir(folder, force=True)
    assert (folder / "my-notes.txt").read_text() == "keep me"
    assert [p.name for p in folder.iterdir() if p.name != "my-notes.txt"] == [MARKER]


def test_a_symlink_or_a_file_is_refused(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with pytest.raises(DemoError, match="symlink"):
        prepare_output_dir(tmp_path / "link")
    (tmp_path / "file").write_text("x")
    with pytest.raises(DemoError, match="is a file"):
        prepare_output_dir(tmp_path / "file")


def test_a_symlinked_entry_inside_a_demo_folder_is_unlinked_not_followed(tmp_path):
    folder = prepare_output_dir(tmp_path / "d")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep")
    (folder / "config").symlink_to(outside)
    prepare_output_dir(folder, force=True)
    assert (outside / "precious.txt").read_text() == "keep"


# ------------------------------------------------------------------ the script


def test_the_story_is_in_order_and_the_heartbeat_is_really_due():
    days = [s.day for s in SCENES]
    assert days == sorted(set(days))
    assert [s.expect_code for s in SCENES] == [0, 0, 8, 0, 0]
    contact_days = [s.day for s in SCENES if s.expect_client or s.expect_owner]
    last_before_heartbeat = max(d for d in contact_days if d < SCENES[-1].day)
    assert (
        SCENES[-1].day - last_before_heartbeat >= 7
    )  # the weekly message needs 7 quiet days


def test_each_scene_changes_the_shop_the_way_it_says(shop):
    by_key = {s.key: s for s in SCENES}
    by_key["news"].change(shop)
    names = [i["name"] for i in shop.items]
    assert (
        "Gift Card" not in names and "Hand Grinder Mini" in names and len(names) == 12
    )
    by_key["redesign"].change(shop)
    assert shop.redesigned
    by_key["fixed"].change(shop)
    assert not shop.redesigned


# ------------------------------------------------------------ run_demo (no browser)


def quiet(*a, **k):
    pass


def test_a_missing_browser_stops_the_demo_with_the_fix(tmp_path):
    with patch(
        "src.demo.browser_ready",
        return_value="Install it with:  playwright install chromium",
    ):
        with pytest.raises(DemoError, match="playwright install chromium"):
            run_demo(tmp_path / "d", out=quiet)
    assert not (tmp_path / "d").exists()  # nothing was created


def test_a_bad_folder_is_reported_before_the_browser_is_even_checked(tmp_path):
    (tmp_path / "x.txt").write_text("x")
    with patch("src.demo.browser_ready", return_value="no browser") as browser:
        with pytest.raises(DemoError, match="not made by the demo"):
            run_demo(tmp_path, out=quiet)
    browser.assert_not_called()


def test_an_unknown_format_is_refused_before_anything_happens(tmp_path):
    with pytest.raises(DemoError, match="slack or discord"):
        run_demo(tmp_path / "d", fmt="teams", out=quiet, check_browser=False)
    assert not (tmp_path / "d").exists()


def test_the_demo_says_so_when_the_story_does_not_go_as_scripted(tmp_path):
    lines = []
    with patch(
        "src.cli.main", return_value=0
    ):  # nothing is ever sent, nothing ever fails
        code = run_demo(tmp_path / "d", out=lines.append, check_browser=False)
    text = "\n".join(lines)
    assert code == 1 and "did NOT go as scripted" in text and "--show-output" in text


def test_the_demo_cleans_up_after_itself(tmp_path):
    logging.disable(
        logging.NOTSET
    )  # start from a known state, so another test's leak cannot hide ours
    before_env = dict(os.environ)
    try:
        with patch("src.cli.main", return_value=0):
            run_demo(tmp_path / "d", out=quiet, check_browser=False)
        assert (
            dict(os.environ) == before_env
            and CLIENT_ENV not in os.environ
            and OPS_ENV not in os.environ
        )
        assert logging.root.manager.disable == logging.NOTSET
    finally:
        logging.disable(logging.NOTSET)


def test_the_demo_never_uses_a_real_webhook(tmp_path, monkeypatch):
    monkeypatch.setenv(CLIENT_ENV, "https://hooks.slack.com/services/REAL/SECRET/VALUE")
    seen = []

    def fake_main(argv):
        seen.append(os.environ[CLIENT_ENV])
        return 0

    with patch("src.cli.main", side_effect=fake_main):
        run_demo(tmp_path / "d", out=quiet, check_browser=False)
    assert seen and all(url.startswith("http://127.0.0.1:") for url in seen)
    assert os.environ[CLIENT_ENV].startswith(
        "https://hooks.slack.com"
    )  # and it is put back


def test_the_command_reports_a_demo_error_as_a_config_error(tmp_path, capsys):
    (tmp_path / "x.txt").write_text("x")
    assert main(["demo", "--output", str(tmp_path)]) == 1
    assert "not made by the demo" in capsys.readouterr().err


def test_the_command_passes_its_options_on(tmp_path):
    with patch("src.cli.run_demo", return_value=0) as run:
        assert (
            main(
                [
                    "demo",
                    "--output",
                    str(tmp_path / "o"),
                    "--format",
                    "discord",
                    "--force",
                    "--show-output",
                ]
            )
            == 0
        )
    run.assert_called_once_with(
        str(tmp_path / "o"), fmt="discord", force=True, show_output=True
    )


def test_the_command_accepts_only_known_formats(tmp_path):
    with pytest.raises(SystemExit):
        main(["demo", "--format", "teams"])


# --------------------------------------------------- never replace good files

from tests.test_main import EXIT_OK, EXIT_SUSPICIOUS, run_tracked, titles, tracked_yaml


def test_a_suspicious_run_leaves_the_clients_previous_files_untouched(tmp_path, capsys):
    exports = tmp_path / "exports"
    config, _ = tracked_yaml(
        tmp_path, f"export:\n  directory: {exports}\n  formats: [json]\n"
    )
    assert run_tracked(config, tmp_path, titles(10)) == EXIT_OK
    good = (exports / "demo_items.json").read_text()
    assert good.count("item") == 10
    capsys.readouterr()
    assert (
        run_tracked(config, tmp_path, []) == EXIT_SUSPICIOUS
    )  # a redesign: nothing matches
    assert (exports / "demo_items.json").read_text() == good
    assert "skipped, because this run looks wrong" in capsys.readouterr().out


def test_a_normal_run_still_writes_its_files(tmp_path):
    exports = tmp_path / "exports"
    config, _ = tracked_yaml(
        tmp_path, f"export:\n  directory: {exports}\n  formats: [json]\n"
    )
    run_tracked(config, tmp_path, titles(3))
    run_tracked(config, tmp_path, titles(4))
    assert (exports / "demo_items.json").read_text().count("item") == 4


# --------------------------------------------------------- the whole thing, for real


@pytest.mark.integration
def test_the_whole_demo_runs_as_scripted_in_a_real_browser(tmp_path):
    lines, root = [], tmp_path / "demo"
    assert run_demo(root, out=lines.append) == 0
    text = "\n".join(lines)
    assert "did NOT go" not in text

    day2 = (root / "alerts" / "day-02-news-client.txt").read_text()
    assert "Pour-Over Kettle 1L" in day2 and "-20.0%" in day2 and "Out of stock" in day2
    assert day2.index("-20.0%") < day2.index("-7.8%")  # the biggest drop comes first

    assert (
        "Monitoring could not start"
        not in (root / "alerts" / "day-03-redesign-client.txt").read_text()
    )
    assert (
        "Removals were held back"
        in (root / "alerts" / "day-03-redesign-client.txt").read_text()
    )
    assert (root / "alerts" / "day-03-redesign-owner.txt").exists()
    assert not (
        root / "deliverables" / "day-03"
    ).exists()  # the bad day sent no empty files
    assert not (
        root / "alerts" / "day-04-fixed-client.txt"
    ).exists()  # a quiet day: no message

    beat = (root / "alerts" / "day-11-heartbeat-client.txt").read_text()
    assert "still monitoring" in beat and "3 check(s)" in beat and "0 change(s)" in beat

    import openpyxl

    book = openpyxl.load_workbook(
        root / "deliverables" / "day-02" / "brewhaus-demo.xlsx"
    )
    assert {"Summary", "Items", "Changed"} <= set(book.sheetnames)
    assert book["Items"].max_row == 1 + 12

    payload = json.loads((root / "alerts" / "day-02-news-client.json").read_text())
    assert "blocks" in payload
    readme = (root / "README.md").read_text()
    assert all(s.title in readme for s in SCENES)
    assert "http://127.0.0.1" not in readme.replace(
        root.as_posix(), ""
    )  # no stray ports in the story

    assert run_demo.__name__ and (root / MARKER).exists()
    with pytest.raises(DemoError, match="--force"):
        run_demo(root, out=quiet)
    assert run_demo(root, out=quiet, force=True) == 0  # and it can be re-run


@pytest.mark.integration
def test_the_demo_in_discord_shape(tmp_path):
    assert run_demo(tmp_path / "d", fmt="discord", out=quiet) == 0
    payload = json.loads(
        (tmp_path / "d" / "alerts" / "day-02-news-client.json").read_text()
    )
    assert "embeds" in payload and payload["allowed_mentions"] == {"parse": []}
