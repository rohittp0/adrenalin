"""What a Creative's landing URL says: its Campaign name, destination and landing domain. Pure functions, used by
Export for each row's own link (no network)."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

# An unfilled placeholder such as `{{campaign.name}}`, also still URL-encoded (`%7B%7B...`).
_PLACEHOLDER = re.compile(r"\{\{.*?\}\}|%7B%7B", re.IGNORECASE | re.DOTALL)
# Where the buyer's Campaign name goes, in order of preference.
CAMPAIGN_PARAMS = ("utm_campaign", "trafficSource", "utm_source", "campaign")
DESTINATION_PARAMS = ("destination", "destinations", "q")
# Values that name the platform, not a campaign (e.g. `utm_source=facebook`).
GENERIC_SOURCES = frozenset({"facebook", "fb", "instagram", "ig", "meta", "an", "audience_network", "messenger",
                             "msg"})
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}", re.IGNORECASE)


def _query(url: str) -> dict[str, list[str]]:
    try:
        return parse_qs(urlsplit(url).query, keep_blank_values=True)
    except ValueError:
        return {}


def _first_value(url: str, params: tuple[str, ...], usable) -> str:
    """The first value (URL-decoded) of the first of `params` whose value is `usable`; "" when none is."""
    query = _query(url)
    for name in params:
        values = query.get(name)
        if values and (value := values[0].strip()) and not _PLACEHOLDER.search(value) and usable(value):
            return value
    return ""


def campaign_name(url: str) -> str:
    """The Campaign name in a landing URL's tracking parameters (`CAMPAIGN_PARAMS`, first usable one): "" when
    Meta left the `{{campaign.name}}` placeholder unfilled or the value only names the platform."""
    return _first_value(url, CAMPAIGN_PARAMS, lambda v: v.lower() not in GENERIC_SOURCES)


def destination(url: str) -> str:
    """The destination a landing URL searches for (`DESTINATION_PARAMS`, first one set and not a placeholder)."""
    return _first_value(url, DESTINATION_PARAMS, lambda v: True)


def _host(url: str) -> str:
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return ""
    host = host.lower().removeprefix("www.")
    return host if _DOMAIN.fullmatch(host) else ""


def landing_domain(url: str, caption: str = "") -> str:
    """The landing URL's host, lowercased and without `www.`. Without a usable link (none, or a bare placeholder),
    the caption's domain when the caption is one (Meta shows the domain there, e.g. `MYSTICALTRIP.COM`)."""
    if host := _host(url):
        return host
    text = caption.strip()
    if not text:
        return ""
    return _host(text if "://" in text else f"http://{text}")
