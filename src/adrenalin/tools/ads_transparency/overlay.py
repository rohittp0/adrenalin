"""The `overlay=` parameter of a `content.js` Preview URL, decoded without downloading the script.

The parameter is a urlsafe-base64, gzipped protobuf: repeated field 9 entries `{1: name, 2: value}`, where
`headline`, `description` and `visurl` hold `{1: text}`, and `additionalSearchAdData` holds `{4: assets}`.
Asset field numbers, read from about 2,250 stored URLs of four Advertisers (2026-11):

- 4: a sitelink `{1: text, 17: url}`; 3, 21, 286, 294: sitelinks with descriptions or link lists
- 55: a promotion `{1: item, 2: modifier ("Up to"), 3: percent off in micros (70000000 = 70%), 9: occasion,
  11: language}`
- 60: price assets `{1: offer (repeated), 2: qualifier (1 = "from")}`, an offer being `{1: item, 2: description,
  3: {1: currency, 2: price in micros}, 4: unit}`. Units checked against the rendered ads: 0 none, 2 per day
  ("/d" on car rentals), 6 per night ("/notte", "/night")
- 131: the business name `{2: {1: name}}` (and its logo at 1)

Only these are decoded; everything else is skipped. The URL is the Preview's own, so every listed Creative with
a `content.js` Preview has one, read or not.
"""
from __future__ import annotations

import base64
import gzip
import html
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

PRICE_UNITS = {0: "", 2: "/day", 6: "/night"}
PRICE_QUALIFIERS = {0: "", 1: "from"}
_BIDI = re.compile("[‎‏‪-‮⁦-⁩]")
_PROMOTION, _PRICES, _BUSINESS = 55, 60, 131

Field = tuple[int, int, object]  # (number, wire type, int or bytes)


@dataclass(frozen=True)
class Overlay:
    """The decoded overlay. `promotion`, `prices`: one line each, several assets joined with ` | `:

    - promotion: `[modifier ]N% off: item[ (occasion)]`, e.g. `Up to 45% off: Non Stop Flights (Fall Sale)`
    - prices: `item (description): [from ]CUR amount[/unit]`, e.g. `5 Star Hotels (Bespoke guest services): from
      EUR 202/night`. Amounts are converted from micros (`22.99`); an unknown unit or qualifier code stays visible
      as `unit=N` / `qualifier=N`.

    `asset_texts`: every other asset text (sitelinks, callouts, descriptions), normalised for matching."""
    headline: str = ""
    description: str = ""
    display_url: str = ""
    business_name: str = ""
    promotion: str = ""
    prices: str = ""
    asset_texts: tuple[str, ...] = ()


def _varint(data: bytes, pos: int) -> tuple[int, int]:
    n = shift = 0
    while pos < len(data):
        b = data[pos]
        pos += 1
        n |= (b & 0x7F) << shift
        if not b & 0x80:
            return n, pos
        shift += 7
    raise ValueError("truncated varint")


def _fields(data: bytes) -> list[Field]:
    """The fields of one protobuf message; ValueError when the bytes are not one."""
    out: list[Field] = []
    pos = 0
    while pos < len(data):
        key, pos = _varint(data, pos)
        num, wire = key >> 3, key & 7
        if wire == 0:
            value, pos = _varint(data, pos)
        elif wire == 2:
            n, pos = _varint(data, pos)
            if pos + n > len(data):
                raise ValueError("length past the end")
            value, pos = data[pos:pos + n], pos + n
        elif wire == 1:
            value, pos = data[pos:pos + 8], pos + 8
        elif wire == 5:
            value, pos = data[pos:pos + 4], pos + 4
        else:
            raise ValueError(f"wire type {wire}")
        out.append((num, wire, value))
    if pos != len(data):
        raise ValueError("truncated field")
    return out


def _msg(value: object) -> list[Field]:
    if not isinstance(value, bytes):
        return []
    try:
        return _fields(value)
    except ValueError:
        return []


def _get(fields: list[Field], num: int) -> object:
    return next((v for n, _, v in fields if n == num), None)


def _text(value: object) -> str:
    if not isinstance(value, bytes):
        return ""
    try:
        return html.unescape(value.decode("utf-8")).strip()
    except UnicodeDecodeError:
        return ""


def _is_text(value: bytes) -> bool:
    """UTF-8 without control characters. A nested message starts with a tag byte, and the tags in use (fields 1-3,
    or a short field 4+ value's length byte) are control characters; no-break spaces and the like are text."""
    try:
        s = value.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return bool(s) and not any(unicodedata.category(ch) == "Cc" for ch in s)


def _texts(fields: list[Field]) -> list[str]:
    """Every text in nested messages: a value `_is_text` is text, anything else a message, or text again when it
    does not parse as one."""
    out = []
    for _, wire, v in fields:
        if wire != 2:
            continue
        if _is_text(v):
            out.append(_text(v))
        else:
            try:
                out += _texts(_fields(v))
            except ValueError:
                out.append(_text(v))
    return out


def normalize(text: str) -> str:
    """Asset text as compared with rendered markup: entities decoded, bidi marks dropped, spacing squashed."""
    return " ".join(_BIDI.sub("", html.unescape(text)).split())


def _amount(micros: int) -> str:
    if micros % 1_000_000 == 0:
        return str(micros // 1_000_000)
    if micros % 10_000 == 0:
        return f"{micros / 1_000_000:.2f}"
    return str(micros / 1_000_000)


def _code(names: dict[int, str], code: object, label: str) -> str:
    if not isinstance(code, int):
        return ""
    return names[code] if code in names else f"{label}={code}"


def _promotion(fields: list[Field]) -> str:
    item, modifier, occasion = _text(_get(fields, 1)), _text(_get(fields, 2)), _text(_get(fields, 9))
    percent = _get(fields, 3)
    off = " ".join(p for p in (modifier, f"{_amount(percent)}% off" if isinstance(percent, int) else "") if p)
    s = f"{off}: {item}" if off and item else off or item
    return f"{s} ({occasion})" if s and occasion else s


def _prices(fields: list[Field]) -> list[str]:
    qualifier = _code(PRICE_QUALIFIERS, _get(fields, 2), "qualifier")
    out = []
    for num, _, v in fields:
        if num != 1:
            continue
        offer = _msg(v)
        item, description = _text(_get(offer, 1)), _text(_get(offer, 2))
        money = _msg(_get(offer, 3))
        currency, micros = _text(_get(money, 1)), _get(money, 2)
        unit = _code(PRICE_UNITS, _get(offer, 4), "unit")
        figure = " ".join(p for p in (currency, _amount(micros) if isinstance(micros, int) else "") if p)
        if figure and unit:
            figure = f"{figure}{unit}" if unit.startswith("/") else f"{figure} {unit}"
        figure = " ".join(p for p in (qualifier, figure) if p)
        name = f"{item} ({description})" if item and description else item or description
        out.append(f"{name}: {figure}" if name and figure else name or figure)
    return [p for p in out if p]


def _decode(url: str) -> bytes | None:
    vals = parse_qs(urlparse(url).query).get("overlay")
    if not vals:
        return None
    b64 = vals[0].lstrip("=")
    try:
        return gzip.decompress(base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)))
    except (ValueError, OSError, EOFError):
        return None


def parse_overlay(url: str) -> Overlay | None:
    """The overlay of a content.js Preview URL; None when the URL has none or it does not decode."""
    data = _decode(url)
    if data is None:
        return None
    try:
        entries = [_fields(v) for n, w, v in _fields(data) if n == 9 and w == 2]
    except ValueError:
        return None
    copy: dict[str, str] = {}
    assets: list[Field] = []
    for e in entries:
        name, value = _text(_get(e, 1)), _get(e, 2)
        if name == "additionalSearchAdData":
            assets = _msg(_get(_msg(value), 4))
        elif name in ("headline", "description", "visurl"):
            copy[name] = _text(_get(_msg(value), 1))
    promotions = [p for n, _, v in assets if n == _PROMOTION and (p := _promotion(_msg(v)))]
    prices = [p for n, _, v in assets if n == _PRICES for p in _prices(_msg(v))]
    business = next((name for n, _, v in assets if n == _BUSINESS and (name := _text(_get(_msg(_get(_msg(v), 2)), 1)))),
                    "")
    others = [normalize(t) for t in _texts([f for f in assets if f[0] not in (_PROMOTION, _PRICES)])]
    return Overlay(copy.get("headline", ""), copy.get("description", ""), copy.get("visurl", ""), business,
                   " | ".join(promotions), " | ".join(prices), tuple(t for t in others if t))


def clean_sitelinks(sitelinks: list[str], overlay: Overlay | None) -> list[str]:
    """Sitelinks read from content.js markup without the text of the ad's promotion and price assets ("View 6
    prices from", "Da", "/notte", "29,00 USD", "· Up to 70% off …", the price items): when the overlay has either,
    a string is kept only as many times as the overlay's other assets carry it. Otherwise unchanged."""
    if overlay is None or not (overlay.promotion or overlay.prices):
        return list(sitelinks)
    left = Counter(overlay.asset_texts)
    out = []
    for s in sitelinks:
        key = normalize(s)
        if left[key] > 0:
            left[key] -= 1
            out.append(s)
    return out
