"""POST /api/signin-link: the branded, self-sent email-link sign-in.

We mint the link server-side (Firebase sends nothing) and deliver it
through Resend. The endpoint emails an address the caller types, so the
abuse caps are the point of most of these tests.
"""
import pytest
from starlette.testclient import TestClient

from ca_roads_demo import app as demo_app
from ca_roads_demo import watch


@pytest.fixture()
def client(monkeypatch):
    # The shared rate-limiter is reset by the autouse conftest fixture.
    # Reset the in-process abuse throttle state between tests.
    monkeypatch.setattr(demo_app, "_signin_email_hits", {})
    monkeypatch.setattr(demo_app, "_signin_ip_hits", {})
    monkeypatch.setattr(demo_app, "_signin_global_hits", [])

    sent = []

    async def fake_email(to_email, subject, html, text, reply_to=None):
        sent.append({"to": to_email, "subject": subject, "html": html})
        return True

    def fake_link(email):
        return "https://ca-roads-mcp.firebaseapp.com/__/auth/action?oobCode=x&mode=signIn"

    monkeypatch.setattr(watch, "_email_alert", fake_email)
    monkeypatch.setattr(watch, "generate_signin_link", fake_link)
    c = TestClient(demo_app.app)
    c.sent = sent
    return c


def test_valid_request_mints_and_sends(client):
    r = client.post("/api/signin-link",
                    data={"email": "a@b.co", "website": ""})
    assert r.status_code == 200 and "inbox" in r.text.lower()
    assert client.sent and client.sent[0]["to"] == "a@b.co"
    assert "Sign in to CommuteScout" in client.sent[0]["subject"]
    # The minted link must be in the email body.
    assert "oobCode=x" in client.sent[0]["html"]


def test_honeypot_sends_nothing_but_looks_successful(client):
    r = client.post("/api/signin-link",
                    data={"email": "bot@b.co", "website": "filled"})
    assert r.status_code == 200
    assert not client.sent


def _fresh_caps(monkeypatch, global_cap):
    monkeypatch.setattr(demo_app, "_signin_email_hits", {})
    monkeypatch.setattr(demo_app, "_signin_ip_hits", {})
    monkeypatch.setattr(demo_app, "_signin_global_hits", [])
    monkeypatch.setattr(demo_app, "_SIGNIN_GLOBAL_HOUR", global_cap)
    monkeypatch.setattr(demo_app, "_SIGNIN_NEW_HOUR", global_cap)


def test_flooding_the_tables_does_not_reset_a_victims_cap(monkeypatch):
    """Spraying thousands of throwaway addresses used to clear every
    counter at once, handing a bomber a fresh per-victim budget."""
    _fresh_caps(monkeypatch, 10**6)
    for _ in range(demo_app._SIGNIN_PER_EMAIL_HOUR):
        assert demo_app._signin_allowed("victim@x.co", "1.1.1.1")
    for i in range(6000):
        demo_app._signin_allowed(f"spray{i}@x.co", f"10.0.{i // 250}.{i % 250}")
    assert not demo_app._signin_allowed("victim@x.co", "2.2.2.2")


def test_global_hourly_ceiling(monkeypatch):
    """Many addresses from many sources still stop at a site-wide cap,
    which bounds what the sender domain can be made to emit."""
    _fresh_caps(monkeypatch, 3)
    assert all(demo_app._signin_allowed(f"u{i}@x.co", f"9.9.9.{i}")
               for i in range(3))
    assert not demo_app._signin_allowed("u9@x.co", "9.9.9.9")


def test_part_of_the_ceiling_is_kept_for_existing_accounts(monkeypatch):
    """A spray of made-up addresses stops early; a real user still gets in."""
    _fresh_caps(monkeypatch, 3)
    monkeypatch.setattr(demo_app, "_SIGNIN_NEW_HOUR", 2)
    assert demo_app._signin_allowed("a@x.co", "9.9.9.1")
    assert demo_app._signin_allowed("b@x.co", "9.9.9.2")
    assert not demo_app._signin_allowed("c@x.co", "9.9.9.3")
    assert demo_app._signin_allowed("me@x.co", "9.9.9.4", known=True)
    assert not demo_app._signin_allowed("you@x.co", "9.9.9.5", known=True)


def test_the_account_lookup_only_runs_near_the_cap(client, monkeypatch):
    looked = []

    class Store:
        async def has_user_email(self, email):
            looked.append(email)
            return True

    monkeypatch.setattr(watch, "get_store", lambda: Store())
    monkeypatch.setattr(demo_app, "_SIGNIN_NEW_HOUR", 1)
    r = client.post("/api/signin-link", data={"email": "a@b.co", "website": ""})
    assert r.status_code == 200 and looked == []
    r = client.post("/api/signin-link", data={"email": "c@d.co", "website": ""})
    assert r.status_code == 200 and looked == ["c@d.co"]


def test_new_and_known_addresses_answer_the_same_past_the_share(client, monkeypatch):
    """Once new addresses have used their share, an address with no account
    gets the normal success text and no email. A 429 there would show a
    prober which addresses have accounts."""
    class Store:
        async def has_user_email(self, email):
            return email == "me@d.co"

    monkeypatch.setattr(watch, "get_store", lambda: Store())
    monkeypatch.setattr(demo_app, "_SIGNIN_NEW_HOUR", 1)
    r = client.post("/api/signin-link", data={"email": "a@b.co", "website": ""})
    assert r.status_code == 200 and len(client.sent) == 1
    new = client.post("/api/signin-link", data={"email": "who@d.co", "website": ""})
    known = client.post("/api/signin-link", data={"email": "me@d.co", "website": ""})
    assert (new.status_code, new.text) == (known.status_code, known.text) == (
        200, "Check your inbox for a sign-in link.")
    assert len(client.sent) == 2


def test_invalid_email_rejected(client):
    r = client.post("/api/signin-link",
                    data={"email": "notanemail", "website": ""})
    assert r.status_code == 400
    assert not client.sent


def test_per_email_cap_blocks_bombing_one_victim(client):
    # The victim's address, sprayed. After the per-email cap it must 429
    # even though each request could come from a fresh IP.
    ok = 0
    for i in range(_cap := demo_app._SIGNIN_PER_EMAIL_HOUR + 3):
        r = client.post("/api/signin-link",
                        data={"email": "victim@b.co", "website": ""},
                        headers={"x-forwarded-for": f"9.9.9.{i}"})
        ok += r.status_code == 200
    assert ok == demo_app._SIGNIN_PER_EMAIL_HOUR
    assert len(client.sent) == demo_app._SIGNIN_PER_EMAIL_HOUR


def test_blocked_victim_does_not_burn_the_ip_budget(client):
    # Spray the victim past their cap from one IP, then that IP requests a
    # link to its OWN address: it must still work (the blocked victim
    # attempts did not consume this IP's budget).
    for _ in range(demo_app._SIGNIN_PER_EMAIL_HOUR + 2):
        client.post("/api/signin-link",
                    data={"email": "victim@b.co", "website": ""},
                    headers={"x-forwarded-for": "5.5.5.5"})
    client.sent.clear()
    r = client.post("/api/signin-link",
                    data={"email": "self@b.co", "website": ""},
                    headers={"x-forwarded-for": "5.5.5.5"})
    assert r.status_code == 200 and client.sent


def test_link_generation_failure_is_503(client, monkeypatch):
    monkeypatch.setattr(watch, "generate_signin_link", lambda e: None)
    r = client.post("/api/signin-link",
                    data={"email": "a@b.co", "website": ""})
    assert r.status_code == 503
    assert not client.sent


def test_send_failure_is_502(client, monkeypatch):
    async def fail_email(*a, **k):
        return False
    monkeypatch.setattr(watch, "_email_alert", fail_email)
    r = client.post("/api/signin-link",
                    data={"email": "a@b.co", "website": ""})
    assert r.status_code == 502


def test_generate_signin_link_never_raises(monkeypatch):
    # google.auth.default failing (no ADC locally) must yield None, not
    # an exception into the request path.
    import ca_roads_demo.watch as w

    def boom(*a, **k):
        raise RuntimeError("no ADC")

    monkeypatch.setattr("google.auth.default", boom)
    assert w.generate_signin_link("a@b.co") is None


# --- Turnstile. Required when TURNSTILE_SECRET_KEY is set (production);
# checked before any cap, so failed checks never use up anyone's share. ---

def test_turnstile_missing_token_rejected_and_no_cap_used(client, monkeypatch):
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "sk-test")
    called = []

    async def fake_verify(secret, token, ip, expected_action=None):
        called.append(token)
        return True
    monkeypatch.setattr(demo_app, "_turnstile_verify", fake_verify)
    r = client.post("/api/signin-link", data={"email": "a@b.co", "website": ""})
    assert r.status_code == 403
    assert not client.sent and not called
    assert not demo_app._signin_global_hits
    assert not demo_app._signin_ip_hits and not demo_app._signin_email_hits


def test_turnstile_failed_token_rejected(client, monkeypatch):
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "sk-test")

    async def fake_verify(secret, token, ip, expected_action=None):
        return False
    monkeypatch.setattr(demo_app, "_turnstile_verify", fake_verify)
    for _ in range(demo_app._SIGNIN_PER_IP_HOUR + 2):
        r = client.post("/api/signin-link",
                        data={"email": "a@b.co", "website": "",
                              "cf-turnstile-response": "bad"})
        assert r.status_code == 403
    assert not client.sent and not demo_app._signin_global_hits


def test_turnstile_pass_sends_with_signin_action(client, monkeypatch):
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "sk-test")
    seen = {}

    async def fake_verify(secret, token, ip, expected_action=None):
        seen.update(token=token, action=expected_action)
        return True
    monkeypatch.setattr(demo_app, "_turnstile_verify", fake_verify)
    r = client.post("/api/signin-link",
                    data={"email": "a@b.co", "website": "",
                          "cf-turnstile-response": "good"})
    assert r.status_code == 200 and client.sent
    assert seen == {"token": "good", "action": "signin"}


def test_production_without_secret_refuses(client, monkeypatch):
    monkeypatch.delenv("TURNSTILE_SECRET_KEY", raising=False)
    monkeypatch.setattr(demo_app, "_is_production", lambda: True)
    r = client.post("/api/signin-link", data={"email": "a@b.co", "website": ""})
    assert r.status_code == 503 and not client.sent


def test_both_signin_pages_render_the_check():
    from pathlib import Path
    static = Path(demo_app.__file__).parent / "static"
    # /map loads the same sign-in module as /watch, so both need the box.
    for page in ("watch.html", "map.html"):
        assert (static / page).read_text().count('id="signincheck"') == 1, page
    js = (static / "watch-app.js").read_text()
    assert "cf-turnstile-response" in js and "action: 'signin'" in js
