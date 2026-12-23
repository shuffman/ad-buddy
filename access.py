"""
Cloudflare Access identity and the per-user daily ad quota.

Cloudflare Access sits in front of the site and decides who may reach it at all.
Every request it lets through carries a signed JWT (Cf-Access-Jwt-Assertion);
verifying that here is what makes the email inside it trustworthy, since the
origin can also be reached directly with a forged email header.
"""

import logging
import os
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import jwt

log = logging.getLogger("uvicorn.error")

TEAM_DOMAIN = os.environ.get("CF_ACCESS_TEAM_DOMAIN", "https://wild-unit-225c.cloudflareaccess.com")
AUD = os.environ.get("CF_ACCESS_AUD", "")
AUTH_DISABLED = os.environ.get("AUTH_DISABLED") == "1"   # local development only
ADMIN_EMAILS = {
    e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()
}
FRIEND_DAILY_LIMIT = int(os.environ.get("FRIEND_DAILY_LIMIT", "3"))
QUOTA_TZ = ZoneInfo("America/Los_Angeles")

_jwks = jwt.PyJWKClient(f"{TEAM_DOMAIN}/cdn-cgi/access/certs", cache_keys=True)

# On Cloudflare the count is kept by the Worker (worker/src/index.js), because the
# container's memory is lost whenever it sleeps. Without QUOTA_URL (local runs)
# it is counted in memory here.
QUOTA_URL = os.environ.get("QUOTA_URL", "")

# (email, YYYY-MM-DD) → ads started that day.
_usage: dict[tuple[str, str], int] = {}
_pending: dict[str, tuple[str, str]] = {}   # charge → its key in _usage


class AccessDenied(Exception):
    pass


def identify(token: str | None) -> str:
    """Return the verified email for a request's Access JWT, or raise AccessDenied."""
    if AUTH_DISABLED:
        return "dev@localhost"
    if not AUD:
        raise AccessDenied("CF_ACCESS_AUD is not configured")
    if not token:
        raise AccessDenied("missing Cloudflare Access token")
    try:
        key = _jwks.get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=["RS256"], audience=AUD, issuer=TEAM_DOMAIN)
    except jwt.PyJWTError as e:
        raise AccessDenied(f"invalid Cloudflare Access token: {e}") from e
    email = claims.get("email", "").lower()
    if not email:
        raise AccessDenied("Cloudflare Access token has no email")
    return email


def is_admin(email: str) -> bool:
    return AUTH_DISABLED or email in ADMIN_EMAILS


def _today() -> str:
    return datetime.now(QUOTA_TZ).date().isoformat()


def _quota(op: str, email: str, **extra) -> dict:
    r = httpx.post(f"{QUOTA_URL}/{op}", json={"email": email, "day": _today(), **extra}, timeout=10)
    r.raise_for_status()
    return r.json()


def remaining(email: str) -> int | None:
    """Ads left today; None means unlimited."""
    if is_admin(email):
        return None
    used = _quota("used", email)["used"] if QUOTA_URL else _usage.get((email, _today()), 0)
    return max(0, FRIEND_DAILY_LIMIT - used)


def new_charge() -> str:
    return uuid.uuid4().hex


def try_consume(email: str, charge: str) -> bool:
    """Count one ad against today's quota. False if the quota is used up.

    `charge` names this ad. The Worker holds it as pending until settle() or
    refund(), and gives back whatever is pending when the container restarts, so
    a job that dies with its container does not cost the friend an ad.
    """
    if is_admin(email):
        return True
    if QUOTA_URL:
        return _quota("consume", email, charge=charge, limit=FRIEND_DAILY_LIMIT)["ok"]
    key = (email, _today())
    if _usage.get(key, 0) >= FRIEND_DAILY_LIMIT:
        return False
    _usage[key] = _usage.get(key, 0) + 1
    _pending[charge] = key
    return True


def settle(email: str, charge: str) -> None:
    """The ad was made: the charge stands."""
    _finish("settle", email, charge)


def refund(email: str, charge: str) -> None:
    """Give back an ad whose job failed. Safe to repeat."""
    _finish("refund", email, charge)


def _finish(op: str, email: str, charge: str) -> None:
    if is_admin(email):
        return
    if not QUOTA_URL:
        key = _pending.pop(charge, None)
        if key and op == "refund":
            _usage[key] -= 1
        return
    for attempt in range(3):
        try:
            _quota(op, email, charge=charge)
            return
        except httpx.HTTPError as e:
            log.warning("quota %s failed (try %d of 3): %r", op, attempt + 1, e)
            time.sleep(1 + attempt)
    log.error("quota %s gave up; the charge is released when the container next starts", op)


# ── Who published which ad ────────────────────────────────────────────────────
#
# Kept by the Worker, not in the forsale repo, which is public.

_owners: dict[str, str] = {}   # slug → email; local runs only


def claim(slug: str, email: str) -> None:
    """Record who published an ad."""
    if not QUOTA_URL:
        _owners[slug] = email
        return
    for attempt in range(3):
        try:
            _quota("own", email, slug=slug)
            return
        except httpx.HTTPError as e:
            log.warning("recording the owner of %s failed (try %d of 3): %r", slug, attempt + 1, e)
            time.sleep(1 + attempt)
    log.error("the owner of %s was not recorded; only an admin can take it down", slug)


def owned(email: str) -> set[str]:
    """The ads this person published."""
    if not QUOTA_URL:
        return {slug for slug, e in _owners.items() if e == email}
    return set(_quota("owned", email)["slugs"])
