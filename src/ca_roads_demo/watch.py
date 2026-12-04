"""Watch areas: sign in, get approved, draw an area, get alerted.

Access model (premium trial): anyone can create an account (Firebase
Identity Platform: Google sign-in or email link), but the watch feature
only unlocks for approved users. Approval comes from redeeming an invite
code or from an admin flipping the user on in /admin. Nothing here
depends on code secrecy: ID tokens are verified server-side against
Google's published certificates, Firestore is reached only from this
server, and the only secrets (VAPID key, Resend key) live in Secret
Manager.

Storage is Firestore. Clients never talk to Firestore directly, so the
database has no client rules surface at all.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import secrets as pysecrets
import time
from datetime import UTC, datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse

from ca_roads import apikeys, flare
from ca_roads.feeds import lcs as lcs_feed
from ca_roads_demo import lanecount, staticmap_sig
from ca_roads_demo import watch_filters as wf
from ca_roads_mcp import server as tools

PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT", "ca-roads-mcp")
ISSUER = f"https://securetoken.google.com/{PROJECT}"

log = logging.getLogger(__name__)
CERTS_URL = ("https://www.googleapis.com/robot/v1/metadata/x509/"
             "securetoken@system.gserviceaccount.com")
FIREBASE_API_KEY = os.environ.get(
    "FIREBASE_API_KEY", "AIzaSyAUFKclbyETTzgYmnNFqIB-CwoKFkoyv-Q")
FIREBASE_APP_ID = os.environ.get(
    "FIREBASE_APP_ID", "1:15002631928:web:25ce2ed159cda9ea35050d")
ADMIN_EMAILS = {
    e.strip().lower()
    for e in os.environ.get("ADMIN_EMAILS", "").split(",")
    if e.strip()
}
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "https://commutescout.com")
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
ALERT_FROM_EMAIL = os.environ.get("ALERT_FROM_EMAIL", "")
# OIDC audience + caller for the Cloud Scheduler push. Empty disables the
# scheduler path (admins can still trigger checks from /admin).
CHECKER_AUDIENCE = os.environ.get("CHECKER_AUDIENCE", "")
CHECKER_SA = os.environ.get("CHECKER_SA", "").lower()

# Trial limits: all in-process constants on purpose (max-instances 1).
MAX_WATCHES = 5
MAX_PUSH_SUBS = 5
MAX_RADIUS_KM = 65.0
MIN_RADIUS_KM = 1.0
MAX_POLY_POINTS = 20
MAX_ROUTE_POINTS = 80
MAX_ROUTE_KM = 800.0
MIN_BUFFER_KM = 1.0
MAX_BUFFER_KM = 12.0
# Free-tier size caps: the numbers a free account actually gets, sitting
# inside the technical ceilings above. Approved values: 3 watch areas,
# a 25 mi circle radius (40.2 km), a 2,000 sq mi polygon (5,180 sq km),
# a 250 mi route (402 km), and a 2 mi route buffer (3.2 km).
FREE_MAX_WATCHES = 3
FREE_MAX_RADIUS_KM = 40.2
FREE_MAX_POLYGON_SQ_KM = 5180.0
FREE_MAX_ROUTE_KM = 402.0
FREE_MAX_BUFFER_KM = 3.2
# Stops on a route watch, start and end included. The route planner
# (/api/route) takes 2 to 8 locations per request, so 8 is what one
# drawn route can be built from; the page states it, the API enforces it.
MAX_ROUTE_STOPS = 8
# Weather alerts are asked of the National Weather Service per point;
# a watch is sampled at this many points at most, per check.
MAX_WEATHER_POINTS = 7
MAX_ALERTS_PER_WATCH_CYCLE = 8
MAX_SEEN_IDS = 1500
# An event id stays in seen-state this long after vanishing from the
# feeds. CHP's mirrors flap (an incident disappears for a cycle and
# returns); replacing seen with "what is present now" re-alerted the
# same event on every flap. A genuine reopen after the grace window
# still alerts.
SEEN_GRACE_SECONDS = 6 * 3600
# When every channel tried for a watch fails (FCM or Resend down), its
# alerts are held back and tried again next cycle, this many times,
# before they are given up as seen. Kept in process: a restart only
# allows a few more tries.
MAX_DELIVERY_RETRIES = 3
_delivery_retries: dict[tuple[str, str], int] = {}
CA_LAT = (31.0, 43.5)
CA_LON = (-126.5, -112.5)
# Simplified California outline for watch geometry: generous into the
# Pacific (coastal-waters watches are fine) but tight along the Oregon,
# Nevada, Arizona, and Mexico lines - the old box check accepted Reno.
# [lat, lon] vertices, counterclockwise.
CA_BOUNDARY = [
    [42.0, -125.5], [42.0, -120.0], [39.0, -120.0], [35.0, -114.6],
    [34.3, -114.1], [33.0, -114.5], [32.5, -114.5], [32.5, -117.3],
    [31.8, -118.5], [32.5, -119.8], [33.8, -121.3], [36.3, -123.3],
    [39.0, -125.0],
]
WATCH_KINDS = wf.KIND_IDS
MAX_BODY_BYTES = 64 * 1024  # every JSON body we accept is far smaller
# Firestore document ids we mint are URL-safe tokens; reject anything
# else on the path so a crafted id can never reach the client library.
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
# Web push endpoints must belong to a real push service. This blocks
# the SSRF where an approved account registers an endpoint pointing at
# internal infrastructure and the checker POSTs to it.
_PUSH_HOST_RE = re.compile(
    r"^("
    r"fcm\.googleapis\.com|"                 # FCM (Chrome/Android)
    r"([a-z0-9-]+\.)?push\.apple\.com|"     # Apple (web.push.apple.com)
    r"[a-z0-9-]+\.notify\.windows\.com|"    # Windows (WNS)
    r"([a-z0-9-]+\.)?push\.services\.mozilla\.com"  # Firefox autopush
    r")$", re.I)


def valid_push_endpoint(url: str) -> bool:
    try:
        u = urlparse(url)
    except ValueError:
        return False
    if u.scheme != "https" or not u.hostname:
        return False
    host = u.hostname
    if not _PUSH_HOST_RE.match(host):
        return False
    # Belt and suspenders: never a literal private/loopback/link-local
    # IP even if it somehow matched (it will not, but defense in depth).
    try:
        ip = ipaddress.ip_address(host)
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved):
            return False
    except ValueError:
        pass
    return True


def clean_text(value: str, limit: int) -> str:
    """User-supplied text that reaches emails, pushes, or the sign
    board: strip control characters (header/board injection) and cap."""
    return re.sub(r"[\x00-\x1f\x7f]", " ", str(value or "")).strip()[:limit]


# ---------------------------------------------------------------- tokens

_cert_cache: dict = {"exp": 0.0, "certs": None}
_scheduler_check_lock = asyncio.Lock()


async def _google_certs() -> dict:
    now = time.monotonic()
    if _cert_cache["certs"] is None or now > _cert_cache["exp"]:
        road = tools.get_road()
        resp = await road.client.get(CERTS_URL, timeout=10)
        resp.raise_for_status()
        _cert_cache["certs"] = resp.json()
        _cert_cache["exp"] = now + 45 * 60
    return _cert_cache["certs"]


async def verify_user(request: Request) -> dict | None:
    """Verify the Firebase ID token in Authorization: Bearer.

    Returns the claims dict, or None when missing/invalid. Signature,
    expiry, and audience are checked by google.auth.jwt against Google's
    x509 certs; issuer and subject are checked here.
    """
    header = request.headers.get("authorization") or ""
    if not header.startswith("Bearer "):
        return None
    token = header[7:].strip()
    if not token:
        return None
    try:
        from google.auth import jwt as gjwt

        claims = gjwt.decode(token, certs=await _google_certs(),
                             audience=PROJECT)
    except Exception:  # noqa: BLE001 - any bad token is just "no"
        return None
    if claims.get("iss") != ISSUER or not claims.get("sub"):
        return None
    return claims


def is_admin(claims: dict) -> bool:
    return (bool(claims.get("email_verified"))
            and (claims.get("email") or "").lower() in ADMIN_EMAILS)


async def verify_scheduler(request: Request) -> bool:
    """Accept the Cloud Scheduler OIDC push (audience + caller checked)."""
    if not CHECKER_AUDIENCE or not CHECKER_SA:
        return False
    header = request.headers.get("authorization") or ""
    if not header.startswith("Bearer "):
        return False

    def _check(token: str) -> bool:
        try:
            from google.auth.transport import requests as gadc
            from google.oauth2 import id_token as gidt

            info = gidt.verify_oauth2_token(
                token, gadc.Request(), audience=CHECKER_AUDIENCE)
            if (info.get("email") or "").lower() == CHECKER_SA:
                return True
            log.warning("scheduler: token caller %r != CHECKER_SA",
                        info.get("email"))
            return False
        except Exception:
            # A bad scheduler credential (expired cert, wrong audience,
            # clock skew) silently kills every alert cycle otherwise.
            log.exception("scheduler: OIDC token verification failed")
            return False

    return await asyncio.to_thread(_check, header[7:].strip())


# ---------------------------------------------------------------- VAPID

_vapid: dict = {"raw": None, "public": None}


def vapid_keys() -> tuple[str | None, str | None]:
    """(raw_private_b64url, public_b64url) derived from the PEM in
    VAPID_PRIVATE_KEY, or (None, None) when unset (push disabled)."""
    if _vapid["raw"] is None:
        pem = os.environ.get("VAPID_PRIVATE_KEY", "")
        if "BEGIN" not in pem:
            return None, None
        from cryptography.hazmat.primitives import serialization
        from py_vapid import Vapid, b64urlencode

        v = Vapid.from_pem(pem.encode())
        _vapid["raw"] = b64urlencode(
            v.private_key.private_numbers().private_value.to_bytes(32, "big"))
        _vapid["public"] = b64urlencode(
            v.public_key.public_bytes(
                serialization.Encoding.X962,
                serialization.PublicFormat.UncompressedPoint))
    return _vapid["raw"], _vapid["public"]


# ---------------------------------------------------------------- store

class FirestoreStore:
    """Thin Firestore wrapper; tests swap in an in-memory twin."""

    def __init__(self) -> None:
        from google.cloud import firestore

        self.db = firestore.AsyncClient(project=PROJECT)

    async def get_user(self, uid: str) -> dict | None:
        snap = await self.db.collection("watch_users").document(uid).get()
        return snap.to_dict() if snap.exists else None

    async def upsert_user(self, uid: str, data: dict) -> None:
        await self.db.collection("watch_users").document(uid).set(
            data, merge=True)

    async def has_user_email(self, email: str) -> bool:
        """Whether anyone has signed in with this (lowercased) address."""
        q = self.db.collection("watch_users").where(
            "email", "==", email.lower()).limit(1)
        return bool(await q.get())

    async def list_users(self) -> list[dict]:
        out = []
        async for snap in self.db.collection("watch_users").stream():
            d = snap.to_dict()
            d["uid"] = snap.id
            out.append(d)
        return out

    async def get_code(self, code: str) -> dict | None:
        snap = await self.db.collection("watch_codes").document(code).get()
        return snap.to_dict() if snap.exists else None

    async def upsert_code(self, code: str, data: dict) -> None:
        await self.db.collection("watch_codes").document(code).set(
            data, merge=True)

    async def increment_code_use(self, code: str) -> None:
        from google.cloud import firestore

        await self.db.collection("watch_codes").document(code).update(
            {"uses": firestore.Increment(1)})

    async def list_codes(self) -> list[dict]:
        out = []
        async for snap in self.db.collection("watch_codes").stream():
            d = snap.to_dict()
            d["code"] = snap.id
            out.append(d)
        return out

    async def list_watches(self, uid: str | None = None) -> list[dict]:
        from google.cloud.firestore_v1 import FieldFilter

        query = self.db.collection("watches")
        if uid is not None:
            query = query.where(filter=FieldFilter("uid", "==", uid))
        out = []
        async for snap in query.stream():
            d = snap.to_dict()
            d["id"] = snap.id
            out.append(d)
        return out

    async def create_watch(self, data: dict) -> str:
        ref = self.db.collection("watches").document()
        await ref.set(data)
        return ref.id

    async def get_watch(self, watch_id: str) -> dict | None:
        snap = await self.db.collection("watches").document(watch_id).get()
        return snap.to_dict() if snap.exists else None

    async def delete_user(self, uid: str) -> None:
        await self.db.collection("watch_users").document(uid).delete()

    async def update_watch(self, watch_id: str, data: dict) -> None:
        await self.db.collection("watches").document(watch_id).set(
            data, merge=True)

    async def update_watch_if_exists(self, watch_id: str, data: dict) -> bool:
        """Merge ``data`` into a watch that still exists; False when it
        is gone. The checker writes with this, never ``update_watch``:
        set-with-merge would recreate a watch deleted mid-cycle."""
        from google.api_core.exceptions import NotFound

        try:
            await self.db.collection("watches").document(watch_id).update(data)
        except NotFound:
            return False
        return True

    async def delete_watch(self, watch_id: str) -> None:
        await self.db.collection("watches").document(watch_id).delete()
        await self.db.collection("watch_state").document(watch_id).delete()

    async def list_push_subs(self, uid: str) -> list[dict]:
        from google.cloud.firestore_v1 import FieldFilter

        out = []
        async for snap in (self.db.collection("watch_pushsubs")
                           .where(filter=FieldFilter("uid", "==", uid))
                           .stream()):
            d = snap.to_dict()
            d["id"] = snap.id
            out.append(d)
        return out

    async def upsert_push_sub(self, sub_id: str, data: dict) -> None:
        await self.db.collection("watch_pushsubs").document(sub_id).set(data)

    async def delete_push_sub(self, sub_id: str) -> None:
        await self.db.collection("watch_pushsubs").document(sub_id).delete()

    async def create_trip(self, trip_id: str, data: dict) -> None:
        await self.db.collection("trips").document(trip_id).set(data)

    async def get_trip(self, trip_id: str) -> dict | None:
        snap = await self.db.collection("trips").document(trip_id).get()
        return snap.to_dict() if snap.exists else None

    async def get_seen(self, watch_id: str):
        """None means the watch has never completed a cycle. Returns a
        dict of id -> last-seen epoch; legacy list documents (pre
        grace-window) surface as-is and the checker normalizes."""
        snap = await self.db.collection("watch_state").document(watch_id).get()
        if not snap.exists:
            return None
        raw = (snap.to_dict() or {}).get("seen", [])
        if isinstance(raw, dict):
            out = {}
            for k, v in raw.items():
                with contextlib.suppress(TypeError, ValueError):
                    out[k] = float(v)
            return out
        return set(raw)

    async def set_seen(self, watch_id: str, seen) -> None:
        if isinstance(seen, dict):
            top = dict(sorted(seen.items(),
                              key=lambda kv: -kv[1])[:MAX_SEEN_IDS])
        else:
            now_ts = time.time()
            top = {i: now_ts for i in sorted(seen)[-MAX_SEEN_IDS:]}
        await self.db.collection("watch_state").document(watch_id).set(
            {"seen": top, "updated_at": datetime.now(UTC).isoformat()})

    async def get_meta(self, key: str) -> dict | None:
        """A small shared document under watch_meta (the learned
        report-type catalog)."""
        snap = await self.db.collection("watch_meta").document(key).get()
        return snap.to_dict() if snap.exists else None

    async def set_meta(self, key: str, data: dict) -> None:
        await self.db.collection("watch_meta").document(key).set(data)

    async def get_mail_doc(self, name: str) -> dict | None:
        """A document under mailroom (the contact mailbox's connection,
        settings and recent activity; see mailroom.py)."""
        snap = await self.db.collection("mailroom").document(name).get()
        return snap.to_dict() if snap.exists else None

    async def set_mail_doc(self, name: str, data: dict) -> None:
        await self.db.collection("mailroom").document(name).set(data)

    async def add_waitlist_email(self, email: str) -> bool:
        """Store a Pro-waitlist signup. Returns False when the address
        is already on the list. Document id is the sha256 hex digest of
        the lowercased address, not the address itself: an email local
        part may legally contain "/", which Firestore treats as a path
        separator, so a raw address as the id either raises on one
        slash or silently nests a sub-document on two. Hashing keeps
        every legal address as one flat document under "waitlist" and
        still dedupes identically on resubmission; the lowercased
        address itself is kept in the stored "email" field."""
        from google.cloud import firestore

        key = email.lower()
        doc_id = hashlib.sha256(key.encode()).hexdigest()
        doc = self.db.collection("waitlist").document(doc_id)
        if (await doc.get()).exists:
            return False
        await doc.set({"email": key,
                       "added": firestore.SERVER_TIMESTAMP})
        return True

    async def list_waitlist(self) -> list[dict]:
        """Every Pro-waitlist signup, for the admin viewer. The doc id
        is the sha256 hash from add_waitlist_email, not user-facing, so
        it is not attached to the returned dicts (unlike list_users'
        uid or list_codes' code)."""
        out = []
        async for snap in self.db.collection("waitlist").stream():
            out.append(snap.to_dict())
        return out


_store: FirestoreStore | None = None


def get_store() -> FirestoreStore:
    global _store
    if _store is None:
        _store = FirestoreStore()
    return _store


# ---------------------------------------------------------------- geometry

def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = (math.sin(dp / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2)
    return 2 * r * math.asin(math.sqrt(a))


def point_in_polygon(lat: float, lon: float, points: list[list[float]]) -> bool:
    """Ray casting over [lat, lon] vertex pairs."""
    inside = False
    n = len(points)
    j = n - 1
    for i in range(n):
        yi, xi = points[i]
        yj, xj = points[j]
        if ((xi > lon) != (xj > lon)) and (
                lat < (yj - yi) * (lon - xi) / ((xj - xi) or 1e-12) + yi):
            inside = not inside
        j = i
    return inside


def polygon_area_sq_km(points: list) -> float:
    """Approximate polygon area from [lat, lon] pairs. Planar shoelace
    on a locally scaled grid; plenty accurate at watch-area sizes."""
    if len(points) < 3:
        return 0.0
    lat0 = sum(p[0] for p in points) / len(points)
    kx = 111.32 * math.cos(math.radians(lat0))   # km per degree lon
    ky = 110.57                                   # km per degree lat
    xs = [(p[1] * kx, p[0] * ky) for p in points]
    s = 0.0
    for (x1, y1), (x2, y2) in zip(xs, xs[1:] + xs[:1], strict=True):
        s += x1 * y2 - x2 * y1
    return abs(s) / 2.0


def _point_to_segment_km(lat, lon, a, b) -> float:
    kx = math.cos(math.radians(lat)) * 111.32
    ky = 110.57
    ax, ay = (a[1] - lon) * kx, (a[0] - lat) * ky
    bx, by = (b[1] - lon) * kx, (b[0] - lat) * ky
    dx, dy = bx - ax, by - ay
    seg2 = dx * dx + dy * dy
    t = 0.0 if seg2 == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / seg2))
    px, py = ax + t * dx, ay + t * dy
    return math.hypot(px, py)


def route_distance_km(points: list, lat: float, lon: float) -> float:
    """Distance from a point to the nearest segment of a route."""
    pairs = [[p["lat"], p["lon"]] if isinstance(p, dict) else p
             for p in points]
    if len(pairs) == 1:
        return haversine_km(pairs[0][0], pairs[0][1], lat, lon)
    return min(_point_to_segment_km(lat, lon, pairs[i], pairs[i + 1])
               for i in range(len(pairs) - 1))


def watch_matches(watch: dict, lat: float, lon: float) -> bool:
    if not lat or not lon:
        return False
    if watch.get("type") == "route":
        pts = watch.get("points") or []
        if not pts:
            return False
        return (route_distance_km(pts, lat, lon)
                <= float(watch.get("buffer_km") or 3.0))
    if watch.get("type") == "polygon":
        pairs = [[p["lat"], p["lon"]] if isinstance(p, dict) else p
                 for p in (watch.get("points") or [])]
        return point_in_polygon(lat, lon, pairs)
    center = watch.get("center") or {}
    return haversine_km(center.get("lat", 0.0), center.get("lon", 0.0),
                        lat, lon) <= float(watch.get("radius_km") or 0)


# ---------------------------------------------------------------- helpers

def _err(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


async def _load_user(claims: dict) -> dict:
    """Fetch the user doc, creating a pending record on first sight."""
    store = get_store()
    uid = claims["sub"]
    user = await store.get_user(uid)
    if user is None:
        user = {
            "email": (claims.get("email") or "").lower(),
            "status": "pending",
            "created_at": datetime.now(UTC).isoformat(),
        }
        await store.upsert_user(uid, user)
        await _notify_admins_pending(user["email"])
    return user


# A new account can do nothing until an admin approves it, and people who
# sign in from the app have no invite code to redeem, so without a notice
# they wait until someone happens to open the admin page. One short email
# per new account, capped per day so a burst of sign-ups cannot flood the
# inbox; the rest still show on the admin page.
PENDING_NOTICES_DAILY = int(os.environ.get("PENDING_NOTICES_DAILY", "10"))
_pending_notices: list = ["", 0]  # [UTC day, sent that day]


async def _notify_admins_pending(email: str) -> None:
    if not email or email in ADMIN_EMAILS:
        return
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    if _pending_notices[0] != day:
        _pending_notices[:] = [day, 0]
    if _pending_notices[1] >= PENDING_NOTICES_DAILY:
        return
    _pending_notices[1] += 1
    subject = "CommuteScout: a new account is waiting for approval"
    text = (f"{email} signed in for the first time and is waiting for "
            "approval.\n\nApprove or revoke the account in the Users table "
            "on the admin page. Until then the account cannot create watch "
            "areas or get alerts.")
    import html as html_mod
    html = (f"<p><strong>{html_mod.escape(email)}</strong> signed in for the first time "
            "and is waiting for approval.</p><p>Approve or revoke the account "
            "in the Users table on the admin page. Until then the account "
            "cannot create watch areas or get alerts.</p>")
    for admin in sorted(ADMIN_EMAILS):
        try:
            await asyncio.wait_for(
                _email_alert(admin, subject, html, text), timeout=6)
        except Exception:  # noqa: BLE001 - a notice must never block sign-in
            log.warning("pending notice: could not email an admin")


def _approved(user: dict) -> bool:
    return user.get("status") == "approved"


async def _read_json(request: Request) -> dict | None:
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > MAX_BODY_BYTES:
        return None
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            return None
    try:
        data = json.loads(body) if body else None
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None


def _safe_id(value: str) -> str | None:
    return value if _ID_RE.match(value or "") else None


# ---------------------------------------------------------------- API

async def api_watch_config(_: Request) -> JSONResponse:
    """Public client bootstrap. The Firebase web config is public by
    design; access control happens server-side on every call."""
    _, public = vapid_keys()
    return JSONResponse({
        "firebase": {
            "apiKey": FIREBASE_API_KEY,
            "authDomain": f"{PROJECT}.firebaseapp.com",
            "projectId": PROJECT,
            "appId": FIREBASE_APP_ID,
        },
        "vapidPublicKey": public,
        "emailEnabled": bool(RESEND_API_KEY and ALERT_FROM_EMAIL),
        # The Terms/Privacy version the sign-in checkbox agrees to.
        "termsVersion": TERMS_VERSION,
        # Where a watch may be drawn. The page validates against this
        # instead of carrying its own copy of the outline.
        "coverage": {"california": CA_BOUNDARY,
                     "states": _coverage_areas()},
        # Every kind a watch can alert on, with its report types, so the
        # pages never carry their own copy of the list.
        "alertKinds": [
            {"id": k, "label": label, "hint": hint,
             "subtypes": [{"id": s, "label": sl} for s, sl in wf.SUBTYPES[k]]}
            for k, label, hint in wf.KINDS],
        "limits": {"watches": MAX_WATCHES, "radius_km": MAX_RADIUS_KM,
                   "polygon_points": MAX_POLY_POINTS,
                   "route_stops": MAX_ROUTE_STOPS,
                   "free_watches": FREE_MAX_WATCHES,
                   "free_radius_km": FREE_MAX_RADIUS_KM,
                   "free_polygon_sq_km": FREE_MAX_POLYGON_SQ_KM,
                   "free_route_km": FREE_MAX_ROUTE_KM,
                   "free_buffer_km": FREE_MAX_BUFFER_KM},
    })


# Checker bookkeeping on a watch document that the apps never need.
_PRIVATE_WATCH_FIELDS = ("quiet_held", "alerted")


def public_watch(w: dict) -> dict:
    return {k: v for k, v in w.items() if k not in _PRIVATE_WATCH_FIELDS}


async def api_watch_me(request: Request) -> JSONResponse:
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    user = await _load_user(claims)
    watches = []
    if _approved(user):
        watches = [public_watch(w) for w in await get_store().list_watches(claims["sub"])]
    return JSONResponse({
        "email": user.get("email"),
        "status": user.get("status"),
        "admin": is_admin(claims),
        "prefs": user.get("prefs") or {},
        "plugins": _plugins_of(user),
        "terms": _terms_of(user),
        "watches": watches,
    })


# ---------------------------------------------------------------- phones

FCM_URL = "https://fcm.googleapis.com/v1/projects/{project}/messages:send"
FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"


async def api_me_devices(request: Request) -> JSONResponse:
    """A phone registers its Firebase Cloud Messaging token (POST) or
    forgets it (DELETE). The token is stored like a web push subscription,
    so watch alerts and test pushes reach phones and browsers alike."""
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    body = await _read_json(request) or {}
    token = str(body.get("token") or "").strip()
    platform = str(body.get("platform") or "").strip().lower()
    if not (20 <= len(token) <= 4096) or platform not in ("ios", "android"):
        return _err("token and platform (ios or android) are required")
    store = get_store()
    sub_id = "fcm-" + hashlib.sha256(token.encode()).hexdigest()[:20]
    subs = await store.list_push_subs(claims["sub"])
    if request.method == "DELETE":
        # Only this account's own phone; another account's token is
        # answered the same way so the reply says nothing about it.
        if any(s["id"] == sub_id for s in subs):
            with contextlib.suppress(Exception):
                await store.delete_push_sub(sub_id)
        return JSONResponse({"ok": True})
    if len(subs) >= MAX_PUSH_SUBS and all(s["id"] != sub_id for s in subs):
        return _err("too many devices registered", 403)
    await store.upsert_push_sub(sub_id, {
        "uid": claims["sub"],
        "fcm": {"token": token, "platform": platform,
                "app_version": str(body.get("app_version") or "")[:40]},
        "created_at": datetime.now(UTC).isoformat(),
    })
    known = any(s["id"] == sub_id for s in subs)
    return JSONResponse({"ok": True, "devices": len(subs) + (0 if known else 1)})


def _fcm_access_token() -> str | None:
    """A bearer token for FCM from the service account Cloud Run runs as."""
    try:
        import google.auth
        from google.auth.transport.requests import Request as GRequest

        creds, _ = google.auth.default(scopes=[FCM_SCOPE])
        creds.refresh(GRequest())
        return creds.token
    except Exception:  # noqa: BLE001 - no credentials locally; pushes to phones are skipped
        return None


def _fcm_value(v) -> str:
    """FCM data values must be strings: objects ride as compact JSON
    (event_lane_layout), scalars as their text."""
    if isinstance(v, (dict, list)):
        return json.dumps(v, separators=(",", ":"))
    return str(v)


def _fcm_send(token: str, platform: str, payload: dict) -> bool:
    """One message to one phone; raises _GonePush when the token is dead."""
    bearer = _fcm_access_token()
    if not bearer:
        return False
    msg = {
        "token": token,
        "notification": {"title": payload.get("title") or "CommuteScout",
                         "body": payload.get("body") or ""},
        # FCM data values must be strings.
        "data": {"url": str(payload.get("url") or ""),
                 **{f"event_{k}": _fcm_value(v)
                    for k, v in (payload.get("event") or {}).items() if v is not None}},
        "android": {"priority": "high", "notification": {"channel_id": "alerts"}},
        "apns": {"payload": {"aps": {"sound": "default"}}},
    }
    r = httpx.post(FCM_URL.format(project=PROJECT), json={"message": msg},
                   headers={"Authorization": f"Bearer {bearer}"}, timeout=15)
    if r.status_code == 404 or (r.status_code == 400 and "UNREGISTERED" in r.text):
        raise _GonePush
    return r.status_code == 200


# ---------------------------------------------------------------- places

PLACE_KINDS = ("home", "work", "saved", "recent")
MAX_SAVED = 20
MAX_RECENTS = 20


def _clean_place(p) -> dict | None:
    if not isinstance(p, dict) or p.get("kind") not in PLACE_KINDS:
        return None
    try:
        lat, lon = float(p["lat"]), float(p["lon"])
        used = float(p.get("used_at") or 0)
    except (KeyError, TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    name = str(p.get("name") or "").strip()[:200]
    pid = str(p.get("id") or f"{p['kind']}:{lat:.5f},{lon:.5f}")[:80]
    return {"id": pid, "kind": p["kind"], "name": name, "lat": round(lat, 6), "lon": round(lon, 6),
            "used_at": used}


def merge_places(stored: list, incoming: list) -> list:
    """Union by id, the newer used_at wins; one Home and one Work (the
    newest); saved and recents capped, newest first. A client that pushes
    its whole list after pulling gets exactly this back, so two phones and
    the web converge without a deletion log: removing a place is pushing a
    list without it, and a stale device only wins if its copy is newer."""
    by_id: dict[str, dict] = {}
    for p in list(stored) + list(incoming):
        c = _clean_place(p)
        if c and (c["id"] not in by_id or c["used_at"] >= by_id[c["id"]]["used_at"]):
            by_id[c["id"]] = c
    out: list[dict] = []
    for kind in ("home", "work"):
        ones = sorted((p for p in by_id.values() if p["kind"] == kind), key=lambda p: -p["used_at"])
        out.extend(ones[:1])
    for kind, cap in (("saved", MAX_SAVED), ("recent", MAX_RECENTS)):
        ones = sorted((p for p in by_id.values() if p["kind"] == kind), key=lambda p: -p["used_at"])
        out.extend(ones[:cap])
    return out


async def api_me_places(request: Request) -> JSONResponse:
    """GET: the account's Home, Work, favorites and recent destinations.
    PUT {places: [...], replace?: bool}: merge (default) or replace, and
    return the merged list, so every device converges on one set."""
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    user = await _load_user(claims)
    stored = user.get("places") or []
    if request.method == "GET":
        return JSONResponse({"places": merge_places(stored, [])})
    body = await _read_json(request)
    if body is None or not isinstance(body.get("places"), list):
        return _err("places must be a list")
    if len(body["places"]) > 200:
        return _err("too many places")
    merged = merge_places([] if body.get("replace") else stored, body["places"])
    await get_store().upsert_user(claims["sub"], {"places": merged})
    return JSONResponse({"places": merged})


# ------------------------------------------------------------ terms of use

# The Terms of Use and Privacy Policy the sign-in screens ask people to
# agree to. Bump it (and the copy in both apps) when either document
# changes in a way people must agree to again; clients compare their
# stored acceptance against this and ask again when it differs.
TERMS_VERSION = "2026-11-19"


def _terms_of(user: dict) -> dict:
    """What the account has agreed to: the version and when, or nulls."""
    return {"version": user.get("terms_version"),
            "accepted_at": user.get("terms_accepted_at"),
            "current": TERMS_VERSION}


async def api_me_terms(request: Request) -> JSONResponse:
    """POST {version}: the signed-in person agreed to the Terms of Use
    and Privacy Policy of that version at sign-in. Only the current
    version is accepted. The server stamps the time; repeating the same
    version keeps the first acceptance, so a second device signing in
    does not move the date."""
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    body = await _read_json(request)
    if body is None or body.get("version") != TERMS_VERSION:
        return _err(f"version must be {TERMS_VERSION}")
    user = await _load_user(claims)
    if user.get("terms_version") != TERMS_VERSION or not user.get("terms_accepted_at"):
        user = {**user, "terms_version": TERMS_VERSION,
                "terms_accepted_at": datetime.now(UTC).isoformat()}
        await get_store().upsert_user(claims["sub"], {
            "terms_version": user["terms_version"],
            "terms_accepted_at": user["terms_accepted_at"]})
    return JSONResponse({"terms": _terms_of(user)})


# ------------------------------------------------------- plugin subscriptions

MAX_PLUGIN_IDS = 200
MAX_PRIVATE_PLUGINS = 20


def _plugins_of(user: dict) -> dict:
    """The account's plugin choices: catalog plugins switched off (every
    listed plugin is on until switched off), private plugins added by
    URL, so an Install on one device follows the account to the next,
    and ``ack``: the unreviewed plugins whose notice the person
    acknowledged at install ({id: {at, notice}}), without which an
    unreviewed plugin's alerts stay off (docs/flare.md)."""
    p = user.get("plugins") or {}
    off = [x for x in (p.get("off") or []) if isinstance(x, str)]
    private = [x for x in (p.get("private") or []) if isinstance(x, dict)]
    raw_ack = p.get("ack") if isinstance(p.get("ack"), dict) else {}
    ack = {k: v for k, v in list(raw_ack.items())[:MAX_PLUGIN_IDS]
           if isinstance(k, str) and isinstance(v, dict)}
    return {"off": off[:MAX_PLUGIN_IDS], "private": private[:MAX_PRIVATE_PLUGINS], "ack": ack}


def _merge_ack(stored: dict, ids: list[str]) -> dict:
    """The acknowledgements after a PUT of ``ids``: one already stored
    keeps its original time and notice version, a new one is stamped now
    with the current notice, and an id left out is withdrawn."""
    now = datetime.now(UTC).isoformat()
    out = {}
    for i in sorted(set(ids))[:MAX_PLUGIN_IDS]:
        out[i] = stored.get(i) or {"at": now, "notice": flare.UNREVIEWED_NOTICE_VERSION}
    return out


async def api_me_plugins(request: Request) -> JSONResponse:
    """GET: the account's plugin choices. PUT: replace them ({off: [ids],
    private: [{id, name, base, token?}], ack: [ids]}); any key may be
    omitted to keep what is stored. ``ack`` lists the unreviewed plugins
    whose notice the person acknowledged; the server stamps the time."""
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    user = await _load_user(claims)
    current = _plugins_of(user)
    if request.method == "GET":
        return JSONResponse({"plugins": current})
    body = await _read_json(request)
    if body is None:
        return _err("JSON body required")
    if "off" in body:
        off = body.get("off")
        ok_ids = isinstance(off, list) and all(isinstance(x, str) and 0 < len(x) <= 64 for x in off)
        if not ok_ids:
            return _err("off must be a list of plugin ids")
        current["off"] = sorted(set(off))[:MAX_PLUGIN_IDS]
    if "private" in body:
        priv = body.get("private")
        if not isinstance(priv, list) or len(priv) > MAX_PRIVATE_PLUGINS:
            return _err(f"private must be a list of at most {MAX_PRIVATE_PLUGINS} plugins")
        clean = []
        for p in priv:
            bad = not isinstance(p, dict) or not isinstance(p.get("id"), str)
            if bad or not isinstance(p.get("base"), str):
                return _err("each private plugin needs id and base")
            if not p["base"].startswith("https://"):
                return _err("private plugin base must be an https URL")
            clean.append({k: p[k] for k in ("id", "name", "base", "token", "refresh_s")
                          if k in p and isinstance(p[k], (str, int))})
        current["private"] = clean
    if "ack" in body:
        ack = body.get("ack")
        ok_ids = isinstance(ack, list) and all(isinstance(x, str) and 0 < len(x) <= 64 for x in ack)
        if not ok_ids:
            return _err("ack must be a list of plugin ids")
        current["ack"] = _merge_ack(current["ack"], ack)
    await get_store().upsert_user(claims["sub"], {"plugins": current})
    return JSONResponse({"plugins": current})


UNITS = ("mi", "km")


# ---------------------------------------------------------------- API keys

async def api_keys_list(request: Request) -> JSONResponse:
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    store = apikeys.get_key_store()
    keys = [apikeys.public_view(k["id"], k) for k in await store.list_for(claims["sub"])]
    keys.sort(key=lambda k: k.get("created_at") or "", reverse=True)
    # The account's tier is its best active key's (limits are per account).
    tiers = [k["tier"] for k in keys if not k["revoked"]]
    tier = "pro" if "pro" in tiers else apikeys.DEFAULT_TIER
    return JSONResponse({"keys": keys, "max_active": apikeys.MAX_KEYS_PER_ACCOUNT,
                         "tiers": {t: v["daily"] for t, v in apikeys.TIERS.items()},
                         "usage": await apikeys.usage_today(store, claims["sub"], tier),
                         "keyless_daily": int(os.environ.get("MCP_PER_CLIENT_DAILY", "10000"))})


async def api_keys_create(request: Request) -> JSONResponse:
    """Mint a key for the signed-in account. Any account can hold keys
    (the watch-area approval is a separate gate); the full key is in
    this response and nowhere else."""
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    body = await _read_json(request) or {}
    name = clean_text(str(body.get("name") or ""), 40)
    try:
        full, view = await apikeys.create_key(
            apikeys.get_key_store(), claims["sub"], claims.get("email") or "", name)
    except ValueError as exc:
        return _err(str(exc))
    return JSONResponse({"key": full, **view})


async def api_keys_revoke(request: Request) -> JSONResponse:
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    key_id = _safe_id(request.path_params.get("key_id", ""))
    store = apikeys.get_key_store()
    rec = await store.get(key_id) if key_id else None
    if not rec or rec.get("uid") != claims["sub"]:
        return _err("no such key", 404)
    await store.put(key_id, {"revoked": True,
                             "revoked_at": datetime.now(UTC).isoformat()})
    return JSONResponse({"id": key_id, "revoked": True})


async def api_admin_key(request: Request) -> JSONResponse:
    """Set a key's tier (free or pro). More than pro is a conversation."""
    if not await _require_admin(request):
        return _err("admin only", 403)
    body = await _read_json(request) or {}
    key_id = _safe_id(str(body.get("key_id") or ""))
    tier = body.get("tier")
    if not key_id or tier not in apikeys.TIERS:
        return _err("key_id and tier free|pro required")
    store = apikeys.get_key_store()
    if not await store.get(key_id):
        return _err("no such key", 404)
    await store.put(key_id, {"tier": tier})
    return JSONResponse({"id": key_id, "tier": tier})


# Account-wide alert switches (all on unless turned off).
PREF_BOOLS = ("alerts_push", "alerts_email", "notify_clears")
QUIET_DEFAULT = {"enabled": False, "start": "22:00", "end": "06:00",
                 "tz": "America/Los_Angeles", "summary": True}


def _minutes(hhmm) -> int | None:
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(hhmm or "").strip())
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def clean_quiet_hours(raw) -> dict | str:
    """A quiet-hours setting, or an error message. ``start`` and ``end``
    are local "HH:MM" in ``tz``; a window may cross midnight."""
    if not isinstance(raw, dict):
        return "quiet_hours must be an object"
    q = {**QUIET_DEFAULT, **{k: raw[k] for k in QUIET_DEFAULT if k in raw}}
    if not isinstance(q["enabled"], bool) or not isinstance(q["summary"], bool):
        return "quiet_hours enabled and summary are true or false"
    if _minutes(q["start"]) is None or _minutes(q["end"]) is None:
        return "quiet_hours start and end are HH:MM"
    if q["start"] == q["end"]:
        return "quiet_hours start and end must differ"
    try:
        ZoneInfo(str(q["tz"]))
    except Exception:  # noqa: BLE001 - any bad zone name
        return "quiet_hours tz must be an IANA time zone, like America/Denver"
    q["start"] = f"{_minutes(q['start']) // 60:02d}:{_minutes(q['start']) % 60:02d}"
    q["end"] = f"{_minutes(q['end']) // 60:02d}:{_minutes(q['end']) % 60:02d}"
    q["tz"] = str(q["tz"])
    return q


def in_quiet_hours(prefs: dict | None, when: float | None = None) -> bool:
    q = (prefs or {}).get("quiet_hours") or {}
    if not q.get("enabled"):
        return False
    try:
        local = datetime.fromtimestamp(when or time.time(), ZoneInfo(q["tz"]))
    except Exception:  # noqa: BLE001
        return False
    start, end = _minutes(q.get("start")), _minutes(q.get("end"))
    if start is None or end is None:
        return False
    now_m = local.hour * 60 + local.minute
    return start <= now_m < end if start < end else (now_m >= start or now_m < end)


async def api_watch_prefs(request: Request) -> JSONResponse:
    """Per-account preferences, so a choice made on one device follows
    the account to the next. Any subset of: ``units`` (mi or km),
    ``alerts_push``, ``alerts_email`` and ``notify_clears`` (true or
    false), and ``quiet_hours`` {enabled, start, end, tz, summary}."""
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    body = await _read_json(request)
    if body is None:
        return _err("JSON body required")
    updates: dict = {}
    if "units" in body:
        if body["units"] not in UNITS:
            return _err("units must be mi or km")
        updates["units"] = body["units"]
    for key in PREF_BOOLS:
        if key in body:
            if not isinstance(body[key], bool):
                return _err(f"{key} must be true or false")
            updates[key] = body[key]
    if "quiet_hours" in body:
        q = clean_quiet_hours(body["quiet_hours"])
        if isinstance(q, str):
            return _err(q)
        updates["quiet_hours"] = q
    if not updates:
        return _err("units must be mi or km")
    user = await _load_user(claims)
    prefs = {**(user.get("prefs") or {}), **updates}
    await get_store().upsert_user(claims["sub"], {"prefs": prefs})
    return JSONResponse({"prefs": prefs})


async def api_watch_redeem(request: Request) -> JSONResponse:
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    body = await _read_json(request)
    code = ((body or {}).get("code") or "").strip().upper()
    if not code or len(code) > 40:
        return _err("access code required")
    store = get_store()
    user = await _load_user(claims)
    if _approved(user):
        return JSONResponse({"status": "approved"})
    if _redeem_throttled(claims["sub"]):
        return _err("too many attempts today; try again tomorrow", 429)
    rec = await store.get_code(code)
    if (rec is None or not rec.get("active")
            or rec.get("uses", 0) >= rec.get("max_uses", 1)):
        _note_redeem_failure(claims["sub"])
        return _err("that code is not valid", 403)
    # Read-then-increment without a transaction: worst case a code is
    # honored one extra time at trial scale, which an admin can revoke.
    await store.increment_code_use(code)
    await store.upsert_user(claims["sub"], {
        "status": "approved",
        "code_used": code,
        "approved_at": datetime.now(UTC).isoformat(),
        "approved_by": "code",
    })
    return JSONResponse({"status": "approved"})


def in_california(lat: float, lon: float) -> bool:
    """Inside the simplified state outline (coastal waters count)."""
    return point_in_polygon(lat, lon, CA_BOUNDARY)


def _coverage_areas() -> list[dict]:
    from ca_roads_demo import states as expansion

    return expansion.coverage_areas()


def in_coverage(lat: float, lon: float) -> bool:
    """Anywhere CommuteScout has road data: the California outline, or
    the bounds of any state in the feed registry. The checker already
    collects every state's events; this is the only place that decides
    where a watch may be drawn."""
    if in_california(lat, lon):
        return True
    from ca_roads_demo import states as expansion

    return any(b[0] <= lat <= b[2] and b[1] <= lon <= b[3]
               for b in (a["bounds"] for a in expansion.coverage_areas()))


COVERAGE_ERROR = ("must be inside a state CommuteScout covers "
                  "(offshore California is fine); the data-sources page "
                  "lists them")


def _parse_polygon_points(raw) -> tuple[list | None, str | None]:
    """Validated polygon points as Firestore-safe {lat, lon} maps
    (nested arrays are rejected by Firestore), or an error string."""
    raw = raw or []
    if not (3 <= len(raw) <= MAX_POLY_POINTS):
        return None, f"polygon needs 3-{MAX_POLY_POINTS} points"
    points = []
    try:
        for p in raw:
            lat, lon = float(p[0]), float(p[1])
            if not in_coverage(lat, lon):
                return None, f"every corner {COVERAGE_ERROR}"
            points.append({"lat": lat, "lon": lon})
    except (TypeError, ValueError, IndexError):
        return None, "points must be [lat, lon] pairs"
    return points, None


def _parse_kinds(body: dict) -> tuple[list | None, dict | None, str | None]:
    """(kinds, filters, error) from a create or update body."""
    kinds = []
    for k in body.get("kinds") or []:
        if k in WATCH_KINDS and k not in kinds:
            kinds.append(k)
    if not kinds:
        return None, None, "pick at least one alert kind"
    filters, ferr = wf.clean_filters(body.get("filters"), kinds)
    if ferr:
        return None, None, ferr
    return kinds, filters, None


def _parse_stops(raw) -> tuple[list | None, str | None]:
    """A route's stops, start and end included, as Firestore-safe
    {lat, lon, label} maps. None (no stops sent) is fine: older clients
    send the routed line only."""
    if raw is None:
        return None, None
    if not isinstance(raw, list) or not 2 <= len(raw) <= MAX_ROUTE_STOPS:
        return None, (f"a route has 2 to {MAX_ROUTE_STOPS} stops, "
                      "start and end included")
    stops = []
    try:
        for p in raw:
            lat, lon = float(p["lat"]), float(p["lon"])
            if not in_coverage(lat, lon):
                return None, f"every stop {COVERAGE_ERROR}"
            stops.append({"lat": round(lat, 6), "lon": round(lon, 6),
                          "label": clean_text(p.get("label"), 120)})
    except (TypeError, ValueError, KeyError, AttributeError):
        return None, "stops must be {lat, lon, label} objects"
    return stops, None


def _parse_route(body: dict) -> tuple[dict | None, str | None]:
    """The route fields of a watch (points, length_km, and stops when
    sent) from a create or update body, validated against the free
    limits."""
    stops, stop_err = _parse_stops(body.get("stops"))
    if stop_err:
        return None, stop_err
    raw = body.get("points") or []
    if len(raw) < 2:
        return None, "route needs at least two points"
    step = max(1, len(raw) // MAX_ROUTE_POINTS)
    sampled = raw[::step]
    if sampled and raw and sampled[-1] != raw[-1]:
        sampled.append(raw[-1])
    points = []
    total_km = 0.0
    try:
        prev = None
        for pt in sampled:
            lat, lon = float(pt[0]), float(pt[1])
            if not in_coverage(lat, lon):
                return None, f"every route point {COVERAGE_ERROR}"
            if prev:
                total_km += haversine_km(prev[0], prev[1], lat, lon)
            prev = (lat, lon)
            points.append({"lat": lat, "lon": lon})
    except (TypeError, ValueError, IndexError, KeyError):
        return None, "points must be [lat, lon] pairs"
    if total_km > FREE_MAX_ROUTE_KM:
        return None, (f"routes above {FREE_MAX_ROUTE_KM:.0f} km are "
                      "over the free limit")
    if total_km > MAX_ROUTE_KM:
        return None, (f"routes are limited to {MAX_ROUTE_KM:.0f} km "
                      "during the trial")
    out = {"points": points, "length_km": round(total_km, 1)}
    if stops is not None:
        out["stops"] = stops
    return out, None


async def api_watch_create(request: Request) -> JSONResponse:
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    user = await _load_user(claims)
    if not _approved(user):
        return _err("watch access is not enabled for this account", 403)
    body = await _read_json(request)
    if body is None:
        return _err("json body required")

    name = clean_text(body.get("name"), 60) or "Watch area"
    kinds, filters, kind_err = _parse_kinds(body)
    if kind_err:
        return _err(kind_err)
    channels = body.get("channels") or {}
    watch: dict = {
        "uid": claims["sub"],
        "name": name,
        "kinds": kinds,
        "channels": {"push": bool(channels.get("push", True)),
                     "email": bool(channels.get("email", False))},
        # Follows the account's quiet hours unless turned off here.
        "quiet_hours": bool(body.get("quiet_hours", True)),
        "active": True,
        "created_at": datetime.now(UTC).isoformat(),
    }
    # Additive: a watch without "filters" alerts on everything of its
    # kinds, as every watch did before report types existed.
    if filters:
        watch["filters"] = filters

    wtype = body.get("type")
    if wtype == "circle":
        center = body.get("center") or {}
        try:
            lat, lon = float(center.get("lat")), float(center.get("lon"))
            radius = float(body.get("radius_km"))
        except (TypeError, ValueError):
            return _err("circle needs center {lat, lon} and radius_km")
        if not in_coverage(lat, lon):
            return _err(f"center {COVERAGE_ERROR}")
        if radius > FREE_MAX_RADIUS_KM:
            return _err(f"circles above {FREE_MAX_RADIUS_KM:g} km radius "
                        "are over the free limit")
        radius = max(radius, MIN_RADIUS_KM)
        watch.update({"type": "circle", "center": {"lat": lat, "lon": lon},
                      "radius_km": radius})
    elif wtype == "polygon":
        points, point_err = _parse_polygon_points(body.get("points"))
        if point_err:
            return _err(point_err)
        area = polygon_area_sq_km([[p["lat"], p["lon"]] for p in points])
        if area > FREE_MAX_POLYGON_SQ_KM:
            return _err(f"polygons above {FREE_MAX_POLYGON_SQ_KM:.0f} sq km "
                        "are over the free limit")
        watch.update({"type": "polygon", "points": points})
    elif wtype == "route":
        route, route_err = _parse_route(body)
        if route_err:
            return _err(route_err)
        try:
            buffer_km = float(body.get("buffer_km") or 3.0)
        except (TypeError, ValueError):
            buffer_km = 3.0
        if buffer_km > FREE_MAX_BUFFER_KM:
            return _err(f"buffers above {FREE_MAX_BUFFER_KM:g} km are "
                        "over the free limit")
        buffer_km = max(buffer_km, MIN_BUFFER_KM)
        watch.update({"type": "route", **route,
                      "buffer_km": round(buffer_km, 2)})
    else:
        return _err("type must be circle, polygon, or route")

    store = get_store()
    existing = await store.list_watches(claims["sub"])
    if len(existing) >= FREE_MAX_WATCHES:
        return _err(f"free accounts are limited to {FREE_MAX_WATCHES} "
                    "watches; that is the free limit", 403)
    watch_id = await store.create_watch(watch)
    watch["id"] = watch_id
    return JSONResponse(watch)


async def api_watch_delete(request: Request) -> JSONResponse:
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    watch_id = _safe_id(request.path_params["watch_id"])
    if not watch_id:
        return _err("not found", 404)
    store = get_store()
    watch = await store.get_watch(watch_id)
    if watch is None or watch.get("uid") != claims["sub"]:
        return _err("not found", 404)
    await store.delete_watch(watch_id)
    return JSONResponse({"deleted": watch_id})


async def api_watch_update(request: Request) -> JSONResponse:
    """Edit a watch: name, kinds and report-type filters, channels, the
    active flag (pause/resume), and the shape itself for polygons
    (corners dragged around) and routes (stops added, removed or
    reordered, and the line re-routed through them). Circle geometry
    stays create-only; redrawing a circle is two taps."""
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    watch_id = _safe_id(request.path_params["watch_id"])
    if not watch_id:
        return _err("not found", 404)
    store = get_store()
    watch = await store.get_watch(watch_id)
    if watch is None or watch.get("uid") != claims["sub"]:
        return _err("not found", 404)
    body = await _read_json(request)
    if body is None:
        return _err("json body required")

    updates: dict = {}
    if "name" in body:
        updates["name"] = (clean_text(body.get("name"), 60)
                           or watch.get("name", "Watch area"))
    if "kinds" in body or "filters" in body:
        # Kinds and their report-type filters travel together: changing
        # the kinds without new filters keeps the stored ones that still
        # apply.
        kinds, filters, kind_err = _parse_kinds({
            "kinds": body.get("kinds", watch.get("kinds")),
            "filters": (body.get("filters") if "filters" in body
                        else watch.get("filters"))})
        if kind_err:
            return _err(kind_err)
        updates["kinds"] = kinds
        updates["filters"] = filters
    if "channels" in body:
        channels = body.get("channels") or {}
        updates["channels"] = {"push": bool(channels.get("push", True)),
                               "email": bool(channels.get("email", False))}
    if "active" in body:
        updates["active"] = bool(body.get("active"))
    if "quiet_hours" in body:
        updates["quiet_hours"] = bool(body.get("quiet_hours"))
    if "buffer_km" in body:
        if watch.get("type") != "route":
            return _err("only route watches have a buffer")
        try:
            buffer_km = float(body.get("buffer_km"))
        except (TypeError, ValueError):
            return _err("buffer_km must be a number")
        if buffer_km > FREE_MAX_BUFFER_KM:
            return _err(f"buffers above {FREE_MAX_BUFFER_KM:g} km are "
                        "over the free limit")
        updates["buffer_km"] = round(max(buffer_km, MIN_BUFFER_KM), 2)
    if "points" in body and watch.get("type") == "route":
        # Re-routed: new stops, the line through them, and its length.
        route, route_err = _parse_route(body)
        if route_err:
            return _err(route_err)
        updates.update(route)
    elif "points" in body:
        if watch.get("type") != "polygon":
            return _err("only polygon and route watches have editable points")
        points, point_err = _parse_polygon_points(body.get("points"))
        if point_err:
            return _err(point_err)
        area = polygon_area_sq_km([[p["lat"], p["lon"]] for p in points])
        if area > FREE_MAX_POLYGON_SQ_KM:
            return _err(f"polygons above {FREE_MAX_POLYGON_SQ_KM:.0f} sq km "
                        "are over the free limit")
        updates["points"] = points
    if not updates:
        return _err("nothing to update")
    # A real update: an edit racing a delete must not bring it back.
    if not await store.update_watch_if_exists(watch_id, updates):
        return _err("not found", 404)
    watch.update(updates)
    watch["id"] = watch_id
    return JSONResponse(public_watch(watch))


MAX_OPTION_POINTS = 2000


async def api_watch_options(request: Request) -> JSONResponse:
    """What a watch over a drawn shape can alert on: the states it
    reaches, and per kind the report types and exact source types their
    sources provide. POST the shape as the create body carries it
    ({type, center, radius_km} or {type, points}); nothing is stored."""
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    user = await _load_user(claims)
    if not _approved(user):
        return _err("watch access is not enabled for this account", 403)
    body = await _read_json(request)
    if body is None:
        return _err("json body required")
    wtype = body.get("type")
    shape: dict = {"type": wtype}
    try:
        if wtype == "circle":
            c = body.get("center") or {}
            shape["center"] = {"lat": float(c["lat"]), "lon": float(c["lon"])}
            shape["radius_km"] = min(float(body.get("radius_km") or 1.0),
                                     MAX_RADIUS_KM)
        elif wtype in ("polygon", "route"):
            raw = body.get("points") or []
            if not 1 <= len(raw) <= MAX_OPTION_POINTS:
                return _err(f"points: 1 to {MAX_OPTION_POINTS}")
            shape["points"] = [
                {"lat": float(p["lat"]), "lon": float(p["lon"])}
                if isinstance(p, dict) else {"lat": float(p[0]), "lon": float(p[1])}
                for p in raw]
        else:
            return _err("type must be circle, polygon, or route")
    except (TypeError, ValueError, KeyError, IndexError):
        return _err("shape needs a center and radius_km, or [lat, lon] points")
    await _load_catalog()
    states = wf.states_for_shape(shape, _coverage_areas(), in_california,
                                 point_in_polygon)
    return JSONResponse(wf.area_options(states))


def route_mile_km(points: list, lat: float, lon: float) -> float:
    """How far along a route (km from its start) the nearest point to
    (lat, lon) lies: the mile marker the watch detail lists items by."""
    pairs = [[p["lat"], p["lon"]] if isinstance(p, dict) else p
             for p in points]
    if len(pairs) < 2:
        return 0.0
    best, best_at, run = math.inf, 0.0, 0.0
    for a, b in zip(pairs, pairs[1:], strict=False):
        seg = haversine_km(a[0], a[1], b[0], b[1])
        d = _point_to_segment_km(lat, lon, a, b)
        if d < best:
            kx = math.cos(math.radians(lat)) * 111.32
            ky = 110.57
            ax, ay = (a[1] - lon) * kx, (a[0] - lat) * ky
            bx, by = (b[1] - lon) * kx, (b[0] - lat) * ky
            dx, dy = bx - ax, by - ay
            seg2 = dx * dx + dy * dy
            t = (0.0 if seg2 == 0
                 else max(0.0, min(1.0, -(ax * dx + ay * dy) / seg2)))
            best, best_at = d, run + t * seg
        run += seg
    return best_at


INSIDE_MAX_ITEMS = 200


async def inside_now(watch: dict) -> list[dict]:
    """The live items a watch would alert on right now: its kinds and
    report-type filters, inside its shape. Routes order them by distance
    along the route; other shapes by kind, most serious first."""
    events = await _collect_events()
    matched = [e for e in events
               if wf.passes(watch, e)
               and watch_matches(watch, e["lat"], e["lon"])]
    if "weather" in (watch.get("kinds") or []):
        matched += [e for e in await _weather_events(watch)
                    if wf.passes(watch, e)]
    route = watch.get("points") if watch.get("type") == "route" else None
    out = []
    for e in matched:
        item = {k: e.get(k) for k in ("id", "kind", "title", "body", "meta",
                                      "subtype", "src_label")}
        if e.get("lat") and e.get("lon"):
            item["lat"], item["lon"] = round(e["lat"], 5), round(e["lon"], 5)
        if route and item.get("lat"):
            item["at_km"] = round(route_mile_km(route, e["lat"], e["lon"]), 2)
        out.append(item)
    if route:
        out.sort(key=lambda i: (i.get("at_km") is None, i.get("at_km") or 0))
    else:
        out.sort(key=lambda i: (_TOP_KIND.get(i["kind"], 9), i.get("title") or ""))
    return out[:INSIDE_MAX_ITEMS]


def _inside_body(items: list[dict]) -> dict:
    by_kind: dict[str, int] = {}
    for i in items:
        by_kind[i["kind"]] = by_kind.get(i["kind"], 0) + 1
    return {"items": items, "count": len(items), "by_kind": by_kind,
            "checked_at": datetime.now(UTC).isoformat(timespec="seconds")}


async def api_watch_inside(request: Request) -> JSONResponse:
    """GET: what is live inside one of your watch areas right now, for
    the watch detail pane."""
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    watch_id = _safe_id(request.path_params["watch_id"])
    if not watch_id:
        return _err("not found", 404)
    watch = await get_store().get_watch(watch_id)
    if watch is None or watch.get("uid") != claims["sub"]:
        return _err("not found", 404)
    return JSONResponse(_inside_body(await inside_now(watch)))


async def api_watch_preview(request: Request) -> JSONResponse:
    """POST a draft watch (shape, kinds, filters, buffer) and get what it
    would alert on right now, for the editor's live preview. Nothing is
    stored."""
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    user = await _load_user(claims)
    if not _approved(user):
        return _err("watch access is not enabled for this account", 403)
    body = await _read_json(request)
    if body is None:
        return _err("json body required")
    kinds, filters, kerr = _parse_kinds(body)
    if kerr:
        return _err(kerr)
    wtype = body.get("type")
    draft: dict = {"type": wtype, "kinds": kinds, "filters": filters or {}}
    try:
        if wtype == "circle":
            c = body.get("center") or {}
            draft["center"] = {"lat": float(c["lat"]), "lon": float(c["lon"])}
            draft["radius_km"] = min(float(body.get("radius_km") or 1.0),
                                     MAX_RADIUS_KM)
        elif wtype in ("polygon", "route"):
            raw = body.get("points") or []
            if not 1 <= len(raw) <= MAX_OPTION_POINTS:
                return _err(f"points: 1 to {MAX_OPTION_POINTS}")
            draft["points"] = [
                {"lat": float(p["lat"]), "lon": float(p["lon"])}
                if isinstance(p, dict) else {"lat": float(p[0]), "lon": float(p[1])}
                for p in raw]
            if wtype == "route":
                buf = float(body.get("buffer_km") or 3.0)
                draft["buffer_km"] = max(MIN_BUFFER_KM, min(buf, MAX_BUFFER_KM))
        else:
            return _err("type must be circle, polygon, or route")
    except (TypeError, ValueError, KeyError, IndexError):
        return _err("shape needs a center and radius_km, or [lat, lon] points")
    return JSONResponse(_inside_body(await inside_now(draft)))


async def api_account_delete(request: Request) -> JSONResponse:
    """Self-serve account deletion: removes the user record, every
    watch and its alert state, all push subscriptions, and every API
    key, so a key minted before deletion stops working. The privacy
    page promises this is immediate and complete."""
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    uid = claims["sub"]
    store = get_store()
    removed = {"watches": 0, "devices": 0,
               "keys": await apikeys.get_key_store().delete_for(uid)}
    for w in await store.list_watches(uid):
        await store.delete_watch(w["id"])
        removed["watches"] += 1
    for sub in await store.list_push_subs(uid):
        await store.delete_push_sub(sub["id"])
        removed["devices"] += 1
    await store.delete_user(uid)
    return JSONResponse({"deleted": True, **removed})


async def api_push_subscribe(request: Request) -> JSONResponse:
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    user = await _load_user(claims)
    if not _approved(user):
        return _err("watch access is not enabled for this account", 403)
    body = await _read_json(request)
    sub = (body or {}).get("subscription") or {}
    endpoint = sub.get("endpoint") or ""
    keys = sub.get("keys") or {}
    if (not valid_push_endpoint(endpoint)
            or not isinstance(keys, dict)
            or not keys.get("p256dh") or not keys.get("auth")):
        return _err("a valid web push subscription is required")
    # Store only the three fields pywebpush needs; never echo back
    # arbitrary attacker-controlled keys.
    sub = {"endpoint": endpoint,
           "keys": {"p256dh": str(keys["p256dh"])[:200],
                    "auth": str(keys["auth"])[:200]}}
    store = get_store()
    subs = await store.list_push_subs(claims["sub"])
    sub_id = hashlib.sha256(endpoint.encode()).hexdigest()[:24]
    if len(subs) >= MAX_PUSH_SUBS and all(s["id"] != sub_id for s in subs):
        return _err("too many devices registered", 403)
    await store.upsert_push_sub(sub_id, {
        "uid": claims["sub"],
        "subscription": sub,
        "created_at": datetime.now(UTC).isoformat(),
    })
    return JSONResponse({"ok": True})


_test_sends: dict[str, float] = {}
_redeem_fails: dict[str, tuple[str, int]] = {}
REDEEM_FAILS_PER_DAY = 20


def _redeem_throttled(uid: str) -> bool:
    day = datetime.now(UTC).date().isoformat()
    stored_day, count = _redeem_fails.get(uid, (day, 0))
    if stored_day != day:
        count = 0
    return count >= REDEEM_FAILS_PER_DAY


def _note_redeem_failure(uid: str) -> None:
    day = datetime.now(UTC).date().isoformat()
    stored_day, count = _redeem_fails.get(uid, (day, 0))
    if stored_day != day:
        count = 0
    _redeem_fails[uid] = (day, count + 1)
    if len(_redeem_fails) > 5000:
        _redeem_fails.clear()


async def api_watch_test(request: Request) -> JSONResponse:
    """Send a test notification so people can confirm their device."""
    claims = await verify_user(request)
    if not claims:
        return _err("sign in required", 401)
    user = await _load_user(claims)
    if not _approved(user):
        return _err("watch access is not enabled for this account", 403)
    now = time.monotonic()
    if now - _test_sends.get(claims["sub"], 0.0) < 120:
        return _err("test already sent; wait two minutes", 429)
    if len(_test_sends) > 5000:
        _test_sends.clear()
    _test_sends[claims["sub"]] = now
    subs = await get_store().list_push_subs(claims["sub"])
    if not subs:
        return _err("no devices registered for push yet")
    sent = await _push_to_subs(subs, {
        "title": "CommuteScout test alert",
        "body": "Push notifications are working for your account.",
        # Absolute: relative URLs resolve against the origin the device
        # subscribed on, which for early users is the bare run.app host.
        "url": f"{DEMO_URL}/watch",
    })
    return JSONResponse({"sent": sent, "devices": len(subs)})


# ---------------------------------------------------------------- admin

async def _require_admin(request: Request) -> dict | None:
    claims = await verify_user(request)
    if not claims or not is_admin(claims):
        return None
    return claims


async def api_admin_overview(request: Request) -> JSONResponse:
    if not await _require_admin(request):
        return _err("admin only", 403)
    store = get_store()
    users = await store.list_users()
    codes = await store.list_codes()
    watches = await store.list_watches()
    counts: dict[str, int] = {}
    for w in watches:
        counts[w.get("uid", "")] = counts.get(w.get("uid", ""), 0) + 1
    for u in users:
        u["watch_count"] = counts.get(u.get("uid", ""), 0)
    return JSONResponse({"users": users, "codes": codes})


async def api_admin_user(request: Request) -> JSONResponse:
    if not await _require_admin(request):
        return _err("admin only", 403)
    body = await _read_json(request)
    uid = (body or {}).get("uid") or ""
    action = (body or {}).get("action") or ""
    if not uid or action not in ("approve", "revoke"):
        return _err("uid and action approve|revoke required")
    status = "approved" if action == "approve" else "revoked"
    await get_store().upsert_user(uid, {
        "status": status,
        "approved_at": datetime.now(UTC).isoformat(),
        "approved_by": "admin",
    })
    return JSONResponse({"uid": uid, "status": status})


async def api_admin_code(request: Request) -> JSONResponse:
    if not await _require_admin(request):
        return _err("admin only", 403)
    body = await _read_json(request) or {}
    action = body.get("action") or "create"
    store = get_store()
    if action == "disable":
        code = (body.get("code") or "").strip().upper()
        if not code or await store.get_code(code) is None:
            return _err("unknown code")
        await store.upsert_code(code, {"active": False})
        return JSONResponse({"code": code, "active": False})
    max_uses = min(max(int(body.get("max_uses") or 1), 1), 100)
    # 64 random bits: accounts are free to make, so the per-account
    # redeem throttle alone cannot stop guessing a short code.
    raw = pysecrets.token_hex(8).upper()
    code = "ROADS-" + "-".join(raw[i:i + 4] for i in range(0, 16, 4))
    await store.upsert_code(code, {
        "active": True,
        "max_uses": max_uses,
        "uses": 0,
        "note": str(body.get("note") or "")[:80],
        "created_at": datetime.now(UTC).isoformat(),
    })
    return JSONResponse({"code": code, "max_uses": max_uses})


# ---------------------------------------------------------------- checker

async def _collect_events() -> list[dict]:
    """Current statewide events in watchable form. Every feed here is
    TTL-cached by the shared road object, so this piggybacks on the
    same fetches the map already makes."""
    road = tools.get_road()
    chp, lcs, cc, fires = await asyncio.gather(
        road.incidents(), road.lane_closures(), road.chain_controls(),
        road.wildfires(),
    )
    events: list[dict] = []
    tz = ZoneInfo("America/Los_Angeles")

    def clock(dt):
        return (dt.astimezone(tz).strftime("%I:%M %p").lstrip("0")
                if dt else None)

    for i in chp.records:
        when = clock(i.reported_at)
        events.append({
            "id": f"chp:{i.id}", "kind": "incident",
            "lat": i.lat, "lon": i.lon,
            "title": i.log_type or "Incident",
            # What the report-type filters match on (watch_filters).
            "src_id": wf.CHP, "raw_type": i.log_type or None,
            "subtype": wf.classify("incident", i.log_type),
            "body": f"{i.location} ({i.area})",
            "meta": f"CHP call logged {when}" if when else "Live CHP call",
            # Structured extras for the event archive: the dispatch
            # timeline and unit lifecycle, verbatim, so history features
            # can go as granular as the raw CHP shorthand allows.
            "payload": {
                "details": [list(d) for d in i.details],
                "units": [list(u) for u in i.units],
                "location_desc": i.location_desc,
            },
            # Rides the push so the alert can draw the lanes; never
            # archived (it is derived, and can change as lookups land).
            "lane_layout": lanecount.chp_layout(i),
        })
    for c in lcs.records:
        lanes = lcs_feed.lanes_summary(c)
        events.append({
            "id": f"lcs:{c.index}", "kind": "closure",
            "lat": c.begin_lat, "lon": c.begin_lon,
            "src_id": "caltrans-lcs", "src_label": "Caltrans lane closures",
            "subtype": wf.classify("closure",
                                   cls=lcs_feed.closure_class(c)),
            "title": f"{c.route} {lcs_feed.closure_class(c)}",
            "body": lcs_feed.describe(c),
            "meta": (f"{lanes} - {c.type_of_work}".strip(" -")
                     if lanes or c.type_of_work else "Caltrans closure"),
            "payload": {
                "class": lcs_feed.closure_class(c),
                "lanes": lanes or None,
                "work": c.type_of_work or None,
                "facility": c.facility or None,
                "delay_min": c.estimated_delay_minutes or None,
            },
            "lane_layout": lanecount.lcs_layout(c),
        })
    for c in cc.records:
        if c.status and c.status != "R-0":
            events.append({
                "id": f"chain:{c.index}:{c.status}", "kind": "chain",
                "lat": c.lat, "lon": c.lon,
                "src_id": "caltrans-chains",
                "src_label": "Caltrans chain controls",
                "subtype": wf.classify("chain", status=c.status),
                "title": f"Chain control {c.status} on {c.route}",
                "body": c.status_description or c.location_name,
                "meta": f"Checkpoint: {c.location_name}",
                "payload": {"status": c.status, "route": c.route},
            })
    for f in fires.records:
        contained = (f"{f.percent_contained:.0f}% contained"
                     if f.percent_contained is not None else "containment unknown")
        events.append({
            "id": f"fire:{f.id}", "kind": "fire",
            "lat": f.lat, "lon": f.lon,
            "title": f"Wildfire: {f.name}",
            "body": (f"{f.size_acres:,.0f} acres"
                     if f.size_acres else "size unknown"),
            "meta": contained,
            "payload": {
                "acres": f.size_acres,
                "contained_pct": f.percent_contained,
            },
        })
    # Expansion states: everything the nationwide map shows outside the
    # CA pipeline joins the watchable pool (and the archive) here.
    # Registry-driven, so a new state in states.py starts alerting
    # without another code change.
    with contextlib.suppress(Exception):
        events.extend(await _collect_expansion_events(road.client))
    return events


_EXPANSION_KINDS = {"incident": "incident", "lane_closure": "closure",
                    "chain_control": "chain", "wildfire": "fire"}


def _expansion_id(m: dict) -> str:
    """Stable event id for markers that carry none: source, kind, and
    rounded location. Titles mutate as agencies edit text; positions
    hold for an event's lifetime."""
    raw = (f"{m.get('src')}|{m.get('kind')}|"
           f"{round(m['lat'], 4)}|{round(m['lon'], 4)}")
    return "st:" + hashlib.sha1(raw.encode()).hexdigest()[:16]


async def _collect_expansion_events(client) -> list[dict]:
    from ca_roads_demo import states as expansion

    markers = await expansion.markers_for_bbox(
        client, expansion.US_BOUNDS, {"incident", "closure", "chain",
                                      "fire"})
    out: list[dict] = []
    for m in markers:
        kind = _EXPANSION_KINDS.get(m.get("kind"))
        if not kind or not m.get("lat") or not m.get("lon"):
            continue
        src = m.get("src") or "state feed"
        title = (m.get("type") or m.get("name")
                 or {"closure": "Roadwork / closure",
                     "chain": "Traction advisory",
                     "fire": "Wildfire"}.get(kind, "Reported event"))
        if kind == "fire" and m.get("name"):
            title = f"Wildfire: {m['name']}"
        raw_type = m.get("type") if kind == "incident" else None
        out.append({
            "id": _expansion_id(m), "kind": kind,
            "lat": m["lat"], "lon": m["lon"],
            "src_id": wf.source_id(src), "src_label": str(src)[:80],
            "raw_type": raw_type,
            "subtype": (wf.classify(kind, raw_type or m.get("label"))
                        if kind == "incident"
                        else wf.classify(kind, cls=m.get("cls"))
                        if kind == "closure"
                        else wf.classify(kind, status=m.get("status"))
                        if kind == "chain" else None),
            "title": str(title)[:120],
            "body": str(m.get("label") or m.get("name") or "")[:300],
            "meta": f"Reported by {src}",
            "payload": {"source": src, "route": m.get("route"),
                        "class": m.get("cls")},
        })
    return out


async def _push_to_subs(subs: list[dict], payload: dict) -> int:
    raw, _ = vapid_keys()
    if raw is None and not any((s.get("fcm") or {}).get("token") for s in subs):
        return 0
    data = json.dumps(payload)
    sent = 0

    def _send(sub_info: dict) -> bool:
        from pywebpush import WebPushException, webpush

        try:
            webpush(subscription_info=sub_info, data=data,
                    vapid_private_key=raw,
                    vapid_claims={"sub": VAPID_SUBJECT}, ttl=600)
            return True
        except WebPushException as exc:
            status = getattr(exc.response, "status_code", None)
            if status in (404, 410):
                raise _GonePush from exc
            return False

    for sub in subs:
        fcm = sub.get("fcm") or {}
        if fcm.get("token"):
            try:
                ok = await asyncio.to_thread(_fcm_send, fcm["token"], fcm.get("platform", ""),
                                             payload)
            except _GonePush:
                with contextlib.suppress(Exception):
                    await get_store().delete_push_sub(sub["id"])
                continue
            except Exception:  # noqa: BLE001 - one phone never stops the rest
                ok = False
            sent += 1 if ok else 0
            continue
        info = sub.get("subscription") or {}
        if not valid_push_endpoint(info.get("endpoint") or ""):
            with contextlib.suppress(Exception):
                await get_store().delete_push_sub(sub["id"])
            continue
        try:
            ok = await asyncio.to_thread(_send, info)
        except _GonePush:
            with contextlib.suppress(Exception):
                await get_store().delete_push_sub(sub["id"])
            continue
        sent += 1 if ok else 0
    return sent


class _GonePush(Exception):
    """Push endpoint says the subscription no longer exists."""


DEMO_URL = os.environ.get(
    "DEMO_URL", "https://commutescout.com")

KIND_LABELS = {"incident": "Incident", "closure": "Closure",
               "chain": "Chain control", "fire": "Wildfire",
               "weather": "Weather alert"}
# Same colors the map legend uses for these kinds, so an email reads as
# the same product.
KIND_COLORS = {"incident": "#c9611a", "closure": "#a02c2c",
               "chain": "#2b6cb0", "fire": "#d97706", "weather": "#6b4fbb"}


def render_alert_email(watch_name: str, events: list[dict],
                       more: int = 0) -> tuple[str, str, str]:
    """(subject, html, text) for one check cycle's news in one watch.

    Inline styles only and a single-column 560px table: the layout has
    to survive Gmail, Outlook, and Apple Mail, which strip everything
    fancier.
    """
    import html as html_mod

    name = html_mod.escape(watch_name or "Watch area")
    if len(events) == 1:
        subject = f"CommuteScout: {events[0]['title']} in {watch_name}"
    else:
        subject = (f"CommuteScout: {len(events) + more} new events "
                   f"in {watch_name}")

    rows = []
    text_lines = []
    for idx, e in enumerate(events):
        kind = e.get("kind", "incident")
        label = KIND_LABELS.get(kind, "Event")
        color = KIND_COLORS.get(kind, "#d64545")
        title = html_mod.escape(e.get("title") or label)
        body = html_mod.escape(e.get("body") or "")
        meta = html_mod.escape(e.get("meta") or "")
        lat, lon = e.get("lat"), e.get("lon")
        focus = (f"{DEMO_URL}/?focus={lat:.5f},{lon:.5f}&amp;k={kind}"
                 if lat and lon else f"{DEMO_URL}/")
        map_html = ""
        if lat and lon and idx < 4:
            map_src = (f"{DEMO_URL}/api/staticmap?"
                       + staticmap_sig.query(lat, lon, 11, kind, sep="&amp;"))
            map_html = (
                f'<a href="{focus}" style="display:block;line-height:0">'
                f'<img src="{map_src}" width="524" alt="Map of {title}" '
                f'style="width:100%;border-radius:10px;border:1px solid '
                f'#e3ddd0"></a>')
        meta_html = (
            f'<div style="font:400 12px/1.5 -apple-system,Segoe UI,Arial,'
            f'sans-serif;color:#8a94a3;margin-top:3px">{meta}</div>'
            if meta else "")
        rows.append(
            f'<tr><td style="padding:16px 18px;border-bottom:1px solid '
            f'#e3ddd0">'
            f'{map_html}'
            f'<div style="font:600 11px/1 -apple-system,Segoe UI,Arial,'
            f'sans-serif;letter-spacing:.8px;color:{color};'
            f'text-transform:uppercase;margin:12px 0 5px">{label}</div>'
            f'<div style="font:600 15px/1.4 -apple-system,Segoe UI,Arial,'
            f'sans-serif;color:#0f1c2b">{title}</div>'
            f'<div style="font:400 13.5px/1.5 -apple-system,Segoe UI,Arial,'
            f'sans-serif;color:#5b6b7d;margin-top:3px">{body}</div>'
            f'{meta_html}'
            f'<div style="margin-top:8px"><a href="{focus}" '
            f'style="font:600 13px -apple-system,Segoe UI,Arial,sans-serif;'
            f'color:#2f81f7;text-decoration:none">View on the live map '
            f'&rarr;</a></div>'
            f'</td></tr>')
        line = f"[{label}] {e.get('title')} - {e.get('body')}"
        if e.get("meta"):
            line += f" ({e['meta']})"
        if lat and lon:
            line += f"\n  map: {DEMO_URL}/?focus={lat:.5f},{lon:.5f}&k={kind}"
        text_lines.append(line)
    if more > 0:
        rows.append(
            f'<tr><td style="padding:12px 18px;font:400 13px '
            f'-apple-system,Segoe UI,Arial,sans-serif;color:#5b6b7d">'
            f'…and {more} more in this area. The map has everything.'
            f'</td></tr>')
        text_lines.append(f"...and {more} more in this area.")

    first = events[0] if events else {}
    cta_url = (f"{DEMO_URL}/?focus={first['lat']:.5f},{first['lon']:.5f}"
               f"&amp;k={first.get('kind', 'incident')}"
               if first.get("lat") and first.get("lon") else f"{DEMO_URL}/")
    html = f"""\
<body style="margin:0;padding:0;background:#f5f2ea">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"
       style="background:#f5f2ea;padding:24px 12px">
<tr><td align="center">
<table role="presentation" width="560" cellpadding="0" cellspacing="0"
       style="max-width:560px;width:100%">
  <tr><td style="background:#0b1f33;border-radius:14px 14px 0 0;
      padding:16px 20px">
    <span style="font:600 17px Georgia,serif;color:#fff">CommuteScout</span>
    <span style="font:400 12px -apple-system,Segoe UI,Arial,sans-serif;
      color:#9fb4c9"> &nbsp;watch alert</span>
  </td></tr>
  <tr><td style="background:#fffdf7;padding:16px 18px 6px">
    <div style="font:400 13.5px/1.5 -apple-system,Segoe UI,Arial,
      sans-serif;color:#5b6b7d">New in your watch area
      <b style="color:#0f1c2b">{name}</b>:</div>
  </td></tr>
  <tr><td style="background:#fffdf7;padding:0">
    <table role="presentation" width="100%" cellpadding="0"
           cellspacing="0">{''.join(rows)}</table>
  </td></tr>
  <tr><td style="background:#fffdf7;padding:18px;text-align:center">
    <a href="{cta_url}" style="display:inline-block;background:#2f81f7;
      color:#fff;text-decoration:none;font:600 14px -apple-system,
      Segoe UI,Arial,sans-serif;padding:11px 26px;border-radius:9px">
      Open the live map</a>
  </td></tr>
  <tr><td style="background:#fffdf7;border-radius:0 0 14px 14px;
      border-top:1px solid #e3ddd0;padding:14px 18px">
    <div style="font:400 11.5px/1.6 -apple-system,Segoe UI,Arial,
      sans-serif;color:#8a94a3">
      Informational only; may be delayed, incomplete, or wrong. Verify
      with your state's 511 or DOT site before you drive, and never rely
      on this for evacuation or emergency decisions.<br>
      You get these because your
      <a href="{DEMO_URL}/watch" style="color:#8a94a3">CommuteScout watch
      area</a> matched new events. Delete the watch there to stop them.
      Maps &copy; Stadia Maps &copy; OpenMapTiles &copy; OpenStreetMap.
    </div>
  </td></tr>
</table>
</td></tr>
</table>
</body>"""

    text = (f"New in your CommuteScout watch area \"{watch_name}\":\n\n"
            + "\n".join(text_lines)
            + f"\n\nLive map: {DEMO_URL}/\n\n"
            "Informational only; may be delayed, incomplete, or wrong. "
            "Verify with your state's 511 or DOT site before you drive. "
            f"Manage or delete watches: {DEMO_URL}/watch")
    return subject, html, text


async def _email_alert(to_email: str, subject: str, html: str,
                       text: str, reply_to: str | None = None) -> bool:
    if not (RESEND_API_KEY and ALERT_FROM_EMAIL and to_email):
        return False
    road = tools.get_road()
    payload = {"from": ALERT_FROM_EMAIL, "to": [to_email],
               "subject": subject, "html": html, "text": text}
    # reply_to lets a reply reach the person who wrote in, not the
    # from-address (a no-reply alerts mailbox). Resend takes it as a JSON
    # field, so there is no header-injection surface even before the
    # caller's own validation.
    if reply_to:
        payload["reply_to"] = reply_to
    try:
        resp = await road.client.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {RESEND_API_KEY}"},
            json=payload,
            timeout=15,
        )
        if resp.status_code not in (200, 201):
            # Body, not just the code: Resend puts the actual reason
            # (unverified domain, bad key, suppressed address) in there,
            # and without it a delivery outage is unexplainable.
            log.error("email: Resend returned %s: %s", resp.status_code,
                      resp.text[:200])
            return False
        return True
    except Exception:  # noqa: BLE001
        log.exception("email: send to Resend failed")
        return False


# ---- email-link sign-in, sent by us through Resend --------------------
# The client used to call Firebase's sendSignInLinkToEmail, which sent an
# unbranded email from Firebase's template. We now mint the same link
# server-side (sendOobCode with returnOobLink, so Firebase sends nothing)
# and deliver a branded email through Resend instead. Requires the
# runtime SA to hold firebaseauth.users.sendEmail (custom role
# commutescoutAuthLink).
SIGNIN_CONTINUE_URL = DEMO_URL.rstrip("/") + "/watch"


def generate_signin_link(email: str) -> str | None:
    """Mint an email-link sign-in URL without Firebase sending its own
    email. Runs synchronously (google-auth's transport is sync); the
    caller wraps it in asyncio.to_thread. Returns None on any failure so
    the endpoint can fall back cleanly. Never log the returned link: it
    is a bearer sign-in credential."""
    import google.auth
    from google.auth.transport.requests import AuthorizedSession

    try:
        creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"])
        session = AuthorizedSession(creds)
        resp = session.post(
            "https://identitytoolkit.googleapis.com/v1/accounts:sendOobCode",
            json={"requestType": "EMAIL_SIGNIN", "email": email,
                  "continueUrl": SIGNIN_CONTINUE_URL,
                  "canHandleCodeInApp": True, "returnOobLink": True},
            timeout=15)
        if resp.status_code != 200:
            # resp.text carries the reason (bad perms, disabled provider);
            # it does not contain the link on a non-200.
            log.error("signin-link: sendOobCode %s: %s",
                      resp.status_code, resp.text[:200])
            return None
        return resp.json().get("oobLink") or None
    except Exception:  # noqa: BLE001
        log.exception("signin-link: link generation failed")
        return None


def render_signin_email(link: str) -> tuple[str, str, str]:
    """(subject, html, text) for the branded sign-in email. Same shell as
    the watch-alert email so the two read as one product."""
    subject = "Sign in to CommuteScout"
    html = f"""\
<body style="margin:0;padding:0;background:#f5f2ea">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"
       style="background:#f5f2ea;padding:24px 12px">
<tr><td align="center">
<table role="presentation" width="480" cellpadding="0" cellspacing="0"
       style="max-width:480px;width:100%">
  <tr><td style="background:#0b1f33;border-radius:14px 14px 0 0;
      padding:18px 22px">
    <span style="font:600 18px Georgia,serif;color:#fff">CommuteScout</span>
  </td></tr>
  <tr><td style="background:#fffdf7;padding:26px 22px 8px">
    <div style="font:600 18px/1.4 -apple-system,Segoe UI,Arial,sans-serif;
      color:#0f1c2b">Sign in to CommuteScout</div>
    <div style="font:400 14px/1.6 -apple-system,Segoe UI,Arial,sans-serif;
      color:#5b6b7d;margin-top:8px">Tap the button to sign in and set up
      alerts for your watch areas. The link works once and expires
      shortly.</div>
  </td></tr>
  <tr><td style="background:#fffdf7;padding:18px 22px 24px;text-align:center">
    <a href="{link}" style="display:inline-block;background:#2f81f7;
      color:#fff;text-decoration:none;font:600 15px -apple-system,
      Segoe UI,Arial,sans-serif;padding:13px 30px;border-radius:9px">
      Sign in</a>
  </td></tr>
  <tr><td style="background:#fffdf7;border-radius:0 0 14px 14px;
      border-top:1px solid #e3ddd0;padding:14px 22px">
    <div style="font:400 12px/1.6 -apple-system,Segoe UI,Arial,sans-serif;
      color:#8a94a3">If you did not request this, you can ignore this
      email; no one can sign in without the link above.</div>
  </td></tr>
</table>
</td></tr>
</table>
</body>"""
    text = ("Sign in to CommuteScout\n\n"
            "Open this link to sign in and manage your watch areas. It "
            "works once and expires shortly:\n\n"
            f"{link}\n\n"
            "If you did not request this, ignore this email; no one can "
            "sign in without the link.")
    return subject, html, text


# "Tell me when it clears": an alerted event missing this many cycles in
# a row has cleared (one miss is a CHP mirror blinking). Alerts older
# than a day are no longer followed.
CLEAR_MISSES = 2
ALERTED_KEEP_S = 24 * 3600
MAX_QUIET_HELD = 20
_TOP_KIND = {"fire": 0, "chain": 1, "incident": 2, "weather": 3, "closure": 4}


def live_status(matched: list[dict], prev: dict | None, now_ts: float) -> dict:
    """What a watch area has right now, for its line on the watches
    screen ("Quiet since 6:10 AM", "1 crash now", "Chains required")."""
    by_kind: dict[str, int] = {}
    for e in matched:
        by_kind[e["kind"]] = by_kind.get(e["kind"], 0) + 1
    top = None
    if matched:
        e = min(matched, key=lambda e: _TOP_KIND.get(e["kind"], 9))
        top = {"kind": e["kind"], "title": e.get("title") or "",
               "body": e.get("body") or ""}
    prev = prev or {}
    quiet_since = None
    if not matched:
        if not prev.get("count") and prev.get("quiet_since"):
            quiet_since = prev["quiet_since"]
        else:
            quiet_since = datetime.fromtimestamp(now_ts, UTC).isoformat(timespec="seconds")
    return {"count": len(matched), "by_kind": by_kind, "top": top,
            "quiet_since": quiet_since}


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _weather_points(watch: dict) -> list[tuple[float, float]]:
    """Where to ask the Weather Service about a watch: its middle and a
    few points across it. Alerts cover forecast zones (county-sized), so
    a handful of points finds every zone a watch area reaches."""
    if watch.get("type") == "circle":
        c = watch.get("center") or {}
        lat, lon = float(c.get("lat") or 0), float(c.get("lon") or 0)
        r = float(watch.get("radius_km") or 0) * 0.7
        dlat = r / 110.57
        dlon = r / (111.32 * max(0.2, math.cos(math.radians(lat))))
        pts = [(lat, lon), (lat + dlat, lon), (lat - dlat, lon),
               (lat, lon + dlon), (lat, lon - dlon)]
    else:
        pairs = [(float(p["lat"]), float(p["lon"])) if isinstance(p, dict)
                 else (float(p[0]), float(p[1]))
                 for p in watch.get("points") or []]
        if not pairs:
            return []
        if watch.get("type") == "polygon":
            mid = (sum(p[0] for p in pairs) / len(pairs),
                   sum(p[1] for p in pairs) / len(pairs))
            pairs = [mid, *pairs]
        n = MAX_WEATHER_POINTS
        if len(pairs) > n:
            pairs = [pairs[round(i * (len(pairs) - 1) / (n - 1))]
                     for i in range(n)]
        pts = pairs
    return pts[:MAX_WEATHER_POINTS]


async def _weather_events(watch: dict) -> list[dict]:
    """The National Weather Service alerts in force over a watch area,
    as watchable events. Never raises: a Weather Service outage costs
    weather alerts, nothing else."""
    from ca_roads.feeds import nws as nws_feed

    try:
        alerts = await nws_feed.alerts_at_points(
            tools.get_road().client, _weather_points(watch), with_ids=True)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for a in alerts:
        event = a.get("event") or "Weather alert"
        point = a.get("point") or (None, None)
        out.append({
            "id": "nws:" + hashlib.sha1(
                str(a.get("id") or a.get("headline") or event).encode()
            ).hexdigest()[:20],
            "kind": "weather", "lat": point[0], "lon": point[1],
            "title": event,
            "body": (a.get("headline") or a.get("areas") or "")[:300],
            "meta": "National Weather Service",
            "src_id": wf.NWS, "raw_type": event,
            "subtype": wf.classify("weather", event),
        })
    return out


# The learned report-type catalog is kept in Firestore so a restart does
# not forget the categories each state's feeds publish. Loaded once,
# saved at most this often when something new was learned.
CATALOG_SAVE_SECONDS = 30 * 60
_catalog_io = {"loaded": False, "saved": 0.0}


async def _load_catalog() -> None:
    if _catalog_io["loaded"]:
        return
    _catalog_io["loaded"] = True
    getter = getattr(get_store(), "get_meta", None)
    if getter is None:
        return
    with contextlib.suppress(Exception):
        wf.load_snapshot(((await getter("report_types")) or {}).get("sources"))


async def _save_catalog() -> None:
    now = time.time()
    if now - _catalog_io["saved"] < CATALOG_SAVE_SECONDS or not wf.take_dirty():
        return
    setter = getattr(get_store(), "set_meta", None)
    if setter is None:
        return
    _catalog_io["saved"] = now
    try:
        await setter("report_types", {
            "sources": wf.catalog_snapshot(),
            "updated_at": datetime.now(UTC).isoformat(timespec="seconds")})
    except Exception:  # noqa: BLE001 - the catalog is a convenience
        log.exception("checker: could not save the report-type catalog")


async def run_check_cycle() -> dict:
    """One pass over every active watch: new matching events get pushed
    (and emailed when configured), then the seen-set advances. First run
    of a watch seeds the seen-set silently so creating a watch does not
    dump the current backlog on the user."""
    store = get_store()
    events = await _collect_events()
    # Feed the historical archive every cycle: recording started long
    # before the features that read it, because history cannot be
    # backfilled. Failures are swallowed inside observe().
    from ca_roads_demo import archive, tollprices
    archive_stats = await archive.observe(events)
    # What is live and what just cleared, for a phone asking about an
    # alert it was sent (/api/event-status).
    from ca_roads_demo import event_status
    event_status.note_cycle(events)
    # Toll price history rides the same cycle: cached prices only, one
    # row per changed (corridor, entry, destination). Never raises.
    await tollprices.observe()
    # Learn which report and source types each state's feeds publish,
    # for the watch form's "where the shape is" options.
    await _load_catalog()
    wf.observe(events, _coverage_areas(), in_california)
    await _save_catalog()
    watches = await store.list_watches()
    users: dict[str, dict | None] = {}
    # One push-subs read per user per cycle, not per matched event: a
    # user has few devices and up to five watches, so re-fetching inside
    # the alert loop was an N+1 Firestore amplification.
    subs_by_uid: dict[str, list] = {}

    async def push_subs_for(uid: str) -> list:
        if uid not in subs_by_uid:
            subs_by_uid[uid] = await store.list_push_subs(uid)
        return subs_by_uid[uid]
    stats = {"watches": len(watches), "events": len(events),
             "alerts": 0, "pushes": 0, "emails": 0,
             "archived": archive_stats.get("archived", 0)}

    for watch in watches:
        # Per-watch isolation: a Firestore/push/email error on one watch
        # must not abort the cycle and skip every watch after it (events
        # that appear-and-clear inside a skipped gap go unalerted for
        # good). Log and move on.
        try:
            if not watch.get("active"):
                continue
            uid = watch.get("uid", "")
            if uid not in users:
                users[uid] = await store.get_user(uid)
            user = users[uid]
            if not user or user.get("status") != "approved":
                continue

            # Kind and report-type filters first (cheap), then place.
            matched = [e for e in events
                       if wf.passes(watch, e)
                       and watch_matches(watch, e["lat"], e["lon"])]
            if "weather" in (watch.get("kinds") or []):
                # Asked at the watch's own points, so already in place.
                matched += [e for e in await _weather_events(watch)
                            if wf.passes(watch, e)]
            prefs = user.get("prefs") or {}
            name = watch.get("name", "Watch")
            push_on = (prefs.get("alerts_push", True)
                       and watch.get("channels", {}).get("push", True))
            email_on = (prefs.get("alerts_email", True)
                        and watch.get("channels", {}).get("email"))
            quiet = (watch.get("quiet_hours", True)
                     and in_quiet_hours(prefs, time.time()))
            follow = bool(prefs.get("notify_clears"))
            doc: dict = {}
            live = live_status(matched, watch.get("live"), time.time())
            prev_live = {k: v for k, v in (watch.get("live") or {}).items()
                         if k != "updated_at"}
            if live != prev_live:
                doc["live"] = {**live, "updated_at": datetime.now(UTC).isoformat(
                    timespec="seconds")}
            alerted = {k: dict(v) for k, v in (watch.get("alerted") or {}).items()}
            held_quiet = list(watch.get("quiet_held") or [])
            raw_seen = await store.get_seen(watch["id"])
            first_run = raw_seen is None
            now_ts = time.time()
            if isinstance(raw_seen, dict):
                # Age out at read time too: an id past the grace window is
                # forgotten, so its reopen counts as fresh news.
                seen = {i: ts for i, ts in raw_seen.items()
                        if now_ts - ts < SEEN_GRACE_SECONDS}
            elif raw_seen:
                seen = {i: now_ts for i in raw_seen}
            else:
                seen = {}
            fresh = [e for e in matched if e["id"] not in seen]
            held: set[str] = set()

            if quiet and not first_run and fresh:
                # Quiet hours: nothing goes out; the events wait for one
                # summary when the window ends (if the account wants it).
                for e in fresh:
                    held_quiet.append({"id": e["id"], "kind": e.get("kind"),
                                       "title": e.get("title") or ""})
                held_quiet = held_quiet[-MAX_QUIET_HELD:]
                doc["quiet_held"] = held_quiet
                stats["quiet_held"] = stats.get("quiet_held", 0) + len(fresh)
                fresh = []
            if not quiet and held_quiet:
                q = prefs.get("quiet_hours") or {}
                if q.get("summary", True) and push_on:
                    n = len(held_quiet)
                    titles = "; ".join(h["title"] for h in held_quiet[:3] if h.get("title"))
                    sent = await _push_to_subs(await push_subs_for(uid), {
                        "title": f"{name}: {_plural(n, 'alert')} during quiet hours",
                        "body": titles or "Open the app to see them.",
                        "url": f"{DEMO_URL}/watch",
                        "event": {"kind": "summary", "watch": name, "count": n,
                                  "sent_at": int(time.time())},
                    })
                    stats["pushes"] += sent
                doc["quiet_held"] = []

            if not first_run and fresh:
                batch = fresh[:MAX_ALERTS_PER_WATCH_CYCLE]
                overflow = len(fresh) - len(batch)
                tried = delivered = 0
                for event in batch:
                    stats["alerts"] += 1
                    title = f"{watch.get('name', 'Watch')}: {event['title']}"
                    if push_on:
                        subs = await push_subs_for(uid)
                        lat, lon = event.get("lat"), event.get("lon")
                        # Weather alerts cover zones, not a point on a
                        # road: they open the watch page, not the map.
                        click = (f"{DEMO_URL}/?focus={lat:.5f},{lon:.5f}"
                                 f"&k={event.get('kind', 'incident')}"
                                 if lat and lon and event.get("kind") != "weather"
                                 else f"{DEMO_URL}/watch")
                        sent = await _push_to_subs(subs, {
                            "title": title, "body": event["body"],
                            "url": click,
                            # What the apps need to open this very event
                            # and ask what became of it (/api/event-status).
                            "event": {
                                "id": event["id"],
                                "kind": event.get("kind", "incident"),
                                "lat": lat, "lon": lon,
                                "title": event["title"],
                                "body": event["body"],
                                "watch": watch.get("name", "Watch"),
                                "sent_at": int(time.time()),
                                "lane_layout": event.get("lane_layout"),
                            },
                        })
                        stats["pushes"] += sent
                        tried += 1 if subs else 0
                        delivered += sent
                        if sent and follow:
                            alerted[event["id"]] = {
                                "kind": event.get("kind"),
                                "title": event.get("title") or "",
                                "body": event.get("body") or "",
                                "lat": event.get("lat"), "lon": event.get("lon"),
                                "at": time.time(), "miss": 0}
                # One email per watch per cycle: pushes are per event, but
                # a busy cycle as eight separate emails reads as spam.
                if email_on:
                    subject, body_html, body_text = render_alert_email(
                        watch.get("name", "Watch area"), batch, overflow)
                    ok = await _email_alert(user.get("email") or "", subject,
                                            body_html, body_text)
                    stats["emails"] += 1 if ok else 0
                    tried += 1
                    delivered += 1 if ok else 0
                if tried and not delivered:
                    # Nothing reached the user: keep the batch unseen so
                    # the next cycle tries again, a bounded number of times.
                    if len(_delivery_retries) > 10_000:
                        _delivery_retries.clear()
                    for e in batch:
                        key = (watch["id"], e["id"])
                        n = _delivery_retries.get(key, 0)
                        if n < MAX_DELIVERY_RETRIES:
                            _delivery_retries[key] = n + 1
                            held.add(e["id"])
                    if held:
                        stats["held"] = stats.get("held", 0) + len(held)
                        log.warning("checker: watch %s: no channel delivered; "
                                    "holding %d alerts for the next cycle",
                                    watch["id"], len(held))
                for e in batch:
                    if e["id"] not in held:
                        _delivery_retries.pop((watch["id"], e["id"]), None)

            # Union with a grace window instead of replacing: flapping
            # feeds (CHP mirrors disagree cycle to cycle) must not
            # re-alert the same event every time it blinks back. Ids
            # absent longer than the grace window age out, so a genuine
            # reopen still alerts.
            for e in matched:
                if e["id"] not in held:
                    seen[e["id"]] = now_ts
            pruned = {i: ts for i, ts in seen.items()
                      if now_ts - ts < SEEN_GRACE_SECONDS}
            await store.set_seen(watch["id"], pruned)

            # Tell me when it clears: one follow-up per alerted event.
            if alerted:
                live_ids = {e["id"] for e in matched}
                for eid, rec in list(alerted.items()):
                    if now_ts - float(rec.get("at") or 0) > ALERTED_KEEP_S:
                        del alerted[eid]
                    elif eid in live_ids:
                        rec["miss"] = 0
                    elif rec.get("miss", 0) + 1 < CLEAR_MISSES:
                        rec["miss"] = rec.get("miss", 0) + 1
                    else:
                        del alerted[eid]
                        if quiet or not push_on or not follow:
                            continue
                        sent = await _push_to_subs(await push_subs_for(uid), {
                            "title": f"{name}: cleared",
                            "body": f"{rec.get('title') or 'The event'} has cleared",
                            "url": f"{DEMO_URL}/watch",
                            "event": {"id": eid, "kind": rec.get("kind") or "incident",
                                      "lat": rec.get("lat"), "lon": rec.get("lon"),
                                      "title": rec.get("title") or "",
                                      "body": rec.get("body") or "",
                                      "watch": name, "status": "cleared",
                                      "sent_at": int(time.time())},
                        })
                        stats["pushes"] += sent
                        stats["clears"] = stats.get("clears", 0) + 1
            if alerted != (watch.get("alerted") or {}):
                doc["alerted"] = alerted
            if doc and not await store.update_watch_if_exists(watch["id"], doc):
                # Deleted mid-cycle: drop the seen state written above too.
                log.info("checker: watch %s was deleted mid-cycle", watch["id"])
                await store.delete_watch(watch["id"])
        except Exception:  # noqa: BLE001 - isolate one bad watch
            stats["errors"] = stats.get("errors", 0) + 1
            log.exception("checker: watch %s failed; skipping",
                          watch.get("id"))
            continue
    return stats


async def api_check_watches(request: Request) -> JSONResponse:
    """Cloud Scheduler entry point (also runnable by an admin)."""
    if not await verify_scheduler(request):
        admin = await _require_admin(request)
        if not admin:
            # The scheduler ping being rejected means alerts have stopped;
            # verify_scheduler logs the cause. This records the outcome.
            log.error("scheduler: check request not authorized (alerts "
                      "will not run this cycle)")
            return _err("not authorized", 403)
    if _scheduler_check_lock.locked():
        return JSONResponse({"skipped": "check already running"})
    async with _scheduler_check_lock:
        stats = await run_check_cycle()
    return JSONResponse(stats)
