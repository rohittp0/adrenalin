import base64
import gzip
import json
from pathlib import Path
from urllib.parse import quote

from adrenalin.tools.ads_transparency.overlay import clean_sitelinks, parse_overlay

FIX = Path(__file__).parents[2] / "fixtures" / "ads_transparency"
# Real content.js Preview URLs (Rolik / Light Ventures runs) with the sitelinks the content.js markup gave
REAL = json.loads((FIX / "overlay_urls.json").read_text(encoding="utf-8"))
STOCKHOLM, CAR_RENTAL, FLIGHTS = (REAL[k] for k in (
    "CR16220108585080717313#1", "CR03760518651065663489#1", "CR10829686661642715137#1"))


# -- a minimal protobuf encoder, to build overlays the tests control ---------

def _varint(n: int) -> bytes:
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out += bytes([b | 0x80])
        else:
            return out + bytes([b])


def msg(*fields: tuple[int, object]) -> bytes:
    out = b""
    for num, value in fields:
        if isinstance(value, int):
            out += _varint(num << 3) + _varint(value)
        else:
            data = value.encode() if isinstance(value, str) else value
            out += _varint(num << 3 | 2) + _varint(len(data)) + data
    return out


def overlay_url(headline="Cheap Hotels", description="Book now", visurl="www.example.com/hotels", ad_data=b"",
                account="111", ad_group="200", creative="900") -> str:
    entries = [msg((1, "headline"), (2, msg((1, headline)))), msg((1, "description"), (2, msg((1, description)))),
               msg((1, "visurl"), (2, msg((1, visurl))))]
    if ad_data is not None:
        entries.append(msg((1, "additionalSearchAdData"), (2, msg((4, ad_data)))))
    raw = msg(*((9, e) for e in entries))
    b64 = base64.urlsafe_b64encode(gzip.compress(raw)).decode().rstrip("=")
    return ("https://displayads-formats.googleusercontent.com/ads/preview/content.js?client=ads-integrity-transparency"
            f"&obfuscatedCustomerId={account}&creativeId={creative}&adGroupId={ad_group}"
            f"&overlay={quote('=' + b64)}&sig=x")


def price(item, description, currency, micros, unit):
    return msg((1, item), (2, description), (3, msg((1, currency), (2, micros))), (4, unit))


# -- decoding ------------------------------------------------------------------

def test_real_price_assets_are_decoded_with_figures_and_units():
    o = parse_overlay(STOCKHOLM["url"])
    assert o.headline == "Hotel ribassati a Stoccolma - Last minute hotel a Stoccolma"
    assert o.display_url == "besthotelsprices.com"
    assert o.business_name == "BestHotelsPrices"
    assert o.promotion == ""
    assert o.prices.split(" | ")[:2] == ["5 Star Hotels (Bespoke guest services): from EUR 202/night",
                                         "4 Star Hotels (Amenities & concierge): from EUR 169/night"]
    assert len(o.prices.split(" | ")) == 6


def test_real_per_day_and_no_unit_prices():
    o = parse_overlay(CAR_RENTAL["url"])
    assert o.prices.split(" | ")[:2] == ["Los Angeles (Car Rental in Los Angels): from USD 22.99/day",
                                         "Orlando (Car Rental in Orlando): from USD 26.90"]


def test_real_promotion_with_occasion():
    o = parse_overlay(FLIGHTS["url"])
    assert o.promotion == "Up to 45% off: Non Stop Flights (Fall Sale)"
    assert o.prices == ("New York (New York City): USD 39 | Los Angeles (LA, California): USD 35 | "
                        "Miami (Miami, FL): USD 40")
    assert o.business_name == "Flight-Fare.com"


def test_unknown_units_and_qualifiers_stay_visible():
    ad = msg((60, msg((1, price("Suites", "Big rooms", "GBP", 1_500_000, 4)), (2, 7))))
    assert parse_overlay(overlay_url(ad_data=ad)).prices == "Suites (Big rooms): qualifier=7 GBP 1.50 unit=4"


def test_promotion_without_modifier_or_occasion():
    ad = msg((55, msg((1, "Hotels"), (3, 30_000_000), (11, "en"))))
    assert parse_overlay(overlay_url(ad_data=ad)).promotion == "30% off: Hotels"


def test_html_entities_in_asset_text_are_unescaped():
    ad = msg((55, msg((1, "Offres d&#39;hôtels"), (3, 75_000_000))))
    assert parse_overlay(overlay_url(ad_data=ad)).promotion == "75% off: Offres d'hôtels"


def test_overlay_without_ad_data_or_without_overlay():
    o = parse_overlay(overlay_url(ad_data=None))
    assert (o.headline, o.description, o.display_url) == ("Cheap Hotels", "Book now", "www.example.com/hotels")
    assert (o.promotion, o.prices, o.business_name) == ("", "", "")
    assert parse_overlay("https://x.example/content.js?assets=abc") is None
    assert parse_overlay("https://x.example/content.js?overlay=%3Dnot-gzip") is None


def test_malformed_ad_data_keeps_the_copy():
    o = parse_overlay(overlay_url(ad_data=b"\x0a\xff\xff"))  # a length running past the end
    assert o.headline == "Cheap Hotels" and o.prices == "" and o.asset_texts == ()


def test_every_real_stored_url_decodes():
    for v in REAL.values():
        assert parse_overlay(v["url"]).headline


# -- sitelinks -------------------------------------------------------------------

def test_price_and_promotion_text_is_dropped_from_sitelinks():
    o = parse_overlay(STOCKHOLM["url"])
    assert clean_sitelinks(STOCKHOLM["sitelinks"], o) == [
        "Migliori offerte per Stoccolma", "Hotel a Stoccolma da €49", "3 Star Hotels", "4 Star Hotels",
        "5 Star Hotels", "Last Minute Hotel Booking", "Hotel Resorts", "Best Hotel Prices"]
    o = parse_overlay(FLIGHTS["url"])
    assert clean_sitelinks(FLIGHTS["sitelinks"], o) == [
        "$49 Los Angeles Round Trip Flight", "Flight Deals From $49", "Fly to Hawaii", "Fly to Los Angeles",
        "Cheap Flights To Calgary", "One Way Flights", "Fly to Mexico", "Fly to Las Vegas"]
    o = parse_overlay(CAR_RENTAL["url"])
    cleaned = clean_sitelinks(CAR_RENTAL["sitelinks"], o)
    assert len(cleaned) == 8 and "/d" not in cleaned and "Desde" not in cleaned


def test_sitelinks_untouched_without_promotions_or_prices():
    o = parse_overlay(overlay_url(ad_data=msg((4, msg((1, "Deals"))))))
    assert clean_sitelinks(["Deals", "Read more", "Something else"], o) == ["Deals", "Read more", "Something else"]
    assert clean_sitelinks(["A"], None) == ["A"]


def test_sitelink_matching_ignores_bidi_marks_and_entities():
    ad = msg((4, msg((1, "Offres d&#39;hôtels"))), (4, msg((1, "טיסות"))), (60, msg((1, price("X", "Y", "EUR", 1, 0)))))
    o = parse_overlay(overlay_url(ad_data=ad))
    assert clean_sitelinks(["Offres d'hôtels", "⁧טיסות⁩", "Da", "X", "Y"], o) == [
        "Offres d'hôtels", "⁧טיסות⁩"]


def test_asset_text_with_a_no_break_space_is_still_a_sitelink():
    ad = msg((4, msg((1, "Top des pages\xa0:"))), (60, msg((1, price("X", "Y", "EUR", 1, 0)))))
    o = parse_overlay(overlay_url(ad_data=ad))
    assert clean_sitelinks(["Top des pages\xa0:", "Dès", "X"], o) == ["Top des pages\xa0:"]
