from src.extractor import DynamicExtractor, ExtractorConfig


def make_extractor():
    config = ExtractorConfig(
        name="test",
        base_url="https://quotes.toscrape.com/js/",
        item_selector=".quote",
        field_selectors={"text": ".text", "author": ".author"},
        next_selector="li.next a",
    )
    return DynamicExtractor(config)


def test_validate_record_all_fields_present():
    extractor = make_extractor()
    record = {"text": "Some quote", "author": "Someone"}
    assert extractor.validate_record(record) is True


def test_validate_record_missing_field_is_invalid():
    extractor = make_extractor()
    record = {"text": "Some quote", "author": None}
    assert extractor.validate_record(record) is False


def test_validate_record_empty_string_is_invalid():
    extractor = make_extractor()
    record = {"text": "   ", "author": "Someone"}
    assert extractor.validate_record(record) is False


def test_validate_record_missing_key_is_invalid():
    extractor = make_extractor()
    record = {"text": "Some quote"}
    assert extractor.validate_record(record) is False


def test_resolve_next_url_relative_path():
    result = DynamicExtractor.resolve_next_url(
        "https://quotes.toscrape.com/js/", "/js/page/2/"
    )
    assert result == "https://quotes.toscrape.com/js/page/2/"


def test_resolve_next_url_does_not_lose_subdomain():
    # Regression test for a real bug seen in an earlier draft: hardcoding
    # "https://toscrape.com" as the base and string-concatenating the
    # next-page href produced the WRONG domain (dropped "quotes.").
    # urljoin must preserve the correct subdomain in every case.
    result = DynamicExtractor.resolve_next_url(
        "https://quotes.toscrape.com/js/page/1/", "/js/page/2/"
    )
    assert result == "https://quotes.toscrape.com/js/page/2/"
    assert result.startswith("https://quotes.toscrape.com")


def test_resolve_next_url_already_absolute():
    result = DynamicExtractor.resolve_next_url(
        "https://quotes.toscrape.com/js/", "https://other-site.com/page/2/"
    )
    assert result == "https://other-site.com/page/2/"


# ---------- Phase 3, step 4: optional fields ----------

def test_optional_fields_may_be_missing_when_required_fields_is_set():
    config = ExtractorConfig(
        name="t", base_url="https://x.test", item_selector=".i",
        field_selectors={"name": ".n", "stock": ".s"},
        required_fields=("name",),
    )
    extractor = DynamicExtractor(config)
    assert extractor.validate_record({"name": "Kettle", "stock": None}) is True
    assert extractor.validate_record({"name": "", "stock": "In stock"}) is False


def test_without_required_fields_every_field_is_still_required():
    config = ExtractorConfig(
        name="t", base_url="https://x.test", item_selector=".i",
        field_selectors={"name": ".n", "stock": ".s"},
    )
    assert DynamicExtractor(config).validate_record({"name": "Kettle", "stock": None}) is False