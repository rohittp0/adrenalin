import pytest

from adrenalin.tools.meta_ad_library.landing import campaign_name, destination, landing_domain


@pytest.mark.parametrize("url, name", [
    ("https://smartstayfinder.com/?destination=Paris&trafficSource=PRA_CHT_MAL_USA", "PRA_CHT_MAL_USA"),
    ("https://x.com/?trafficSource=3_Kes_DHF_Homepage", "3_Kes_DHF_Homepage"),
    # utm_campaign comes first, then trafficSource, utm_source, campaign
    ("https://x.com/?utm_source=Spring_Sale&utm_campaign=Hotels_US", "Hotels_US"),
    ("https://x.com/?campaign=Late&utm_source=Early", "Early"),
    ("https://x.com/?campaign=Only_This", "Only_This"),
    # a generic platform value is no name: the next parameter is tried
    ("https://x.com/?utm_source=facebook&trafficSource=PRA_SSF_NEWYORK_US", "PRA_SSF_NEWYORK_US"),
    ("https://x.com/?utm_campaign=FB&utm_source=Instagram&campaign=audience_network", ""),
    ("https://x.com/?utm_source=an&campaign=MSG", ""),
    # an unfilled placeholder is no name, literal or URL-encoded
    ("https://x.com/?trafficSource=%7B%7Bcampaign.name%7D%7D", ""),
    ("https://x.com/?utm_campaign={{campaign.name}}&destination=Paris", ""),
    ("https://x.com/?utm_source=%7B%7Bcampaign.name%7D%7D&trafficSource=WAHSD_PG_J14_K", "WAHSD_PG_J14_K"),
    # URL-decoded, first value of a repeated parameter
    ("https://x.com/?utm_campaign=Summer%20Deals%2B&utm_campaign=Other", "Summer Deals+"),
    ("https://x.com/?utm_campaign=&trafficSource=Next", "Next"),
    ("https://x.com/", ""),
    ("", ""),
])
def test_campaign_name(url, name):
    assert campaign_name(url) == name


@pytest.mark.parametrize("url, dest", [
    ("https://smartstayfinder.com/?destination=Vienna,%20Austria&trafficSource=x", "Vienna, Austria"),
    ("https://perfecthoteldeals.com/hotel/?destinations=Bangkok&trafficSource=x", "Bangkok"),
    ("https://x.com/?q=Tokyo%2C+Japan", "Tokyo, Japan"),
    # destination, then destinations, then q
    ("https://x.com/?q=Rome&destinations=Oslo&destination=Paris", "Paris"),
    ("https://x.com/?q=Rome&destinations=Oslo", "Oslo"),
    # a placeholder (or an empty value) is skipped for the next parameter
    ("https://x.com/?destination=%7B%7Bproduct.city%7D%7D", ""),
    ("https://x.com/?destination={{product.city}}&q=Rome", "Rome"),
    ("https://x.com/?destination=&q=Rome", "Rome"),
    ("https://x.com/?trafficSource=x", ""),
    ("", ""),
])
def test_destination(url, dest):
    assert destination(url) == dest


@pytest.mark.parametrize("url, caption, domain", [
    ("https://www.SmartStayFinder.com/?destination=Paris", "", "smartstayfinder.com"),
    ("http://play.google.com/store/apps/details?id=com.makemytrip", "play.google.com", "play.google.com"),
    ("https://wwwhotels.com/", "", "wwwhotels.com"),
    # no link: the caption, when it is a domain
    ("", "MYSTICALTRIP.COM", "mysticaltrip.com"),
    ("", "www.hotelsearchdeals.com", "hotelsearchdeals.com"),
    ("", "https://Tripsholic.com/", "tripsholic.com"),
    ("", "Book your stay today", ""),
    ("", "Hotels. Cheap.", ""),
    ("", "", ""),
    # a link without a host (a bare placeholder) falls back to the caption too
    ("{{product.url}}", "perfectstayfinder.com", "perfectstayfinder.com"),
    ("{{product.url}}", "", ""),
])
def test_landing_domain(url, caption, domain):
    assert landing_domain(url, caption) == domain
