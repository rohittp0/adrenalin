import csv
import json
import sqlite3
from datetime import date

import pytest

from adrenalin.tools.meta_network import api
from adrenalin.tools.meta_network.api import analyse, landing_domain, normalise_payer

TODAY = date(2026, 11, 30)
HDF = "hotel-direct-finder-673636242493504"
SHN = "search-hotels-now-658998337291035"
DHF = "direct-hotel-finder-664296226759590"


def read(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def by(rows, key):
    return {r[key]: r for r in rows}


def run(tree, **kw):
    return analyse(tree.root, today=lambda: TODAY, **kw)


# -- pure rules -------------------------------------------------------------------

@pytest.mark.parametrize("raw, key", [
    ("Decoronic LLC", "decoronic llc"),
    ("  Decoronic   LLC. ", "decoronic llc"),
    ("DECORONIC LLC,", "decoronic llc"),
    ("Compare & Save!", "compare & save"),
    ("Foo (UK)", "foo (uk)"),
    ("...", ""),
    ("", ""),
])
def test_normalise_payer(raw, key):
    assert normalise_payer(raw) == key


@pytest.mark.parametrize("link_url, caption, domain", [
    ("https://www.TripsWish.com/hotels/?trafficSource=x", "other.com", "tripswish.com"),
    ("https://directhotelfinder.com:443/a", "", "directhotelfinder.com"),
    ("", "www.HotelSearchDeals.com", "hotelsearchdeals.com"),
    ("", "mysticaltrip.com", "mysticaltrip.com"),
    ("", "Book now", ""),
    ("", "1.5", ""),
    ("", "", ""),
    ("http://[::1", "fallback.com", "fallback.com"),  # unparseable URL: the caption
    ("https://10.0.0.1/x", "fallback.com", "fallback.com"),  # a host that is no domain: the caption
    ("{{link}}", "fallback.com", "fallback.com"),
])
def test_landing_domain(link_url, caption, domain):
    assert landing_domain(link_url, caption) == domain


# -- run selection, Pages ---------------------------------------------------------

def test_newest_ads_csv_wins_and_runs_without_csv_are_skipped(tree):
    tree.run(HDF, "anywhere_all_all_all", [tree.ad("1"), tree.ad("2")], page_name="Hotel Direct Finder",
             mtime=1000)
    tree.run(HDF, "anywhere_all_all_all_variations", [tree.ad("1", "Decoronic LLC")],
             page_name="Hotel Direct Finder", detail=["done"], mtime=2000, listing_complete=False)
    tree.run(DHF, "anywhere_all_all_all", None)  # interrupted before export: no ads.csv
    res = run(tree)
    pages = read(res.pages_csv)
    assert [p["page_id"] for p in pages] == ["673636242493504"]
    p = pages[0]
    assert p["run"] == "anywhere_all_all_all_variations"
    assert p["listing_complete"] == "false"
    assert p["creatives"] == "1"
    assert res.skipped == ["meta-ad-library/direct-hotel-finder-664296226759590/runs/anywhere_all_all_all"]
    summary = json.loads(res.summary_path.read_text())
    assert summary["skipped_runs"] == res.skipped
    assert summary["pages_read"] == 1


def test_page_without_name_or_rows_is_still_a_page(tree):
    tree.run("742121468980208", "anywhere_all_all_all_variations", [], stage_seconds={"detail": {}})
    pages = read(run(tree).pages_csv)
    assert pages == [{
        "page_id": "742121468980208", "page_name": "", "run": "anywhere_all_all_all_variations",
        "listing_complete": "true", "creatives": "0", "payer_status": "fetched", "operators": "",
        "landing_domains": "", "campaign_names": "0", "campaign_tokens": "", "media_files": "0"}]


def test_creatives_counted_by_distinct_library_id(tree):
    tree.run(HDF, "r", [tree.ad("1", "Decoronic LLC", variation=1), tree.ad("1", "Decoronic LLC", variation=2),
                        tree.ad("2", "Decoronic LLC")], page_name="Hotel Direct Finder", detail=["done"] * 3)
    res = run(tree)
    p = read(res.pages_csv)[0]
    assert p["creatives"] == "2"
    assert p["operators"] == "Decoronic LLC (2)"
    o = read(res.operators_csv)[0]
    assert (o["operator"], o["pages"], o["creatives"]) == ("Decoronic LLC", "1", "2")
    assert o["per_page"] == "Hotel Direct Finder 673636242493504 (2)"


@pytest.mark.parametrize("detail, stage_seconds, payer, status", [
    (None, None, "", "not_fetched"),  # no --eu-reach
    (["done", "done"], None, "", "fetched"),  # fetched, no payer
    (["done", "pending"], None, "Decoronic LLC", "partial"),
    (["pending"], None, "", "not_fetched"),  # blocked before any detail answered
    ([], {"detail": {"busy": 0.0}}, "", "fetched"),  # --eu-reach run that listed nothing to detail
])
def test_payer_status(tree, detail, stage_seconds, payer, status):
    tree.run(HDF, "r", [tree.ad("1", payer)], detail=detail, stage_seconds=stage_seconds)
    assert read(run(tree).pages_csv)[0]["payer_status"] == status


def test_payer_status_without_state_db_falls_back_to_payers(tree):
    d = tree.run(HDF, "r", [tree.ad("1", "Decoronic LLC")])
    (d / "state.sqlite3").unlink()
    assert read(run(tree).pages_csv)[0]["payer_status"] == "fetched"


def test_pages_filter_accepts_ids_and_reports_missing(tree):
    tree.run(HDF, "r", [tree.ad("1")])
    tree.run(SHN, "r", [tree.ad("2")])
    res = run(tree, pages=["658998337291035", "https://www.facebook.com/ads/library/?view_all_page_id=999"])
    assert [p["page_id"] for p in read(res.pages_csv)] == ["658998337291035"]
    assert res.missing == ["999"]
    assert json.loads(res.summary_path.read_text())["missing_pages"] == ["999"]


def test_page_columns(tree):
    tree.run(HDF, "r", [
        tree.ad("1", "Decoronic LLC", link_url="https://www.tripswish.com/x?trafficSource=PRA_CHT_MAL_USA",
                campaign_name="PRA_CHT_MAL_USA", media_hash="aaaaaaaaaaaaaaaa | bbbbbbbbbbbbbbbb"),
        tree.ad("2", "Decoronic LLC.", caption="tripswish.com", campaign_name="PRA_CHT_Paris_usa",
                media_hash="aaaaaaaaaaaaaaaa"),
        tree.ad("3", "Compare & Save", landing_domain="mysticaltrip.com", campaign_name="3_Kes_DHF | Homepage"),
        tree.ad("4", "", caption="Book now"),
    ], page_name="Hotel Direct Finder", detail=["done"] * 4)
    p = read(run(tree).pages_csv)[0]
    assert p["operators"] == "Decoronic LLC (2) | Compare & Save (1)"
    assert p["landing_domains"] == "tripswish.com (2) | mysticaltrip.com (1)"
    assert p["campaign_names"] == "3"
    # alphabetic tokens of 3+ letters ("DHF | Homepage" is none), compared case-insensitively, by Creatives then name
    assert p["campaign_tokens"] == "cht (2) | pra (2) | usa (2) | kes (1) | mal (1) | paris (1)"
    assert p["media_files"] == "2"


def test_old_csv_without_new_columns(tree):
    tree.run(HDF, "r", [tree.ad("1", link_url="https://www.tripswish.com/x", campaign_name="PRA_X",
                                media_hash="aaaaaaaaaaaaaaaa")], new_columns=False)
    res = run(tree)
    p = read(res.pages_csv)[0]
    assert p["landing_domains"] == "tripswish.com (1)"  # derived from link_url
    assert (p["campaign_names"], p["campaign_tokens"], p["media_files"]) == ("0", "", "0")
    assert res.missing_columns == {"campaign_name": ["673636242493504"], "media_hash": ["673636242493504"],
                                   "landing_domain": ["673636242493504"]}


def test_top_lists_are_capped(tree):
    rows = [tree.ad(str(i), campaign_name="_".join(f"tok{chr(97 + j)}x" for j in range(20)))
            for i in range(2)]
    tree.run(HDF, "r", rows)
    tokens = read(run(tree).pages_csv)[0]["campaign_tokens"].split(" | ")
    assert len(tokens) == 15


# -- Operators ----------------------------------------------------------------------

def test_operators_group_spellings_and_never_merge_co_payers(tree):
    tree.run(HDF, "r", [tree.ad("1", "Decoronic LLC"), tree.ad("2", "Decoronic LLC"), tree.ad("3", "Compare & Save")],
             page_name="Hotel Direct Finder", detail=["done"] * 3)
    tree.run(SHN, "r", [tree.ad("4", "DECORONIC LLC."), tree.ad("5", "Kreativfy LLC")],
             page_name="Search Hotels Now", detail=["done"] * 2)
    tree.run(DHF, "r", [tree.ad("6", "")], page_name="Direct Hotel Finder")
    res = run(tree)
    ops = by(read(res.operators_csv), "operator")
    assert list(ops) == ["Decoronic LLC", "Compare & Save", "Kreativfy LLC"]  # by Creatives, then name
    d = ops["Decoronic LLC"]
    assert (d["pages"], d["creatives"]) == ("2", "3")
    assert d["per_page"] == "Hotel Direct Finder 673636242493504 (2) | Search Hotels Now 658998337291035 (1)"
    assert d["co_payers"] == ("Compare & Save (Hotel Direct Finder 673636242493504) | "
                              "Kreativfy LLC (Search Hotels Now 658998337291035)")
    assert ops["Compare & Save"]["co_payers"] == "Decoronic LLC (Hotel Direct Finder 673636242493504)"
    assert res.operators == 3
    pages = by(read(res.pages_csv), "page_id")
    # the most common spelling everywhere
    assert pages["658998337291035"]["operators"] == "Decoronic LLC (1) | Kreativfy LLC (1)"
    assert pages["664296226759590"]["operators"] == ""


def test_display_spelling_tie_is_deterministic(tree):
    tree.run(HDF, "r", [tree.ad("1", "decoronic llc"), tree.ad("2", "Decoronic LLC")])
    assert read(run(tree).operators_csv)[0]["operator"] == "Decoronic LLC"


# -- links ---------------------------------------------------------------------------

def test_links_by_evidence(tree):
    tree.run(HDF, "r", [
        tree.ad("1", "Decoronic LLC", landing_domain="tripswish.com", campaign_name="PRA_CHT_MAL",
                media_hash="aaaaaaaaaaaaaaaa"),
        tree.ad("2", "Compare & Save", landing_domain="mysticaltrip.com"),
    ], page_name="Hotel Direct Finder", detail=["done"] * 2)
    tree.run(SHN, "r", [
        tree.ad("3", "Decoronic LLC", landing_domain="tripswish.com", campaign_name="pra_cht_tokyo",
                media_hash="aaaaaaaaaaaaaaaa"),
    ], page_name="Search Hotels Now", detail=["done"])
    tree.run(DHF, "r", [tree.ad("4", "Other Co", landing_domain="mysticaltrip.com")],
             page_name="Direct Hotel Finder", detail=["done"])
    res = run(tree)
    links = read(res.links_csv)
    got = [(l["page_a"], l["page_b"], l["evidence"], l["strength"], l["shared"], l["count"]) for l in links]
    assert got == [
        ("658998337291035", "673636242493504", "operator", "strong", "Decoronic LLC", "1"),
        ("658998337291035", "673636242493504", "campaign_token", "medium", "cht | pra", "2"),
        ("658998337291035", "673636242493504", "media", "medium", "aaaaaaaaaaaaaaaa", "1"),
        ("658998337291035", "673636242493504", "landing_domain", "weak", "tripswish.com", "1"),
        ("664296226759590", "673636242493504", "landing_domain", "weak", "mysticaltrip.com", "1"),
    ]
    assert (links[0]["page_a_name"], links[0]["page_b_name"]) == ("Search Hotels Now", "Hotel Direct Finder")
    assert res.links == 5
    assert json.loads(res.summary_path.read_text())["links"] == {
        "operator": 1, "campaign_token": 1, "media": 1, "landing_domain": 2}


def test_platform_domains_are_no_link(tree):
    tree.run(HDF, "r", [tree.ad("1", link_url="https://api.whatsapp.com/send?phone=1")])
    tree.run(SHN, "r", [tree.ad("2", caption="whatsapp.com")])
    res = run(tree)
    assert read(res.links_csv) == []
    assert by(read(res.pages_csv), "page_id")["658998337291035"]["landing_domains"] == "whatsapp.com (1)"


def test_links_shared_values_capped_at_ten(tree):
    domains = [f"d{i:02d}.com" for i in range(12)]
    tree.run(HDF, "r", [tree.ad(str(i), landing_domain=d) for i, d in enumerate(domains)])
    tree.run(SHN, "r", [tree.ad(str(100 + i), landing_domain=d) for i, d in enumerate(domains)])
    link = read(run(tree).links_csv)[0]
    assert len(link["shared"].split(" | ")) == 10
    assert link["count"] == "12"


# -- output ---------------------------------------------------------------------------

def test_output_folder_is_dated_and_rewritten(tree):
    tree.run(HDF, "r", [tree.ad("1")])
    res = run(tree)
    assert res.out_dir == tree.root / "meta-network" / "2026-11-30"
    assert {p.name for p in res.out_dir.iterdir()} == {"pages.csv", "operators.csv", "links.csv", "summary.json"}
    tree.run(SHN, "r", [tree.ad("2")])
    assert len(read(run(tree).pages_csv)) == 2


def test_out_dir_override_writes_nothing_under_out(tree, tmp_path):
    tree.run(HDF, "r", [tree.ad("1")])
    before = sorted(p for p in tree.root.rglob("*"))
    res = run(tree, out_dir=tmp_path / "elsewhere")
    assert res.pages_csv == tmp_path / "elsewhere" / "pages.csv"
    assert sorted(p for p in tree.root.rglob("*")) == before


def test_reading_does_not_touch_state_db(tree):
    d = tree.run(HDF, "r", [tree.ad("1")], detail=["done"])
    db = d / "state.sqlite3"
    before = (db.stat().st_mtime_ns, db.read_bytes())
    run(tree)
    assert (db.stat().st_mtime_ns, db.read_bytes()) == before
    assert sorted(p.name for p in d.iterdir()) == ["ads.csv", "state.sqlite3", "summary.json"]


def test_reading_a_live_run_leaves_its_files_alone(tree):
    d = tree.run(HDF, "r", [tree.ad("1")], detail=["done", "pending"])
    writer = sqlite3.connect(d / "state.sqlite3")  # a run still writing: its -wal and -shm exist
    writer.execute("UPDATE items SET status = 'running' WHERE status = 'pending'")
    writer.commit()
    try:
        before = sorted(p.name for p in d.iterdir())
        assert "state.sqlite3-wal" in before
        assert read(run(tree).pages_csv)[0]["payer_status"] == "partial"
        assert sorted(p.name for p in d.iterdir()) == before
    finally:
        writer.close()


def test_no_source_folder(tree):
    res = run(tree)
    assert res.pages == 0
    assert read(res.pages_csv) == []
