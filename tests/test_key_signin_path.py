"""Getting an API key: every pointer leads to the keys panel, and the
access-code card (a different feature) never looks like a dead end."""

import re
from pathlib import Path

from ca_roads_mcp import connect, ratelimit

ROOT = Path(__file__).parent.parent
STATIC = ROOT / "src" / "ca_roads_demo" / "static"
MAP = (STATIC / "map.html").read_text(encoding="utf-8")
WATCH = (STATIC / "watch.html").read_text(encoding="utf-8")
APP = (STATIC / "map-app.js").read_text(encoding="utf-8")
KEYS_URL = "https://commutescout.com/map?settings=keys"


def test_every_hint_links_straight_to_the_keys_panel():
    assert ratelimit.KEY_PAGE == connect.KEY_PAGE == KEYS_URL
    assert KEYS_URL in ratelimit.KEY_STEPS
    docs = (ROOT / "docs" / "mcp.md").read_text(encoding="utf-8")
    assert ratelimit.KEY_STEPS in docs
    assert "open Settings" not in docs + ratelimit.KEY_STEPS
    assert "get('settings') === 'keys'" in APP


def test_settings_and_the_code_card_both_lead_to_keys():
    settings = MAP[MAP.index('id="pane-settings"'):MAP.index('id="pane-keys"')]
    assert 'id="settingskeys"' in settings
    gate = MAP[MAP.index('id="gate"'):MAP.index('id="appzone"')]
    assert 'id="gatekeys"' in gate
    gate = WATCH[WATCH.index('id="gate"'):WATCH.index('id="appzone"')]
    assert 'href="/map?settings=keys"' in gate
    assert "['settingskeys', 'gatekeys']" in APP


def test_signing_in_for_a_key_returns_to_the_keys():
    module = (STATIC / "watch-app.js").read_text(encoding="utf-8")
    assert "new CustomEvent('cs-account')" in module
    assert "if (keysAfterSignin) runAction('keys');" in APP


def test_analytics_loads_for_people_and_not_for_crawlers():
    js = (STATIC / "analytics.js").read_text(encoding="utf-8")
    skip = re.compile(re.search(r"/(\(\^.*?)/i\.test", js).group(1), re.I)
    for ua in (
        "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; bingbot/2.0; "
        "+http://www.bing.com/bingbot.htm) Chrome/116.0.1938.76 Safari/537.36",
        "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; AzureAI-SearchBot/1.0;",
    ):
        assert skip.search(ua)
    for ua in (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/159.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Linux; Android 13; CUBOT NOTE 50) AppleWebKit/537.36 Chrome/159.0.0.0 "
        "Mobile Safari/537.36",
    ):
        assert not skip.search(ua)
    for page in ("map.html", "watch.html", "trip.html", "admin.html"):
        text = (STATIC / page).read_text(encoding="utf-8")
        assert "/static/analytics.js" in text and "beacon.min.js" not in text
