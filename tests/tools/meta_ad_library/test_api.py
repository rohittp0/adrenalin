import csv
import hashlib
import json
import logging
from datetime import date, timedelta

import pytest

from adrenalin.tools.meta_ad_library import api
from adrenalin.tools.meta_ad_library.api import (
    CSV_FIELDS,
    EU_COUNTRIES,
    MetaOptions,
    parse_page_arg,
    scrape,
)
from adrenalin.tools.meta_ad_library.parse import parse_detail, parse_search_page

from meta_fakes import FakeMeta, response, PAGE_ID, load, page
from adrenalin.tools.meta_ad_library.client import GRAPHQL_URL

DCO_ID = "1535930091652737"
TWO_PAGES = {None: page("first_page.json", "C2"), "C2": page("search_page.json")}


def run(tmp_path, make_session, pages=None, fake=None, **kw):
    fake = fake or FakeMeta(pages or TWO_PAGES)
    res = scrape(MetaOptions(PAGE_ID, out=tmp_path / "out", **kw), session=make_session(fake), poll=0.005)
    return res, fake


def read(res):
    with res.csv_path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def fixture_creatives():
    return {c.library_id: c for n in ("first_page.json", "search_page.json")
            for c in parse_search_page(load(n)).creatives}


def test_export_rows(tmp_path, make_session):
    res, _ = run(tmp_path, make_session)
    rows = read(res)
    assert res.rows == len(rows) == 40 and res.listing_complete and res.listed == 40
    assert res.failed == {} and res.errors == [] and res.blocked_until is None
    with res.csv_path.open(encoding="utf-8") as f:
        assert next(csv.reader(f)) == CSV_FIELDS
    known = fixture_creatives()
    assert {r["library_id"] for r in rows} == set(known)
    for r in rows:
        c = known[r["library_id"]]
        assert r["is_active"] == str(c.is_active).lower()
        assert r["ad_library_url"] == f"https://www.facebook.com/ads/library/?id={r['library_id']}"
        assert r["page_id"] == PAGE_ID and r["variation"] == "1"
    dco = next(r for r in rows if r["library_id"] == DCO_ID)
    assert dco["title"] == known[DCO_ID].variations[0].title
    assert dco["image_files"] and all((res.csv_path.parents[2] / f).is_file() for f in dco["image_files"].split(" | "))
    assert res.csv_path.parent.name == "anywhere_all_all_all"
    summary = json.loads(res.summary_path.read_text())
    assert summary["listed"] == 40 and summary["rows"] == 40 and summary["listing_complete"] is True
    assert summary["inactive_listed"] == sum(not c.is_active for c in known.values())
    assert "list" in summary["stage_seconds"]


def test_variations_rows(tmp_path, make_session):
    res, _ = run(tmp_path, make_session, variations=True)
    rows = read(res)
    dco = [r for r in rows if r["library_id"] == DCO_ID]
    assert [r["variation"] for r in dco] == ["1", "2"]
    assert len(rows) == sum(len(c.variations) for c in fixture_creatives().values())
    assert res.listed == 40  # Creatives, not rows
    assert res.csv_path.parent.name.endswith("_variations")


def test_eu_reach_columns(tmp_path, make_session):
    res, _ = run(tmp_path, make_session, {None: page("search_page.json")}, eu_reach=True)
    row = read(res)[0]
    assert row["eu_total_reach"] == "22"
    by_country = json.loads(row["eu_reach_by_country"])
    assert isinstance(by_country, dict) and by_country
    detail = parse_detail(load("detail_eu.json"))
    assert (row["uk_total_reach"], row["payer"], row["beneficiary"]) == (
        "" if detail.uk_total is None else str(detail.uk_total), detail.payer, detail.beneficiary)


def test_ocr_text_survives_a_rerun_without_ocr(tmp_path, make_session):
    from adrenalin.common.ocr import OcrLine, OcrResult

    reader = lambda path: OcrResult([OcrLine("Book now", 0.9, (0, 0, 1, 0.1))], "fake")  # noqa: E731
    fake = FakeMeta({None: page("search_page.json")})
    res = scrape(MetaOptions(PAGE_ID, out=tmp_path / "out", ocr=True), session=make_session(fake), ocr=reader,
                 poll=0.005)
    assert any(r["image_text"] == "Book now" for r in read(res))
    res = scrape(MetaOptions(PAGE_ID, out=tmp_path / "out", stage="export"), session=make_session(fake))
    assert any(r["image_text"] == "Book now" for r in read(res))
    res = scrape(MetaOptions(PAGE_ID, out=tmp_path / "out"), session=make_session(fake), poll=0.005)
    assert any(r["image_text"] == "Book now" for r in read(res))  # a rerun without --ocr keeps the text


def test_incomplete_listing(tmp_path, make_session):
    pages = {None: page("first_page.json", "C2"), "C2": json.dumps({"errors": [{"message": "bad cursor"}]})}
    res, _ = run(tmp_path, make_session, pages)
    assert not res.listing_complete and res.rows == res.listed == 30 and res.failed == {"list": 1}


def test_stage_export_runs_nothing(tmp_path, make_session):
    run(tmp_path, make_session)
    fake = FakeMeta({})
    res = scrape(MetaOptions(PAGE_ID, out=tmp_path / "out", stage="export"), session=make_session(fake))
    assert res.rows == 40 and res.listing_complete and fake.requests == []
    assert "list" in json.loads(res.summary_path.read_text())["stage_seconds"]


def test_page_name_cached_and_used_for_entity(tmp_path, make_session):
    res, fake = run(tmp_path, make_session)
    name = next(iter(fixture_creatives().values())).page_name
    assert res.csv_path.parents[2].name != PAGE_ID
    cache = json.loads((tmp_path / "out" / ".cache" / "meta_pages.json").read_text())
    assert cache == {PAGE_ID: name}
    lookups = fake.requests.count("https://www.facebook.com/api/graphql/")
    res2, fake2 = run(tmp_path, make_session, status="active")
    assert fake2.requests.count("https://www.facebook.com/api/graphql/") == 2  # no lookup this time, pages 1 and 2
    assert lookups == 3


def test_doc_not_found_logs_once(tmp_path, make_session, caplog):
    caplog.set_level(logging.INFO, logger="adrenalin")
    pages = {None: load("doc_not_found.json")}
    # the Page name is known: the lookup is skipped and the pipeline meets the changed query
    cache = tmp_path / "out" / ".cache"
    cache.mkdir(parents=True)
    (cache / "meta_pages.json").write_text(json.dumps({PAGE_ID: "Make My Trip"}))
    res, _ = run(tmp_path, make_session, pages)
    assert res.errors and "DocNotFound" in res.errors[0]
    msgs = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert sum("SEARCH_DOC_ID" in m for m in msgs) == 1


def test_doc_not_found_in_page_lookup(tmp_path, make_session):
    with pytest.raises(ValueError, match="SEARCH_DOC_ID"):
        run(tmp_path, make_session, {None: load("doc_not_found.json")})


@pytest.mark.parametrize("region, noted", [("anywhere", False), ("IN", True), ("DE", False), ("de", False)])
def test_inactive_note_outside_the_eu(tmp_path, make_session, caplog, region, noted):
    caplog.set_level(logging.INFO, logger="adrenalin")
    run(tmp_path, make_session, {None: page("search_page.json")}, region=region)
    assert any("only partly listed" in r.getMessage() for r in caplog.records) is noted


def test_eu_countries():
    assert len(EU_COUNTRIES) == 27 and {"DE", "FR", "IE"} <= EU_COUNTRIES and "GB" not in EU_COUNTRIES


def test_page_arg_accepts_id_and_ad_library_url():
    assert parse_page_arg("120740541030") == "120740541030"
    assert parse_page_arg("https://www.facebook.com/ads/library/?view_all_page_id=120740541030&country=IN") \
        == "120740541030"


@pytest.mark.parametrize("text", ["https://www.facebook.com/makemytrip", "makemytrip", "", "12ab"])
def test_page_arg_rejects_profile_url(text):
    with pytest.raises(ValueError, match="expected a numeric Page ID or an Ad Library URL containing view_all_page_id="):
        parse_page_arg(text)


def test_bad_period_is_rejected(tmp_path, make_session):
    with pytest.raises(ValueError, match="after"):
        run(tmp_path, make_session, start=date(2026, 11, 2), end=date(2026, 11, 1))


def test_narrow_run_still_names_the_page_from_a_broad_lookup(tmp_path, make_session):
    empty = json.loads(page("search_page.json"))
    empty["data"]["ad_library_main"]["search_results_connection"]["edges"] = []
    seen = []

    class Narrow(FakeMeta):
        def __call__(self, method, url, data=None, **kw):
            v = json.loads(data["variables"]) if data else {}
            if "countries" in v:
                seen.append((v["countries"], v["activeStatus"]))
                if v["activeStatus"] != "all":
                    return response(json.dumps(empty))
            return super().__call__(method, url, data=data, **kw)

    fake = Narrow({None: page("search_page.json")})
    res = scrape(MetaOptions(PAGE_ID, out=tmp_path / "out", region="IN", status="inactive"),
                 session=make_session(fake), poll=0.005)
    assert res.rows == 0 and res.csv_path.parents[2].name == f"makemytrip-{PAGE_ID}"
    assert seen[0] == (["ALL"], "all")


@pytest.mark.parametrize("kw", [{"region": "XX"}, {"stage": "bogus"}])
def test_unknown_region_and_stage_are_rejected(tmp_path, make_session, kw):
    with pytest.raises(ValueError):
        run(tmp_path, make_session, **kw)


# -- final review fixes -----------------------------------------------------------

DAY = date(2026, 11, 26)
GRAPHQL_ERROR = json.dumps({"errors": [{"message": "Something went wrong", "code": 1357001}]})


def few(n: int) -> str:
    """search_page.json cut to its first `n` Creatives (the last page)."""
    data = json.loads(page("search_page.json"))
    conn = data["data"]["ad_library_main"]["search_results_connection"]
    conn["edges"] = conn["edges"][:n]
    return json.dumps(data)


def scrape_on(tmp_path, make_session, fake, day, **kw):
    return scrape(MetaOptions(PAGE_ID, out=tmp_path / "out", **kw), session=make_session(fake), poll=0.005,
                  today=lambda: day)


def test_open_period_is_relisted_once_a_day(tmp_path, make_session):
    res = scrape_on(tmp_path, make_session, FakeMeta({None: page("search_page.json")}), DAY)
    assert res.rows == 10 and res.listing_complete
    same_day = FakeMeta(TWO_PAGES)  # Meta now lists another page of Creatives
    res = scrape_on(tmp_path, make_session, same_day, DAY)
    assert same_day.requests.count(GRAPHQL_URL) == 0 and res.rows == 10
    next_day = FakeMeta(TWO_PAGES)
    res = scrape_on(tmp_path, make_session, next_day, DAY + timedelta(days=1))
    assert next_day.requests.count(GRAPHQL_URL) == 2 and res.listing_complete
    assert res.rows == res.listed == 40 and {r["library_id"] for r in read(res)} == set(fixture_creatives())


def test_rows_whose_detail_failed_are_still_exported(tmp_path, make_session):
    fake = FakeMeta({None: few(2)})
    fake.detail = GRAPHQL_ERROR
    res, _ = run(tmp_path, make_session, fake=fake, eu_reach=True)
    rows = read(res)
    assert res.failed == {"detail": 2} and res.blocked_until is None
    assert res.rows == res.listed == len(rows) == 2 and res.listing_complete
    assert all(r["eu_total_reach"] == r["payer"] == r["image_files"] == "" and r["image_urls"] for r in rows)
    assert json.loads(res.summary_path.read_text())["listed"] == 2


def test_rows_waiting_on_a_blocked_detail_are_still_exported(tmp_path, make_session):
    fake = FakeMeta({None: page("search_page.json")})
    fake.detail = GRAPHQL_ERROR
    res, _ = run(tmp_path, make_session, fake=fake, eu_reach=True)
    assert res.blocked_until is not None and res.failed == {"detail": 2}  # the third error in a row is a block
    assert res.rows == res.listed == 10


def test_eu_reach_added_to_a_finished_run_fills_its_columns(tmp_path, make_session):
    res = scrape_on(tmp_path, make_session, FakeMeta({None: page("search_page.json")}), DAY, variations=True)
    assert all(r["eu_total_reach"] == "" for r in read(res))
    again = FakeMeta({None: page("search_page.json")})
    res = scrape_on(tmp_path, make_session, again, DAY, variations=True, eu_reach=True)
    rows = read(res)
    assert len(rows) == 15 and all(r["eu_total_reach"] == "22" for r in rows)
    # no listing on the same day: every GraphQL request is a detail, one per Creative
    assert again.requests.count(GRAPHQL_URL) == len({r["library_id"] for r in rows}) == 10


def test_doc_not_found_is_flagged_by_type(tmp_path, make_session):
    cache = tmp_path / "out" / ".cache"
    cache.mkdir(parents=True)
    (cache / "meta_pages.json").write_text(json.dumps({PAGE_ID: "Make My Trip"}))
    res, _ = run(tmp_path, make_session, {None: load("doc_not_found.json")})
    assert res.doc_not_found and res.errors and res.errors[0].startswith("list: DocNotFound: ")
    res, _ = run(tmp_path, make_session, {None: json.dumps({"errors": [{"message": "DocNotFound"}]})})
    assert not res.doc_not_found  # an ordinary GraphQL error that only mentions the name


def test_pages_with_the_same_name_get_their_own_folders(tmp_path, make_session):
    res, _ = run(tmp_path, make_session, {None: page("search_page.json")})
    other = scrape(MetaOptions("999", out=tmp_path / "out"), session=make_session(FakeMeta({None: page("search_page.json")})),
                   poll=0.005)
    assert res.csv_path.parents[2].name == f"makemytrip-{PAGE_ID}" and other.csv_path.parents[2].name == "makemytrip-999"


def test_page_without_a_name_uses_its_id(tmp_path, make_session):
    empty = json.loads(page("search_page.json"))
    empty["data"]["ad_library_main"]["search_results_connection"]["edges"] = []
    res, _ = run(tmp_path, make_session, {None: json.dumps(empty)})
    assert res.csv_path.parents[2].name == PAGE_ID


# -- landing columns, media hashes, Collation counts, offline export ------------------

JPEG_HASH = hashlib.sha256(b"\xff\xd8JPEG").hexdigest()[:16]  # FakeMeta serves these bytes for every media file


def edited(edit) -> str:
    """search_page.json (the last page) with `edit(raw_creative)` applied to every Creative."""
    data = json.loads(page("search_page.json"))
    for edge in data["data"]["ad_library_main"]["search_results_connection"]["edges"]:
        for raw in edge["node"]["collated_results"]:
            edit(raw)
    return json.dumps(data)


def test_landing_columns_are_the_last_four():
    # another tool reads these by name
    assert CSV_FIELDS[-4:] == ["campaign_name", "destination", "landing_domain", "media_hash"]


def test_landing_columns_per_row(tmp_path, make_session):
    tracked = "https://www.SmartStayFinder.com/?destination=Vienna,%20Austria&trafficSource=PRA_CHT_MAL_USA"

    def edit(raw):
        s = raw["snapshot"]
        if raw["ad_archive_id"] == "957368130682307":  # IMAGE
            s["link_url"] = tracked
        if raw["ad_archive_id"] == "1843761969975749":  # IMAGE, link wiped by Meta: the caption names the domain
            s["link_url"], s["caption"] = "", "MYSTICALTRIP.COM"
        if raw["ad_archive_id"] == DCO_ID:  # each DCO Variation has its own link
            for i, card in enumerate(s["cards"]):
                card["link_url"] = f"https://x.com/?q=City{i}&utm_campaign={{{{campaign.name}}}}&utm_source=Camp{i}"

    res, _ = run(tmp_path, make_session, {None: edited(edit)}, variations=True)
    rows = {(r["library_id"], r["variation"]): r for r in read(res)}
    r = rows["957368130682307", "1"]
    assert (r["link_url"], r["campaign_name"], r["destination"], r["landing_domain"]) == (
        tracked, "PRA_CHT_MAL_USA", "Vienna, Austria", "smartstayfinder.com")
    r = rows["1843761969975749", "1"]
    assert (r["campaign_name"], r["destination"], r["landing_domain"]) == ("", "", "mysticaltrip.com")
    assert [(rows[DCO_ID, n]["campaign_name"], rows[DCO_ID, n]["destination"]) for n in ("1", "2")] == [
        ("Camp0", "City0"), ("Camp1", "City1")]
    assert rows[DCO_ID, "1"]["landing_domain"] == "x.com"
    assert rows["1407726987542949", "1"]["landing_domain"] == "play.google.com"


def test_media_hash_follows_image_files(tmp_path, make_session):
    res, _ = run(tmp_path, make_session, {None: page("search_page.json")})
    ent = res.csv_path.parents[2]
    with_files = [r for r in read(res) if r["image_files"]]
    assert with_files
    for r in with_files:
        files = r["image_files"].split(" | ")
        assert r["media_hash"].split(" | ") == [JPEG_HASH] * len(files)
    assert all(r["media_hash"] == "" for r in read(res) if not r["image_files"])

    # a file gone from disk leaves its slot blank, so hashes stay aligned with image_files
    multi = next(r for r in with_files if len(r["image_files"].split(" | ")) > 1)
    first = multi["image_files"].split(" | ")[0]
    (ent / first).unlink()
    res = scrape(MetaOptions(PAGE_ID, out=tmp_path / "out", stage="export"), session=make_session(FakeMeta({})))
    row = next(r for r in read(res) if r["library_id"] == multi["library_id"])
    hashes = row["media_hash"].split(" | ")
    assert hashes[0] == "" and set(hashes[1:]) == {JPEG_HASH} and len(hashes) == len(row["image_files"].split(" | "))
    for f in ent.glob("images/*.jpg"):
        f.unlink()
    res = scrape(MetaOptions(PAGE_ID, out=tmp_path / "out", stage="export"), session=make_session(FakeMeta({})))
    assert all(r["media_hash"] == "" for r in read(res))  # no file on disk: blank, not " | "


def test_collation_count_reaches_every_member(tmp_path, make_session):
    """Meta sets the count on the group's first member only: every row of the group gets the group's count."""
    def edit(raw):
        if raw["ad_archive_id"] in ("957368130682307", "1843761969975749", "4524073181140202"):
            raw["collation_id"] = "777"
            raw["collation_count"] = 3 if raw["ad_archive_id"] == "1843761969975749" else None

    res, _ = run(tmp_path, make_session, {None: edited(edit)}, variations=True)
    rows = read(res)
    assert sorted(r["collation_count"] for r in rows if r["collation_id"] == "777") == ["3", "3", "3"]
    assert {r["collation_count"] for r in rows if r["library_id"] == "1407726987542949"} == {"2"}
    assert all(r["collation_count"] == "" for r in rows if not r["collation_id"])


def test_stage_export_needs_no_session_and_no_page_lookup(tmp_path, make_session, monkeypatch):
    first, _ = run(tmp_path, make_session)
    (tmp_path / "out" / ".cache" / "meta_pages.json").unlink()  # e.g. a run folder copied to another out/

    def no_session(*a, **kw):
        raise AssertionError("export must not open a session")

    monkeypatch.setattr(api, "make_session", no_session)
    res = scrape(MetaOptions(PAGE_ID, out=tmp_path / "out", stage="export"))
    assert res.csv_path == first.csv_path and res.rows == 40 and res.listing_complete


def test_stage_export_of_an_unknown_page_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "make_session", lambda *a, **kw: pytest.fail("export must not open a session"))
    with pytest.raises(ValueError, match="no earlier run"):
        scrape(MetaOptions(PAGE_ID, out=tmp_path / "out", stage="export"))
    assert not (tmp_path / "out" / "meta-ad-library").exists()


def test_relist_rewrites_the_stored_creative_of_done_rows(tmp_path, make_session):
    """The queue stores parsed Creatives: a relist is what brings a fixed parse into an existing run. It rewrites
    every listed row's Creative, done rows included, without downloading their media again."""
    res = scrape_on(tmp_path, make_session, FakeMeta({None: page("search_page.json")}), DAY)
    assert not any(r["destination"] for r in read(res))

    def edit(raw):
        raw["snapshot"]["link_url"] = "https://new.example/?destination=Oslo"

    relist = FakeMeta({None: edited(edit)})
    res = scrape_on(tmp_path, make_session, relist, DAY + timedelta(days=1))
    assert relist.requests == [GRAPHQL_URL]  # page 1 only: no media request for the done rows
    rows = read(res)
    assert len(rows) == 10 and {r["destination"] for r in rows if r["display_format"] != "DCO"} == {"Oslo"}


def test_closed_period_is_relisted_once_after_it_ends(tmp_path, make_session):
    """A Shown period that ended is listed again once, on the first run after a listing on or before its end;
    then never (until media URLs expire)."""
    kw = {"start": DAY - timedelta(days=25), "end": DAY}
    counts = []
    for day in (DAY, DAY + timedelta(days=1), DAY + timedelta(days=2), DAY + timedelta(days=9)):
        fake = FakeMeta({None: page("search_page.json")})
        scrape_on(tmp_path, make_session, fake, day, **kw)
        counts.append(fake.requests.count(GRAPHQL_URL))
    assert counts == [2, 1, 0, 0]  # the first run also looks up the Page name
