import os
import re
import hmac
import time
import json
import hashlib
import secrets
import asyncio
import urllib.parse
from pathlib import Path
from aiohttp import web
import aiohttp

from web.cache import StatCache, format_event
from web.sse import SSEHub
from web.anonymize import redact_global_stats, pseudonym_user, pseudonym_guild, using_fallback_salt
from infra.redis_cache import cache_get, cache_set, cache_delete, cache_set_nx
from infra.admin_rpc import call_admin_rpc, fire_admin_rpc
from infra.guild_notify import publish_guild_notify
from config.achievements import ACHIEVEMENTS
from config.shop import COSMETIC_META
from config.stocks import (
    REAL_STOCKS, ETF_TICKER, ETF_INFO, PENNY_STOCKS,
    ALL_TICKERS, TURBO_MIN_COST, _PERIOD_SECONDS,
    ADR_TICKERS, LSE_TICKERS, TSE_TICKERS, PENNY_TICKERS,
)
from config.market_hours import is_market_hours, all_exchange_status

PORT = int(os.getenv("PORT", 8080))
HOST = os.getenv("HOST", "127.0.0.1")
_runner = None
_cache: StatCache | None = None

LEADERBOARD_LIMIT = 25

_SESSION_TTL         = 60 * 60 * 24 * 30
_DISCORD_SESSION_TTL = 60 * 60 * 24 * 7

_DISCORD_API       = "https://discord.com/api/v10"
_DISCORD_TOKEN_URL = f"{_DISCORD_API}/oauth2/token"
_DISCORD_USER_URL  = f"{_DISCORD_API}/users/@me"

_RATE_WINDOW  = 60 * 5
_RATE_LIMIT   = 5
_failed_attempts: dict[str, list[float]] = {}

_PUBLIC_RATE_WINDOW = 60
_PUBLIC_RATE_LIMIT  = 120
_public_hits: dict[str, list[float]] = {}

_TEMPLATE_DIR = Path(__file__).parent / 'templates'
_PARTIAL_DIR = _TEMPLATE_DIR / 'partials'
_INCLUDE_RE = re.compile(r'<!--#include\s+([a-zA-Z0-9_-]+)\s*-->')
_INCLUDE_MAX_DEPTH = 4


def _read_template_sync(name: str, depth: int = 0) -> str:
    text = (_TEMPLATE_DIR / name).read_text(encoding='utf-8')
    if depth >= _INCLUDE_MAX_DEPTH:
        return text

    def _sub(match: re.Match) -> str:
        partial = _PARTIAL_DIR / f'{match.group(1)}.html'
        resolved = partial.resolve()
        if not str(resolved).startswith(str(_PARTIAL_DIR.resolve())) or not resolved.is_file():
            return ''
        return _read_template_sync(str(resolved.relative_to(_TEMPLATE_DIR)), depth + 1)

    return _INCLUDE_RE.sub(_sub, text)


async def _load_template(name: str) -> str:
    return await asyncio.to_thread(_read_template_sync, name)


_SUSPENDED_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Site Suspended</title>
<meta name="robots" content="noindex, nofollow">
<style>
  html,body{height:100%;margin:0;display:flex;align-items:center;justify-content:center;background:#0b0b0c;color:#e6e6e6;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;}
  p{font-size:1.15rem;text-align:center;padding:0 1.5rem;}
</style>
</head>
<body>
<p>This website has been temporarily suspended by the owner.</p>
</body>
</html>
"""


def _site_suspended() -> bool:
    return os.getenv("SITE_SUSPENDED", "").strip().lower() in ("1", "true", "yes", "on")


@web.middleware
async def _suspended_middleware(request, handler):
    """When SITE_SUSPENDED is set, short-circuit every request with a static
    suspension notice, ahead of auth/rate-limit/routing so it applies to
    every endpoint (pages, API, webhooks, static) with no other code path."""
    if _site_suspended():
        return web.Response(
            text=_SUSPENDED_HTML,
            content_type="text/html",
            status=503,
            headers={"Cache-Control": "no-store"},
        )
    return await handler(request)


@web.middleware
async def _not_found_middleware(request, handler):
    """Serve the branded 404 for page requests, anywhere on the domain.

    Only for navigations: API callers keep their JSON/empty 404 so client code
    that checks res.ok still behaves, and a missing static asset stays a plain
    404 rather than an HTML body pretending to be a stylesheet.
    """
    try:
        return await handler(request)
    except web.HTTPNotFound as not_found:
        path = request.path
        accepts_html = "text/html" in request.headers.get("Accept", "")
        if path.startswith(("/api/", "/static/", "/webhooks/")) or not accepts_html:
            raise
        try:
            body = await _load_template("404.html")
        except Exception:
            # No branded page available: keep the plain 404 instead of a 500.
            raise not_found
        return web.Response(
            text=body,
            content_type="text/html",
            status=404,
            headers={"Cache-Control": "no-store"},
        )


async def _is_authed(request) -> bool:
    admin_token = os.getenv("ADMIN_TOKEN", "")
    if not admin_token:
        return False
    cookie = request.cookies.get("auth", "")
    if not cookie:
        return False
    return bool(await cache_get(f"websession:{cookie}"))


_TRUSTED_PROXIES = {"127.0.0.1", "::1"}


def _client_ip(request) -> str:
    # X-Forwarded-For is client-controlled and is ignored. X-Real-IP is only
    # trusted when the request comes from the local reverse proxy (nginx).
    peer = request.remote or ""
    if peer in _TRUSTED_PROXIES:
        real_ip = request.headers.get("X-Real-IP", "").strip()
        if real_ip:
            return real_ip
    return peer


def _admin_ip_allowed(request) -> bool:
    allowlist = [ip.strip() for ip in os.getenv("ADMIN_ALLOWED_IPS", "").split(",") if ip.strip()]
    if not allowlist:
        return True
    return _client_ip(request) in allowlist


def _require_admin_ip(handler):
    async def middleware(request):
        if not _admin_ip_allowed(request):
            raise web.HTTPForbidden(text="Access denied.")
        return await handler(request)
    return middleware


# ── Admin roles / capabilities ───────────────────────────────────────────────
# ADMIN_TOKEN is one shared secret: it can authorise, but it cannot attribute an
# action or restrict it. Roles are keyed to a Discord account instead, so a
# gacha reviewer signs in with Discord and never needs the token at all.
ROLE_CAPS: dict[str, set[str]] = {
    "owner":          {"gacha", "users", "broadcast", "system", "logs", "team", "appearance"},
    "admin":          {"gacha", "users", "broadcast", "system", "logs"},
    "gacha_reviewer": {"gacha"},
}
ROLE_LABELS = {
    "owner":          "Owner",
    "admin":          "Admin",
    "gacha_reviewer": "Gacha Reviewer",
}


def _env_owner_ids() -> set[int]:
    """Bootstrap owners from env so a fresh deploy is never locked out."""
    ids = set()
    for part in os.getenv("ADMIN_DISCORD_IDS", "").split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return ids


async def _admin_identity(request) -> dict | None:
    """Resolve who is acting, and what they may do.

    Two ways in:
      * a Discord account carrying a role (the normal path for the team)
      * the ADMIN_TOKEN session (owner-level break-glass for the operator)
    """
    cached = request.get("_identity")
    if cached is not None:
        return cached or None

    session = await _discord_session(request)
    identity = None

    if session:
        did = int(session.get("discord_id", 0))
        role = None
        if did in _env_owner_ids():
            role = "owner"
        else:
            db = request.app.get("db")
            if db is not None:
                try:
                    role = await db.get_admin_role(did)
                except Exception:
                    role = None
        if role in ROLE_CAPS:
            if role != "owner" or did not in _env_owner_ids():
                db = request.app.get("db")
                if db is not None:
                    try:
                        await db.touch_admin_username(did, session.get("username", ""))
                    except Exception:
                        pass
            identity = {
                "via":        "discord",
                "discord_id": did,
                "username":   session.get("username", ""),
                "avatar":     session.get("avatar", ""),
                "role":       role,
                "caps":       ROLE_CAPS[role],
            }

    if identity is None and await _is_authed(request):
        # Token holder. Keeps full access, but carries the linked Discord name
        # when there is one so review actions stay attributable.
        identity = {
            "via":        "token",
            "discord_id": int(session["discord_id"]) if session else None,
            "username":   (session or {}).get("username", ""),
            "avatar":     (session or {}).get("avatar", ""),
            "role":       "owner",
            "caps":       ROLE_CAPS["owner"],
        }

    request["_identity"] = identity or False
    return identity


def _require_admin(handler):
    async def middleware(request):
        if not _admin_ip_allowed(request):
            raise web.HTTPForbidden(text="Access denied.")
        if await _admin_identity(request):
            return await handler(request)
        next_url = urllib.parse.quote(str(request.rel_url), safe='')
        raise web.HTTPFound(f"/social-credit/login?next={next_url}")
    return middleware


def _require_cap(cap: str):
    """Gate a route on a capability. JSON 403 so the panel can explain itself."""
    def decorator(handler):
        async def middleware(request):
            identity = await _admin_identity(request)
            if not identity:
                return web.json_response({
                    "error": "Not signed in.",
                    "needs_login": True,
                    "login_url": "/social-credit/auth/discord?next=/social-credit/admin",
                }, status=401)
            if cap not in identity["caps"]:
                return web.json_response({
                    "error": f"Your role ({ROLE_LABELS.get(identity['role'], identity['role'])}) "
                             f"cannot perform this action.",
                    "missing_cap": cap,
                }, status=403)
            return await handler(request)
        return middleware
    return decorator


def _mount_vn_editor(app) -> None:
    """
    Serve the VN scene editor from the main web service, gated on the same
    Discord login as /admin plus the "gacha" capability, so gacha reviewers can
    author episodes without a local checkout or an SSH tunnel.

    The editor lives in scripts/, which is not version controlled, so a deploy
    built from git legitimately may not have it. Its absence is logged and
    skipped rather than taking the whole web service down.
    """
    try:
        from scripts.vn_editor.db import close_pool
        from scripts.vn_editor.routes import (
            backgrounds, characters, portability, scenes, stories, upload,
        )
        from scripts.vn_editor.routes import config as vn_config
    except Exception as exc:
        print(f"[web] VN editor not mounted ({exc.__class__.__name__}: {exc})")
        return

    def _guard(handler):
        return _require_admin(_require_cap("gacha")(handler))

    mounted = 0
    for module in (stories, scenes, portability, backgrounds, characters, upload, vn_config):
        for route in module.routes:
            app.router.add_route(route.method, route.path, _guard(route.handler))
            mounted += 1

    static_dir = Path(__file__).parent.parent / "scripts" / "vn_editor" / "static"
    index_file = static_dir / "index.html"

    async def _vn_index(request):
        return web.FileResponse(index_file)

    async def _vn_static(request):
        target = (static_dir / request.match_info["filename"]).resolve()
        if not str(target).startswith(str(static_dir.resolve())) or not target.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(target, headers={"Cache-Control": "no-store"})

    app.router.add_get("/social-credit/vn", _require_admin(_require_cap("gacha")(_vn_index)))
    app.router.add_get("/vn/static/{filename:.+}", _vn_static)

    async def _close_vn_pool(_app):
        try:
            await close_pool()
        except Exception:
            pass

    app.on_cleanup.append(_close_vn_pool)
    print(f"[web] VN editor mounted at /social-credit/vn ({mounted} API routes, gacha capability)")


def _is_public_rate_limited(request) -> bool:
    ip = _client_ip(request)
    now = time.time()
    hits = [t for t in _public_hits.get(ip, []) if now - t < _PUBLIC_RATE_WINDOW]
    if len(hits) >= _PUBLIC_RATE_LIMIT:
        _public_hits[ip] = hits
        return True
    hits.append(now)
    _public_hits[ip] = hits
    return False


def _rate_limit_public(handler):
    async def middleware(request):
        if _is_public_rate_limited(request):
            return web.json_response({"error": "Too many requests."}, status=429)
        return await handler(request)
    return middleware


async def _handle_login(request):
    return web.Response(text=await _load_template('login.html'), content_type='text/html')


async def _handle_auth(request):
    admin_token = os.getenv("ADMIN_TOKEN", "")
    ip = _client_ip(request)

    now = time.time()
    attempts = _failed_attempts.get(ip, [])
    attempts = [t for t in attempts if now - t < _RATE_WINDOW]
    if len(attempts) >= _RATE_LIMIT:
        return web.Response(status=429)

    try:
        body = await request.json()
    except Exception:
        return web.Response(status=400)

    provided = body.get("token", "")
    if not admin_token or not hmac.compare_digest(provided, admin_token):
        attempts.append(now)
        _failed_attempts[ip] = attempts
        return web.Response(status=403)

    _failed_attempts.pop(ip, None)
    session_token = secrets.token_hex(32)
    await cache_set(f"websession:{session_token}", "1", ex=_SESSION_TTL)
    response = web.Response(status=200)
    response.set_cookie("auth", session_token, httponly=True, secure=True, samesite="Strict", max_age=_SESSION_TTL)
    return response


def _discord_redirect_uri(request) -> str:
    base = os.getenv("DISCORD_REDIRECT_URI", "")
    if base:
        return base
    # nginx passes the original Host header through; X-Forwarded-Host is
    # client-controlled and ignored. The scheme is only taken from the local proxy.
    scheme = "http"
    if (request.remote or "") in _TRUSTED_PROXIES:
        scheme = request.headers.get("X-Forwarded-Proto", "http")
    return f"{scheme}://{request.host}/social-credit/auth/discord/callback"


async def _discord_session(request) -> dict | None:
    cookie = request.cookies.get("discord_auth", "")
    if not cookie:
        return None
    raw = await cache_get(f"discordSession:{cookie}")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def _require_reviewer(handler):
    """Gacha review actions must be attributable to a Discord account.

    The token path can reach these routes, but only if a Discord account is
    also linked in the same browser — otherwise there is nobody to record.
    """
    async def middleware(request):
        identity = await _admin_identity(request)
        if not identity or "gacha" not in identity["caps"]:
            return web.json_response({
                "error": "You do not have gacha review permission.",
                "missing_cap": "gacha",
            }, status=403)
        if not identity.get("discord_id"):
            return web.json_response({
                "error": "Link a Discord account before approving or rejecting "
                         "submissions, so the decision can be attributed.",
                "needs_discord_login": True,
                "login_url": "/social-credit/auth/discord?next=/social-credit/admin",
            }, status=403)
        return await handler(request)
    return middleware


def _moderator_name(request) -> str:
    return (request.get("_identity") or {}).get("username", "") or ""


def _moderator_id(request) -> int | None:
    rid = (request.get("_identity") or {}).get("discord_id")
    return int(rid) if rid else None


def _require_discord(handler):
    async def middleware(request):
        if not await _discord_session(request):
            raise web.HTTPFound(f"/social-credit/auth/discord?next={urllib.parse.quote(str(request.rel_url))}")
        return await handler(request)
    return middleware


async def _handle_discord_auth(request):
    client_id    = os.getenv("DISCORD_CLIENT_ID", "")
    redirect_uri = _discord_redirect_uri(request)
    next_url     = request.rel_url.query.get("next", "/social-credit/account")
    next_safe    = next_url if (next_url.startswith("/social-credit/") or next_url == "/social-credit") else "/social-credit/account"

    nonce = secrets.token_urlsafe(16)
    await cache_set(f"oauthNonce:{nonce}", next_safe, ex=300)
    state = f"{nonce}.{urllib.parse.quote(next_safe, safe='')}"

    params = urllib.parse.urlencode({
        "client_id":     client_id,
        "redirect_uri":  redirect_uri,
        "response_type": "code",
        "scope":         "identify",
        "state":         state,
    })
    raise web.HTTPFound(f"https://discord.com/api/oauth2/authorize?{params}")


def _is_safe_next(path: str) -> bool:
    return path == "/social-credit" or path.startswith("/social-credit/")


async def _handle_discord_callback(request):
    code  = request.rel_url.query.get("code", "")
    state = request.rel_url.query.get("state", "")
    if not code or not state:
        raise web.HTTPFound("/social-credit/account")

    nonce, _, encoded_next = state.partition(".")
    fallback = urllib.parse.unquote(encoded_next) if encoded_next else ""
    if not _is_safe_next(fallback):
        fallback = "/social-credit/account"

    cached = await cache_get(f"oauthNonce:{nonce}")
    if not cached:
        raise web.HTTPFound(f"{fallback}?error=oauth_expired")
    await cache_delete(f"oauthNonce:{nonce}")
    next_safe = cached.decode() if isinstance(cached, bytes) else cached
    if not _is_safe_next(next_safe):
        next_safe = fallback

    client_id     = os.getenv("DISCORD_CLIENT_ID", "")
    client_secret = os.getenv("DISCORD_CLIENT_SECRET", "")
    redirect_uri  = _discord_redirect_uri(request)

    _timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=_timeout) as session:
            async with session.post(_DISCORD_TOKEN_URL, data={
                "client_id":     client_id,
                "client_secret": client_secret,
                "grant_type":    "authorization_code",
                "code":          code,
                "redirect_uri":  redirect_uri,
            }) as resp:
                if resp.status != 200:
                    raise web.HTTPFound(f"{fallback}?error=oauth_failed")
                token_data = await resp.json(content_type=None)

            access_token = token_data.get("access_token", "")
            if not access_token:
                raise web.HTTPFound(f"{fallback}?error=oauth_failed")
            async with session.get(_DISCORD_USER_URL, headers={
                "Authorization": f"Bearer {access_token}"
            }) as resp:
                if resp.status != 200:
                    raise web.HTTPFound(f"{fallback}?error=oauth_failed")
                user = await resp.json(content_type=None)
    except web.HTTPFound:
        raise
    except Exception:
        raise web.HTTPFound(f"{fallback}?error=oauth_failed")

    session_token = secrets.token_hex(32)
    payload = json.dumps({
        "discord_id": int(user["id"]),
        "username":   user.get("username", ""),
        "avatar":     user.get("avatar", ""),
    })
    await cache_set(f"discordSession:{session_token}", payload, ex=_DISCORD_SESSION_TTL)

    response = web.HTTPFound(next_safe)
    response.set_cookie(
        "discord_auth", session_token,
        httponly=True, secure=True, samesite="Lax",
        max_age=_DISCORD_SESSION_TTL,
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    raise response


async def _handle_discord_logout(request):
    cookie = request.cookies.get("discord_auth", "")
    if cookie:
        await cache_delete(f"discordSession:{cookie}")
    if request.method == "POST":
        resp = web.Response(
            text='{"ok":true}', content_type="application/json",
            headers={"Cache-Control": "no-store"},
        )
        resp.set_cookie("discord_auth", "", max_age=0, path="/", secure=True, httponly=True, samesite="Lax")
        return resp
    next_url  = request.rel_url.query.get("next", "")
    next_safe = next_url if (next_url.startswith("/social-credit/") or next_url == "/social-credit") else "/social-credit/wishlist"
    response  = web.HTTPFound(next_safe)
    response.set_cookie("discord_auth", "", max_age=0, path="/", secure=True, httponly=True, samesite="Lax")
    response.headers["Cache-Control"] = "no-store"
    raise response


_WIKI_UA   = "SocialCreditBot/2.0 (https://discord.gg/invite/k4W6YAPYhC; character request portal)"
_WIKI_LANGS = ["en", "de", "fr", "es", "ja", "ko", "pt", "ru", "zh", "it", "pl", "nl"]

_SUBMIT_DAILY_LIMIT = 25
_SUBMIT_LIMIT_KEY   = "config:submit_daily_limit"
_REQUEST_BODY_LIMIT = 4096

async def _get_submit_limit() -> int:
    raw = await cache_get(_SUBMIT_LIMIT_KEY)
    try:
        return int(raw) if raw is not None else _SUBMIT_DAILY_LIMIT
    except (ValueError, TypeError):
        return _SUBMIT_DAILY_LIMIT

_PERSON_KEYWORDS = {
    "born", "died", "politician", "singer", "actor", "actress", "musician",
    "athlete", "footballer", "player", "director", "writer", "author",
    "artist", "ceo", "president", "prime minister", "general", "soldier",
    "rapper", "producer", "model", "entrepreneur", "scientist", "philosopher",
    "scholar", "king", "queen", "emperor", "empress", "prince", "princess",
    "activist", "comedian", "YouTuber", "streamer", "dancer", "idol",
}


def _normalize_slug(title: str) -> str:
    return "_".join(w[0].upper() + w[1:] if w else w for w in title.strip().split())


def _check_origin(request) -> bool:
    origin = request.headers.get("Origin", "")
    host   = request.host
    if not origin:
        return True
    parsed = urllib.parse.urlparse(origin)
    return parsed.netloc == host


async def _fetch_wikipedia_preview_lang(slug: str, lang: str, session: aiohttp.ClientSession) -> dict | None:
    params = {
        "action":      "query",
        "titles":      slug,
        "prop":        "extracts|pageimages|pageterms",
        "exintro":     1,
        "explaintext": 1,
        "piprop":      "thumbnail",
        "pithumbsize": 300,
        "redirects":   1,
        "format":      "json",
    }
    try:
        async with session.get(
            f"https://{lang}.wikipedia.org/w/api.php",
            params=params,
            headers={"User-Agent": _WIKI_UA},
            timeout=aiohttp.ClientTimeout(total=8),
        ) as resp:
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
        pages = data.get("query", {}).get("pages", {})
        page = next(iter(pages.values()), {})
        if "missing" in page or not page.get("title"):
            return None
        description = ""
        terms = page.get("terms", {})
        if isinstance(terms, dict):
            descs = terms.get("description", [])
            description = descs[0] if descs else ""
        return {
            "title":         page.get("title", ""),
            "extract":       (page.get("extract", "") or "")[:500],
            "thumbnail_url": (page.get("thumbnail") or {}).get("source", ""),
            "description":   description,
            "lang":          lang,
        }
    except Exception:
        return None


async def _fetch_wikipedia_preview(slug: str, preferred_lang: str | None = None) -> dict | None:
    langs = list(_WIKI_LANGS)
    if preferred_lang and preferred_lang in langs:
        langs.remove(preferred_lang)
        langs.insert(0, preferred_lang)
    async with aiohttp.ClientSession() as session:
        for lang in langs:
            result = await _fetch_wikipedia_preview_lang(slug, lang, session)
            if result is not None:
                return result
    return None


_BORN_RE = re.compile(
    r"\b(born|died|geboren|gestorben|nacido|nacida|né|née|nato|nata)\b"
    r"|\(\*\s*\d"           # German Wikipedia style: (* 23. November 1988
    r"|\b(18|19|20)\d{2}\b" # any 4-digit year 1800-2099 in extract
, re.IGNORECASE)

def _looks_like_person(wiki_data: dict) -> bool:
    text = f"{wiki_data.get('description', '')} {wiki_data.get('extract', '')}".lower()
    if any(kw in text for kw in _PERSON_KEYWORDS):
        return True
    return bool(_BORN_RE.search(text))


async def _handle_requests_check(request):
    title = request.rel_url.query.get("title", "").strip()
    if not title or len(title) > 200:
        return web.json_response({"state": "invalid"})

    slug = _normalize_slug(title)
    db   = request.app["db"]

    existing_char = await db.find_gacha_character_id(slug.replace("_", " "))
    if existing_char is None:
        existing_char = await db.find_gacha_character_id(slug)
    if existing_char:
        return web.json_response({"state": "in_game", "character_id": existing_char})

    existing_req = await db.get_request_by_slug(slug)
    if existing_req and existing_req.get("status") == "approved":
        return web.json_response({"state": "in_game"})
    if existing_req:
        stored_lang = existing_req.get("wiki_lang") or "en"
        vote_count, recent_voters, wiki_preview, user_session = await asyncio.gather(
            db.get_vote_count(existing_req["id"]),
            db.get_recent_voters(existing_req["id"], limit=4),
            _fetch_wikipedia_preview(slug, preferred_lang=stored_lang),
            _discord_session(request),
        )
        has_voted = False
        if user_session:
            has_voted = await db.has_voted(existing_req["id"], user_session["discord_id"])
        return web.json_response({
            "state":         "requested",
            "request_id":    existing_req["id"],
            "wiki_title":    existing_req["wiki_title"],
            "wiki_slug":     slug,
            "wiki_lang":     stored_lang,
            "thumbnail_url": (wiki_preview or {}).get("thumbnail_url", ""),
            "description":   (wiki_preview or {}).get("description", ""),
            "submitted_by":  existing_req["discord_username"],
            "submitted_at":  existing_req["submitted_at"],
            "vote_count":    vote_count,
            "recent_voters": recent_voters,
            "has_voted":     has_voted,
        })

    wiki = await _fetch_wikipedia_preview(slug)
    if wiki is None:
        return web.json_response({"state": "not_found"})
    if not _looks_like_person(wiki):
        return web.json_response({"state": "not_person"})

    canonical_slug = wiki["title"].replace(" ", "_")
    return web.json_response({
        "state":         "valid",
        "wiki_slug":     canonical_slug,
        "wiki_lang":     wiki.get("lang", "en"),
        "wiki_title":    wiki["title"],
        "thumbnail_url": wiki["thumbnail_url"],
        "description":   wiki["description"],
        "extract":       wiki["extract"],
    })


async def _prescore_request(db, request_id: int, wiki_slug: str, wiki_lang: str) -> None:
    try:
        from cogs.gacha.pipeline import wiki_summary, wiki_views, wiki_gender, derive_faction, derive_rarity, derive_title, _gender_from_pronouns
        sem     = asyncio.Semaphore(2)
        summary, monthly_views, gender = await asyncio.gather(
            wiki_summary(wiki_slug, sem, lang=wiki_lang),
            wiki_views(wiki_slug, sem, lang=wiki_lang),
            wiki_gender(wiki_slug, sem, lang=wiki_lang),
        )
        if not summary:
            return
        if not gender:
            gender = _gender_from_pronouns(summary.get("extract", ""))
        faction = derive_faction(summary.get("description", ""), summary.get("extract", ""))
        rarity  = derive_rarity(monthly_views or 0)
        title   = derive_title(summary.get("description", ""), wiki_slug.replace("_", " "))
        await db.update_request_overrides(request_id, rarity, gender or "other", [], faction, title=title)
    except Exception as e:
        print(f"[prescore] {wiki_slug} error: {e!r}")


async def _handle_requests_submit(request):
    user = await _discord_session(request)
    if not user:
        return web.json_response({"error": "Not logged in."}, status=401)

    if not _check_origin(request):
        return web.json_response({"error": "Forbidden."}, status=403)

    try:
        body = await request.content.read(_REQUEST_BODY_LIMIT + 1)
        if len(body) > _REQUEST_BODY_LIMIT:
            return web.json_response({"error": "Request too large."}, status=413)
        data = json.loads(body)
    except Exception:
        return web.json_response({"error": "Invalid request."}, status=400)

    title = (data.get("title") or "").strip()
    tos   = data.get("tos_confirmed", False)

    if not title or len(title) > 200:
        return web.json_response({"error": "Invalid title."}, status=400)
    if not tos:
        return web.json_response({"error": "TOS confirmation required."}, status=400)

    discord_id = user["discord_id"]
    db = request.app["db"]

    if await db.is_submitter_banned(discord_id):
        return web.json_response({"error": "Your account is not eligible to submit requests."}, status=403)

    count_today = await db.get_user_request_count_today(discord_id)
    submit_limit = await _get_submit_limit()
    if count_today >= submit_limit:
        return web.json_response({"error": f"Daily limit of {submit_limit} new requests reached."}, status=429)

    slug = _normalize_slug(title)

    existing_char = await db.find_gacha_character_id(slug.replace("_", " "))
    if existing_char is None:
        existing_char = await db.find_gacha_character_id(slug)
    if existing_char:
        return web.json_response({"error": "already_in_game", "character_id": existing_char}, status=409)

    existing_req = await db.get_request_by_slug(slug)
    if existing_req:
        return web.json_response({"error": "already_requested", "request_id": existing_req["id"]}, status=409)

    wiki = await _fetch_wikipedia_preview(slug)
    if wiki is None:
        return web.json_response({"error": "Wikipedia article not found."}, status=400)
    if not _looks_like_person(wiki):
        return web.json_response({"error": "Article does not appear to be about a real person."}, status=400)

    canonical_slug = wiki["title"].replace(" ", "_")
    try:
        request_id = await db.create_request(
            discord_id       = discord_id,
            discord_username = user["username"],
            wiki_slug        = canonical_slug,
            wiki_title       = wiki["title"],
            thumbnail_url    = wiki.get("thumbnail_url", ""),
            wiki_extract     = wiki.get("extract", ""),
            wiki_lang        = wiki.get("lang", "en"),
        )
    except ValueError:
        return web.json_response({"error": "already_requested"}, status=409)

    asyncio.create_task(_prescore_request(db, request_id, canonical_slug, wiki.get("lang", "en")))
    await cache_delete(f"account:{discord_id}")
    return web.json_response({"ok": True, "request_id": request_id, "wiki_title": wiki["title"]})


async def _handle_requests_vote(request):
    user = await _discord_session(request)
    if not user:
        return web.json_response({"error": "Not logged in."}, status=401)

    if not _check_origin(request):
        return web.json_response({"error": "Forbidden."}, status=403)

    try:
        body = await request.content.read(_REQUEST_BODY_LIMIT)
        data = json.loads(body)
    except Exception:
        return web.json_response({"error": "Invalid request."}, status=400)

    try:
        request_id = int(data.get("request_id", 0))
    except (TypeError, ValueError):
        return web.json_response({"error": "Invalid request_id."}, status=400)
    if request_id <= 0:
        return web.json_response({"error": "Invalid request_id."}, status=400)

    db         = request.app["db"]
    discord_id = user["discord_id"]

    req = await db.get_request_by_id(request_id)
    if not req or req["status"] != "pending":
        return web.json_response({"error": "Request not found."}, status=404)

    if await db.has_voted(request_id, discord_id):
        await db.remove_vote(request_id, discord_id)
        voted = False
    else:
        await db.add_vote(request_id, discord_id, user["username"])
        voted = True

    vote_count = await db.get_vote_count(request_id)
    return web.json_response({"ok": True, "voted": voted, "vote_count": vote_count})


async def _handle_requests_delete(request):
    user = await _discord_session(request)
    if not user:
        return web.json_response({"error": "Not logged in"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    request_id_raw = body.get("request_id")
    try:
        request_id = int(request_id_raw)
    except (TypeError, ValueError):
        return web.json_response({"error": "Invalid request_id"}, status=400)

    db      = request.app["db"]
    deleted = await db.delete_own_request(request_id, user["discord_id"])
    if not deleted:
        return web.json_response({"error": "Request not found or not deletable (only pending requests can be withdrawn)."}, status=404)

    await cache_delete(f"account:{user['discord_id']}")
    return web.json_response({"ok": True})


async def _handle_requests_wishlist(request):
    limit = min(int(request.rel_url.query.get("limit", 20)), 50)
    sort  = request.rel_url.query.get("sort", "votes")
    db    = request.app["db"]

    if sort == "approved":
        rows = await db.get_approved_requests(limit)
        return web.json_response({
            "requests": [
                {
                    "id":           row["id"],
                    "wiki_slug":    row["wiki_slug"],
                    "wiki_title":   row["wiki_title"],
                    "wiki_lang":    row.get("wiki_lang") or "en",
                    "submitted_by": row["discord_username"],
                    "submitted_at": row["submitted_at"],
                    "approved_at":  row.get("reviewed_at"),
                    "thumbnail_url": row.get("thumbnail_url") or "",
                    "wiki_extract": row.get("wiki_extract") or "",
                    "status":       "approved",
                }
                for row in rows
            ],
            "logged_in": False,
        })

    rows    = await db.get_pending_requests(limit=limit, sort=sort if sort == "newest" else "votes")
    user    = await _discord_session(request)
    user_id = user["discord_id"] if user else None

    request_ids = [row["id"] for row in rows]
    if user_id:
        voters_map, voted_set = await asyncio.gather(
            db.get_voters_for_requests(request_ids, voter_limit=4),
            db.get_user_votes_for_requests(user_id, request_ids),
        )
    else:
        voters_map = await db.get_voters_for_requests(request_ids, voter_limit=4)
        voted_set  = set()

    results = [
        {
            "id":            row["id"],
            "wiki_slug":     row["wiki_slug"],
            "wiki_title":    row["wiki_title"],
            "wiki_lang":     row.get("wiki_lang") or "en",
            "submitted_by":  row["discord_username"],
            "submitted_at":  row["submitted_at"],
            "thumbnail_url": row.get("thumbnail_url") or "",
            "wiki_extract":  row.get("wiki_extract") or "",
            "vote_count":    row["vote_count"],
            "recent_voters": voters_map.get(row["id"], []),
            "has_voted":     row["id"] in voted_set,
            "status":        "pending",
        }
        for row in rows
    ]
    return web.json_response({"requests": results, "logged_in": user_id is not None})


async def _handle_submit_page(request):
    return web.Response(text=await _load_template('submit.html'), content_type='text/html')


async def _handle_wishlist_page(request):
    return web.Response(text=await _load_template('wishlist.html'), content_type='text/html')


async def _handle_discord_me(request):
    user = await _discord_session(request)
    if not user:
        return web.json_response({"logged_in": False}, status=401)
    return web.json_response({
        "logged_in": True,
        "id":        str(user["discord_id"]),
        "username":  user["username"],
        "avatar":    user.get("avatar"),
    })


async def _handle_landing(request):
    return web.Response(text=await _load_template('landing.html'), content_type='text/html')


async def _handle_index(request):
    return web.Response(text=await _load_template('index.html'), content_type='text/html')




async def _handle_admin(request):
    return web.Response(text=await _load_template('admin.html'), content_type='text/html')


async def _handle_privacy(request):
    return web.Response(text=await _load_template('privacy.html'), content_type='text/html')


async def _handle_terms(request):
    return web.Response(text=await _load_template('terms.html'), content_type='text/html')


async def _handle_leaderboards_page(request):
    return web.Response(text=await _load_template('leaderboards.html'), content_type='text/html')


_BOT_COMMANDS = {"sync", "guilds", "reload", "restart", "shutdown"}


async def _handle_admin_command(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    command = body.get("command", "")
    args = body.get("args", [])
    db = request.app["db"]

    if command in _BOT_COMMANDS:
        rpc_payload = {"cog": args[0]} if command == "reload" and args else {}
        result = await call_admin_rpc(command, rpc_payload)
        return web.json_response(result)

    elif command == "force_reset":
        if len(args) < 2:
            return web.json_response({"error": "Usage: force_reset <guild_id> <user_id>"})
        try:
            gid, uid = int(args[0]), int(args[1])
            user = await db.get_user(gid, uid)
            delta = 750.0 - user["score"]
            await db.update_score(gid, uid, delta, "admin force reset")
            return web.json_response({"output": f"User {uid} in guild {gid} reset to 750."})
        except Exception as e:
            return web.json_response({"error": str(e)})

    elif command == "force_yuan":
        if len(args) < 3:
            return web.json_response({"error": "Usage: force_yuan <guild_id> <user_id> <amount>"})
        try:
            gid, uid, amount = int(args[0]), int(args[1]), int(args[2])
            await db.set_yuan(gid, uid, amount)
            return web.json_response({"output": f"User {uid} in guild {gid} yuan set to {amount}."})
        except Exception as e:
            return web.json_response({"error": str(e)})

    elif command == "force_score":
        if len(args) < 3:
            return web.json_response({"error": "Usage: force_score <guild_id> <user_id> <score>"})
        try:
            gid, uid, score = int(args[0]), int(args[1]), float(args[2])
            await db.set_score(gid, uid, score)
            return web.json_response({"output": f"User {uid} in guild {gid} score set to {score}."})
        except Exception as e:
            return web.json_response({"error": str(e)})

    elif command == "db_reset":
        if not args:
            return web.json_response({"error": "Usage: db_reset <guild_id>"})
        try:
            gid = int(args[0])
            await db.reset_guild_db(gid)
            return web.json_response({"output": f"Guild {gid} wiped."})
        except Exception as e:
            return web.json_response({"error": str(e)})

    return web.json_response({"error": f"Unknown command: {command}"}, status=400)


async def _handle_topgg_webhook(request):
    secret = os.getenv("TOPGG_WEBHOOK_SECRET", "")
    if not secret:
        print("[topgg webhook] rejected: TOPGG_WEBHOOK_SECRET is not set")
        return web.Response(status=403)

    raw_body = await request.text()
    signature = request.headers.get("x-topgg-signature", "")
    if not signature:
        print(f"[topgg webhook] rejected: missing x-topgg-signature header (headers={list(request.headers.keys())})")
        return web.Response(status=403)

    try:
        parts = dict(p.split("=", 1) for p in signature.split(","))
        timestamp, received_sig = parts["t"], parts["v1"]
    except (KeyError, ValueError):
        print(f"[topgg webhook] rejected: malformed x-topgg-signature header {signature!r}")
        return web.Response(status=400)

    expected_sig = hmac.new(secret.encode(), f"{timestamp}.{raw_body}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(received_sig, expected_sig):
        print("[topgg webhook] rejected: signature mismatch")
        return web.Response(status=403)

    try:
        body = json.loads(raw_body)
    except Exception as e:
        print(f"[topgg webhook] rejected: invalid JSON body ({e!r})")
        return web.Response(status=400)

    event_type = body.get("type")
    if event_type == "webhook.test":
        print(f"[topgg webhook] test received and verified, body={body}")
        return web.Response(status=200)
    if event_type != "vote.create":
        print(f"[topgg webhook] ignored: unrecognized event type={event_type!r} body={body}")
        return web.Response(status=200)

    try:
        user_id = int(body["data"]["user"]["platform_id"])
    except (KeyError, TypeError, ValueError):
        print(f"[topgg webhook] rejected: could not extract user platform_id from body={body}")
        return web.Response(status=400)

    print(f"[topgg webhook] vote.create received from user {user_id}, dispatching process_vote")
    await fire_admin_rpc("process_vote", {"user_id": user_id})
    return web.Response(status=200)


async def _handle_stats(request):
    db = request.app["db"]
    cache = request.app.get("cache")

    if cache:
        stats = dict(cache.get("stats") or {})
        if not stats:
            stats = await db.get_global_stats()
            redact_global_stats(stats)
        cache.augment_live_fields(stats)
        if stats.get("db_query_ms") is None:
            t0 = time.time()
            await db.ping()
            stats["db_query_ms"] = round((time.time() - t0) * 1000, 1)
    else:
        t0 = time.time()
        stats = await db.get_global_stats()
        redact_global_stats(stats)
        stats["db_query_ms"] = round((time.time() - t0) * 1000, 1)
        bot_status = await call_admin_rpc("get_status")
        stats["uptime_seconds"] = bot_status.get("uptime_seconds", 0)
        stats["discord_ping_ms"] = bot_status.get("discord_ping_ms")
        if isinstance(bot_status.get("total_guilds"), int):
            stats["total_guilds"] = bot_status["total_guilds"]
        stats["sentiment_workers_max"] = bot_status.get("sentiment_workers_max")
        stats["sentiment_workers_active"] = bot_status.get("sentiment_workers_active")

    return web.json_response(stats)


async def _handle_stats_timeline(request):
    db = request.app["db"]
    range_ = request.query.get("range", "30d")
    if range_ not in ("24h", "7d", "30d", "90d"):
        range_ = "30d"

    cache = request.app.get("cache")
    if cache:
        cached = cache.get(f"timeline:{range_}")
        if cached:
            return web.json_response(cached)

    timeline = await db.get_global_timeline(range_)
    return web.json_response(timeline)


async def _handle_leaderboard(request):
    db = request.app["db"]
    earned_7d, earned_30d, earned_alltime, score_data, citizens = await asyncio.gather(
        db.get_global_yuan_earned_leaderboard(7, LEADERBOARD_LIMIT),
        db.get_global_yuan_earned_leaderboard(30, LEADERBOARD_LIMIT),
        db.get_global_yuan_earned_leaderboard(None, LEADERBOARD_LIMIT),
        db.get_global_leaderboard(LEADERBOARD_LIMIT),
        db.get_global_citizens_leaderboard(LEADERBOARD_LIMIT),
    )
    all_uids = list({
        r["user_id"]
        for rows in (earned_7d, earned_30d, earned_alltime, score_data["by_yuan"], score_data["by_score"], citizens)
        for r in rows
    })
    display_names = await db.get_leaderboard_display_names(all_uids)

    def _name(uid):
        return display_names.get(uid) or pseudonym_user(uid)

    return web.json_response({
        "generated_at": int(time.time()),
        "top_balance": [
            {"user": _name(r["user_id"]), "yuan": int(r["total_yuan"])}
            for r in score_data["by_yuan"]
        ],
        "top_earned": {
            "7d":      [{"user": _name(r["user_id"]), "earned": r["earned"]} for r in earned_7d],
            "30d":     [{"user": _name(r["user_id"]), "earned": r["earned"]} for r in earned_30d],
            "alltime": [{"user": _name(r["user_id"]), "earned": r["earned"]} for r in earned_alltime],
        },
        "top_score": [
            {"user": _name(r["user_id"]), "score": round(float(r["avg_score"]), 2)}
            for r in score_data["by_score"]
        ],
        "top_citizens": [
            {"user": _name(r["user_id"]), "score": round(float(r["avg_score"]), 2), "yuan": int(r["total_yuan"])}
            for r in citizens
        ],
    })


_VALID_GUILD_METRICS  = {"happiness", "gdp", "civic", "literacy", "incarceration", "politburo"}
_VALID_GUILD_BRACKETS = {"Hamlet", "Village", "Town", "City", "Metropolis"}

async def _handle_guild_leaderboard(request):
    db = request.app["db"]
    metric  = request.rel_url.query.get("metric", "happiness")
    bracket = request.rel_url.query.get("bracket", "")
    if metric not in _VALID_GUILD_METRICS:
        metric = "happiness"
    bracket_arg = bracket if bracket in _VALID_GUILD_BRACKETS else None
    try:
        limit = min(100, max(1, int(request.rel_url.query.get("limit", 25))))
    except (ValueError, TypeError):
        limit = 25
    rows, visible_ids = await asyncio.gather(
        db.get_guild_leaderboard(metric, bracket_arg, limit=limit),
        db.get_visible_guild_ids(),
    )
    return web.json_response([
        {
            "guild_name": r["guild_name"] if (r.get("guild_id") in visible_ids and r.get("guild_name")) else pseudonym_guild(r["guild_id"]),
            "citizens":   int(r.get("citizens") or 0),
            "value":      round(float(r["value"]), 4) if r.get("value") is not None else None,
        }
        for r in rows
    ])


async def _handle_recent_events(request):
    db = request.app["db"]
    cache = request.app.get("cache")
    if cache:
        cached = cache.get("feed")
        if cached:
            return web.json_response(cached)

    rows = await db.get_recent_events(20)
    events = [format_event(r) for r in rows]
    return web.json_response({"events": events})


_CMD_STATS_CACHE_TTL = 60  # seconds


async def _handle_stats_commands(request):
    db = request.app["db"]
    range_ = request.query.get("range", "7d")
    if range_ not in ("24h", "7d", "30d", "all"):
        range_ = "7d"

    cache_key = f"cmd_stats_v3:{range_}"
    cached = await cache_get(cache_key)
    if cached:
        try:
            return web.json_response(json.loads(cached))
        except Exception:
            pass

    data = await db.get_command_stats(range_)
    # Replace raw user_id with a pseudonym before it leaves the server
    for row in data.get("newest_commands", []):
        row["user"] = pseudonym_user(row.pop("user_id", 0))
    await cache_set(cache_key, json.dumps(data), ex=_CMD_STATS_CACHE_TTL)
    return web.json_response(data)


async def _handle_stats_all(request):
    db = request.app["db"]
    cache = request.app.get("cache")
    range_ = request.query.get("range", "30d")
    if range_ not in ("24h", "7d", "30d", "90d"):
        range_ = "30d"

    async def _get_stats():
        if cache:
            s = dict(cache.get("stats") or {})
            if not s:
                s = await db.get_global_stats()
                redact_global_stats(s)
            cache.augment_live_fields(s)
            if s.get("db_query_ms") is None:
                t0 = time.time()
                await db.ping()
                s["db_query_ms"] = round((time.time() - t0) * 1000, 1)
        else:
            t0 = time.time()
            s = await db.get_global_stats()
            redact_global_stats(s)
            s["db_query_ms"] = round((time.time() - t0) * 1000, 1)
            bot_status = await call_admin_rpc("get_status")
            s["uptime_seconds"] = bot_status.get("uptime_seconds", 0)
            s["discord_ping_ms"] = bot_status.get("discord_ping_ms")
            if isinstance(bot_status.get("total_guilds"), int):
                s["total_guilds"] = bot_status["total_guilds"]
            s["sentiment_workers_max"] = bot_status.get("sentiment_workers_max")
            s["sentiment_workers_active"] = bot_status.get("sentiment_workers_active")
        return s

    async def _get_timeline():
        if cache:
            cached = cache.get(f"timeline:{range_}")
            if cached:
                return cached
        return await db.get_global_timeline(range_)

    async def _get_events():
        if cache:
            cached = cache.get("feed")
            if cached:
                return cached
        rows = await db.get_recent_events(20)
        return {"events": [format_event(r) for r in rows]}

    async def _get_announcement():
        return await db.get_dashboard_announcement()

    stats, timeline, events, announcement = await asyncio.gather(
        _get_stats(), _get_timeline(), _get_events(), _get_announcement()
    )
    return web.json_response({
        "stats": stats,
        "timeline": timeline,
        "events": events,
        "announcement": announcement,
        "range": range_,
    })


async def _handle_topgg_votes(request):
    db = request.app["db"]
    period = request.query.get("period", "7D").upper()
    if period not in ("1D", "7D", "1M", "TOTAL"):
        period = "7D"

    cache = request.app.get("cache")
    if cache:
        cached = cache.get(f"votes:{period}")
        if cached:
            return web.json_response(cached)

    buckets = await db.get_topgg_vote_timeline(period)
    total = sum(row["votes"] for row in buckets)
    return web.json_response({"period": period, "buckets": buckets, "total": total})


async def _handle_sse(request):
    hub = request.app["sse_hub"]
    return await hub.stream(request)


async def _handle_robots(request):
    return web.Response(text="User-agent: *\nDisallow: /\n", content_type="text/plain")


_ROUTES = [
    {"method": "GET",  "path": "/social-credit",                           "auth": "public",  "description": "Social Credit Bot hub page"},
    {"method": "GET",  "path": "/social-credit/dashboard",                 "auth": "public",  "description": "Public dashboard"},
    {"method": "GET",  "path": "/social-credit/leaderboards",              "auth": "public",  "description": "Guild leaderboard page"},
    {"method": "GET",  "path": "/social-credit/submit",                    "auth": "public",  "description": "Character submission page"},
    {"method": "GET",  "path": "/social-credit/wishlist",                  "auth": "public",  "description": "Community wishlist / voting page"},
    {"method": "GET",  "path": "/social-credit/account",                   "auth": "public",  "description": "User account page"},
    {"method": "GET",  "path": "/social-credit/privacy",                   "auth": "public",  "description": "Privacy policy"},
    {"method": "GET",  "path": "/social-credit/terms",                     "auth": "public",  "description": "Terms of service"},
    {"method": "GET",  "path": "/robots.txt",                              "auth": "public",  "description": "Robots exclusion file"},
    {"method": "GET",  "path": "/social-credit/auth/discord",              "auth": "public",  "description": "Start Discord OAuth2 flow — ?next= sets redirect destination"},
    {"method": "GET",  "path": "/social-credit/auth/discord/callback",     "auth": "public",  "description": "Discord OAuth2 callback"},
    {"method": "GET",  "path": "/social-credit/auth/discord/logout",       "auth": "public",  "description": "Clear Discord session cookie"},
    {"method": "GET",  "path": "/social-credit/login",                     "auth": "admin-ip", "description": "Admin login page"},
    {"method": "POST", "path": "/api/auth",                                "auth": "admin-ip", "description": "Admin password auth — returns session cookie"},
    {"method": "GET",  "path": "/api/routes",                              "auth": "public",  "description": "Lists all API routes as JSON"},
    {"method": "GET",  "path": "/social-credit/docs",                      "auth": "public",  "description": "Human-readable API reference page"},
    {"method": "GET",  "path": "/api/discord/me",                          "auth": "discord", "description": "Current Discord user info",
     "fields": "logged_in, id (string snowflake), username, avatar (hash or null)"},
    {"method": "GET",  "path": "/api/stats",                               "auth": "public",  "description": "Global bot stats",
     "fields": "avg_score (float), total_users, total_messages, total_guilds, total_yuan, total_earned, total_spent, dau, wau, highest_score, lowest_score, highest_yuan, avg_msgs_per_user, endorsements, rebukes, checkins_today, checkins_yday, events_24h, pos_24h, neg_24h, net_delta_7d, score_dist {t1–t8}, total_votes, yuan_in_stocks, yuan_in_turbos, treasury_total, top_reasons[], daily_7d[]"},
    {"method": "GET",  "path": "/api/stats/all",                           "auth": "public",  "description": "All stats in one response"},
    {"method": "GET",  "path": "/api/stats/timeline",                      "auth": "public",  "description": "Activity timeline — ?range=24h|7d|30d",
     "fields": "range, buckets[] {ts, messages, score_delta, dau, checkins}"},
    {"method": "GET",  "path": "/api/stats/recent-events",                 "auth": "public",  "description": "Recent score events feed",
     "fields": "events[] {user (pseudonym), delta, timestamp, reason (sanitised)}"},
    {"method": "GET",  "path": "/api/stats/commands",                      "auth": "public",  "description": "Command usage analytics"},
    {"method": "GET",  "path": "/api/leaderboard",                         "auth": "public",  "description": "User leaderboard — ?guild_id="},
    {"method": "GET",  "path": "/api/leaderboards/guilds",                 "auth": "public",  "description": "Guild leaderboard — ?metric=&bracket="},
    {"method": "GET",  "path": "/api/stream",                              "auth": "public",  "description": "Server-Sent Events live feed — events: stats, latency, feed"},
    {"method": "GET",  "path": "/api/announcement",                        "auth": "public",  "description": "Current dashboard announcement",
     "fields": "enabled, message, severity (info|warn|danger), updated_at"},
    {"method": "GET",  "path": "/api/account",                             "auth": "discord", "description": "Account overview — stats, guilds, achievements, badges"},
    {"method": "GET",  "path": "/api/account/portfolio",                   "auth": "discord", "description": "Portfolio holdings, turbos, and full ticker list — ?guild_id="},
    {"method": "GET",  "path": "/api/account/portfolio/history",           "auth": "discord", "description": "Portfolio value history — ?guild_id=&period=1D|5D|1M|6M|1Y"},
    {"method": "GET",  "path": "/api/account/portfolio/turbos/available",  "auth": "discord", "description": "Today's available turbo certificates — ?guild_id="},
    {"method": "GET",  "path": "/api/account/stock/chart",                 "auth": "discord", "description": "Price history for a ticker — ?ticker=&period=1D|5D|1M|6M|1Y"},
    {"method": "POST", "path": "/api/account/portfolio/buy",               "auth": "discord", "description": "Buy shares — {guild_id, ticker, shares}"},
    {"method": "POST", "path": "/api/account/portfolio/sell",              "auth": "discord", "description": "Sell shares — {guild_id, ticker, shares}"},
    {"method": "POST", "path": "/api/account/portfolio/turbo/open",        "auth": "discord", "description": "Open a turbo position — {guild_id, ticker, direction, leverage, cost}"},
    {"method": "POST", "path": "/api/account/portfolio/turbo/close",       "auth": "discord", "description": "Close a turbo position — {guild_id, ticker, turbo_id}"},
    {"method": "GET",  "path": "/api/requests/check",                      "auth": "public",  "description": "Check if a Wikipedia title is already submitted — ?title=",
     "fields": "state (invalid|not_found|not_person|in_game|requested|valid) · in_game->character_id · requested->request_id, vote_count, has_voted, submitted_by · valid->wiki_slug, wiki_title, thumbnail_url, description, extract"},
    {"method": "GET",  "path": "/api/requests/wishlist",                   "auth": "public",  "description": "Pending submissions — ?page=&sort=votes|newest",
     "fields": "requests[] {id, wiki_slug, wiki_title, submitted_by, submitted_at, vote_count, has_voted, recent_voters[]}, logged_in"},
    {"method": "POST", "path": "/api/requests/submit",                     "auth": "discord", "description": "Submit a character — {wiki_title, reason?}"},
    {"method": "POST", "path": "/api/requests/vote",                       "auth": "discord", "description": "Vote on a submission — {request_id}"},
    {"method": "POST", "path": "/api/requests/delete",                     "auth": "discord", "description": "Delete own pending submission — {request_id}"},
    {"method": "GET",  "path": "/api/admin/requests",                      "auth": "admin",   "description": "All pending submissions for review"},
    {"method": "POST", "path": "/api/admin/requests/approve",              "auth": "admin",   "description": "Approve a submission — {request_id}"},
    {"method": "POST", "path": "/api/admin/requests/reject",               "auth": "admin",   "description": "Reject a submission — {request_id, reason?}"},
    {"method": "POST", "path": "/api/admin/requests/ban",                  "auth": "admin",   "description": "Ban a user from submitting — {user_id}"},
    {"method": "POST", "path": "/api/admin/requests/edit",                 "auth": "admin",   "description": "Edit submission fields before approval — {request_id, ...fields}"},
    {"method": "GET",  "path": "/api/admin/topgg-votes",                   "auth": "admin",   "description": "Top.gg vote timeline — ?period=1D|7D|1M|TOTAL"},
    {"method": "GET",  "path": "/api/admin/guild-list",                    "auth": "admin",   "description": "All guilds the bot is in"},
    {"method": "GET",  "path": "/api/admin/user-lookup",                   "auth": "admin",   "description": "Look up a user across guilds — ?user_id="},
    {"method": "POST", "path": "/api/admin/user-yuan-adjust",              "auth": "admin",   "description": "Adjust a user's yuan — {guild_id, user_id, amount}"},
    {"method": "POST", "path": "/api/admin/broadcast-embed",               "auth": "admin",   "description": "Send an embed to one or all guilds — {target, title, description, ...}"},
    {"method": "POST", "path": "/api/admin/announcement",                  "auth": "admin",   "description": "Set dashboard announcement — {enabled, message, severity}"},
    {"method": "POST", "path": "/api/admin/command",                       "auth": "admin",   "description": "Run a bot console command — {command}"},
    {"method": "POST", "path": "/webhooks/topgg",                          "auth": "webhook", "description": "Top.gg vote webhook — authenticated via TOPGG_WEBHOOK_SECRET header"},
]


async def _handle_routes(request):
    return web.json_response({"routes": _ROUTES})


_AUTH_COLORS = {
    "public":   ("#7d9d9c", "Public"),
    "discord":  ("#5865f2", "Discord login"),
    "admin":    ("#e85350", "Admin"),
    "admin-ip": ("#e8a250", "Admin IP"),
    "webhook":  ("#8b5cf6", "Webhook"),
}

_METHOD_COLORS = {"GET": "#26a69a", "POST": "#e8a250"}

async def _handle_docs(request):
    groups: dict[str, list] = {}
    for r in _ROUTES:
        section = r["path"].split("/")[1] or "pages"
        groups.setdefault(section, []).append(r)

    rows = ""
    for section, routes in groups.items():
        rows += f'<tr><td colspan="4" class="section">{section.upper()}</td></tr>\n'
        for r in routes:
            color, label = _AUTH_COLORS.get(r["auth"], ("#888", r["auth"]))
            mc = _METHOD_COLORS.get(r["method"], "#aaa")
            fields_html = ""
            if r.get("fields"):
                fields_html = f'<div class="fields">{r["fields"]}</div>'
            rows += (
                f'<tr>'
                f'<td><span class="method" style="color:{mc}">{r["method"]}</span></td>'
                f'<td><code>{r["path"]}</code></td>'
                f'<td><span class="badge" style="border-color:{color};color:{color}">{label}</span></td>'
                f'<td class="desc">{r["description"]}{fields_html}</td>'
                f'</tr>\n'
            )

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="robots" content="noindex,nofollow">
<title>API Docs · Social Credit</title>
<style>
  body {{ font-family: monospace; background: #0e0e10; color: #c9c9c9; margin: 0; padding: 2rem; }}
  h1 {{ color: #e6e6e6; font-size: 1.1rem; letter-spacing: 2px; text-transform: uppercase; margin-bottom: .25rem; }}
  p.sub {{ color: #666; font-size: .8rem; margin-bottom: 2rem; }}
  a {{ color: #7d9d9c; }}
  table {{ border-collapse: collapse; width: 100%; font-size: .82rem; }}
  td {{ padding: .45rem .75rem; border-bottom: 1px solid #1e1e22; vertical-align: middle; }}
  td.section {{ color: #555; font-size: .65rem; letter-spacing: 2px; padding-top: 1.2rem; padding-bottom: .3rem; border-bottom: 1px solid #2a2a2e; }}
  td.desc {{ color: #888; }}
  code {{ background: #1a1a1e; padding: .15rem .4rem; border-radius: 3px; color: #c9c9c9; }}
  .method {{ font-weight: 700; font-size: .78rem; letter-spacing: .5px; }}
  .badge {{ border: 1px solid; border-radius: 3px; font-size: .65rem; padding: .1rem .4rem; letter-spacing: .5px; text-transform: uppercase; white-space: nowrap; }}
  .fields {{ color: #555; font-size: .72rem; margin-top: .3rem; line-height: 1.5; }}
</style>
</head>
<body>
<h1>社会信用 API Reference</h1>
<p class="sub">Machine-readable version: <a href="/api/routes">/api/routes</a></p>
<table>
{rows}
</table>
</body>
</html>"""
    return web.Response(text=html, content_type="text/html")


async def _handle_guild_list(request):
    cache = request.app.get("cache")
    if cache:
        cached = cache.get("guilds")
        if cached:
            return web.json_response(cached)

    result = await call_admin_rpc("get_guild_list")
    return web.json_response(result)


async def _handle_user_lookup(request):
    user_id_raw = request.query.get("user_id", "").strip()
    try:
        int(user_id_raw)
    except ValueError:
        return web.json_response({"error": "Invalid user ID."}, status=400)

    result = await call_admin_rpc("user_lookup", {"user_id": user_id_raw})
    status = 400 if "error" in result else 200
    if "error" in result and "No Discord user found" in result["error"]:
        status = 404
    return web.json_response(result, status=status)


async def _handle_user_yuan_adjust(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    result = await call_admin_rpc("user_yuan_adjust", body)
    status = 400 if "error" in result else 200
    return web.json_response(result, status=status)


async def _handle_broadcast_embed(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    result = await call_admin_rpc("broadcast_embed", body, timeout=30.0)
    status = 400 if "error" in result else 200
    return web.json_response(result, status=status)


async def _handle_announcement(request):
    db = request.app["db"]
    announcement = await db.get_dashboard_announcement()
    return web.json_response(announcement)


_LOG_SERVICES = {
    "gateway":   "socialcredit-gateway",
    "scheduler": "socialcredit-scheduler",
    "web":       "socialcredit-web",
    "redis":     "redis-server",
    "postgres":  "postgresql",
}


async def _handle_admin_logs_stream(request):
    service_key = request.rel_url.query.get("service", "")
    unit = _LOG_SERVICES.get(service_key)
    if not unit:
        return web.json_response({"error": "Unknown service."}, status=400)

    response = web.StreamResponse(headers={
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    })
    await response.prepare(request)

    proc = await asyncio.create_subprocess_exec(
        "journalctl", "-f", "-n", "200", "-u", unit, "--no-pager",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        async for raw in proc.stdout:
            line = raw.decode("utf-8", errors="replace").rstrip()
            payload = json.dumps({"line": line})
            await response.write(f"data: {payload}\n\n".encode())
    except (ConnectionResetError, asyncio.CancelledError, BrokenPipeError):
        pass
    finally:
        try:
            proc.terminate()
            await proc.wait()
        except Exception:
            pass

    return response


async def _handle_admin_announcement_set(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    enabled = bool(body.get("enabled"))
    message = str(body.get("message") or "")[:500]
    severity = body.get("severity") or "info"
    if severity not in ("info", "warn", "danger"):
        severity = "info"

    db = request.app["db"]
    await db.set_dashboard_announcement(enabled, message, severity)
    announcement = await db.get_dashboard_announcement()
    return web.json_response(announcement)


async def _handle_admin_requests(request):
    db   = request.app["db"]
    sort = request.rel_url.query.get("sort", "votes")
    if sort not in ("votes", "newest"):
        sort = "votes"
    rows = await db.get_pending_requests(limit=50, sort=sort)
    out = []
    for r in rows:
        d = dict(r)
        # Discord snowflakes exceed JS Number precision; send them as strings.
        if d.get("discord_id") is not None:
            d["discord_id"] = str(d["discord_id"])
        out.append(d)
    return web.json_response({"requests": out})


async def _handle_admin_requests_reject(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    request_id = body.get("request_id")
    reason     = str(body.get("reason") or "")[:500]
    if not isinstance(request_id, int) or isinstance(request_id, bool):
        return web.json_response({"error": "request_id required"}, status=400)

    db  = request.app["db"]
    req = await db.get_request_by_id(request_id)
    if not req:
        return web.json_response({"error": "Not found"}, status=404)

    await db.set_request_status(
        request_id, "rejected",
        rejection_reason = reason or None,
        reviewer_id      = _moderator_id(request),
        reviewer_name    = _moderator_name(request),
    )

    if req.get("discord_id"):
        asyncio.create_task(fire_admin_rpc("dm_user", {
            "user_id": req["discord_id"],
            "message": f"Your character request **{req['wiki_title']}** was not approved for the gacha pool."
                       + (f"\n\nReason: {reason}" if reason else ""),
        }))

    wiki_slug = req.get("wiki_slug") or ""
    wiki_lang = req.get("wiki_lang") or "en"
    wiki = await _fetch_wikipedia_preview(wiki_slug, preferred_lang=wiki_lang) if wiki_slug else None
    asyncio.create_task(fire_admin_rpc("submission_log", {
        "approved":      False,
        "name":          req.get("wiki_title") or "",
        "wiki_title":    req.get("wiki_title") or "",
        "wiki_url":      f"https://{wiki_lang}.wikipedia.org/wiki/{urllib.parse.quote(wiki_slug)}" if wiki_slug else "",
        "thumbnail_url": (wiki or {}).get("thumbnail_url", ""),
        "submitted_by":  req.get("discord_username") or "",
        "moderator":     _moderator_name(request),
        "reason":        reason,
    }))

    return web.json_response({"ok": True})


async def _handle_admin_whoami(request):
    """Drives the panel's nav: which sections to show, and who is acting."""
    identity = await _admin_identity(request)
    session  = await _discord_session(request)
    if not identity:
        return web.json_response({"signed_in": False}, status=401)
    return web.json_response({
        "signed_in":  True,
        "via":        identity["via"],
        "role":       identity["role"],
        "role_label": ROLE_LABELS.get(identity["role"], identity["role"]),
        "caps":       sorted(identity["caps"]),
        "username":   identity["username"],
        "discord_id": str(identity["discord_id"]) if identity["discord_id"] else "",
        "avatar":     identity["avatar"],
        "linked":     bool(session),
        "can_review": "gacha" in identity["caps"] and bool(identity["discord_id"]),
        "login_url":  "/social-credit/auth/discord?next=/social-credit/admin",
    })


# ── Team management ──────────────────────────────────────────────────────────
async def _handle_admin_team_list(request):
    rows = await request.app["db"].list_admin_roles()
    return web.json_response({
        "roles": [
            {
                "discord_id":        str(r["discord_id"]),
                "username":          r["username"],
                "role":              r["role"],
                "role_label":        ROLE_LABELS.get(r["role"], r["role"]),
                "note":              r["note"],
                "added_by_username": r["added_by_username"],
                "added_at":          r["added_at"],
                "from_env":          False,
            }
            for r in rows
        ],
        "env_owners":    [str(i) for i in sorted(_env_owner_ids())],
        "assignable":    [{"value": k, "label": v} for k, v in ROLE_LABELS.items()],
        "role_caps":     {k: sorted(v) for k, v in ROLE_CAPS.items()},
    })


async def _handle_admin_team_set(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    raw_id = str(body.get("discord_id", "")).strip()
    role   = str(body.get("role", "")).strip()
    note   = str(body.get("note", ""))[:200]

    if not raw_id.isdigit():
        return web.json_response({"error": "Discord ID must be numeric."}, status=400)
    if role not in ROLE_CAPS:
        return web.json_response({"error": "Unknown role."}, status=400)

    discord_id = int(raw_id)
    identity   = await _admin_identity(request)
    db         = request.app["db"]

    if discord_id in _env_owner_ids():
        return web.json_response(
            {"error": "This account is an owner via ADMIN_DISCORD_IDS and cannot be changed here."},
            status=400,
        )

    username = ""
    rpc = await call_admin_rpc("user_lookup", {"user_id": discord_id}, timeout=5.0)
    if isinstance(rpc, dict) and rpc.get("username"):
        username = rpc["username"]

    await db.set_admin_role(
        discord_id, role,
        username          = username,
        note              = note,
        added_by          = identity.get("discord_id"),
        added_by_username = identity.get("username", ""),
    )
    await db.log_admin_action(
        identity.get("discord_id"), identity.get("username", ""),
        "team.set", str(discord_id), f"role={role}",
    )
    return web.json_response({"ok": True, "username": username})


async def _handle_admin_team_remove(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    raw_id = str(body.get("discord_id", "")).strip()
    if not raw_id.isdigit():
        return web.json_response({"error": "Discord ID must be numeric."}, status=400)

    discord_id = int(raw_id)
    identity   = await _admin_identity(request)
    db         = request.app["db"]

    if discord_id in _env_owner_ids():
        return web.json_response(
            {"error": "This account is an owner via ADMIN_DISCORD_IDS. Remove it from the env var instead."},
            status=400,
        )
    # Never let the last DB owner delete themselves out of the panel.
    role = await db.get_admin_role(discord_id)
    if role == "owner" and await db.count_admin_owners() <= 1 and not _env_owner_ids():
        return web.json_response(
            {"error": "This is the only owner. Promote someone else first."},
            status=400,
        )

    removed = await db.remove_admin_role(discord_id)
    await db.log_admin_action(
        identity.get("discord_id"), identity.get("username", ""),
        "team.remove", str(discord_id), "",
    )
    return web.json_response({"ok": removed})


async def _handle_admin_audit(request):
    rows = await request.app["db"].get_admin_audit(limit=100)
    return web.json_response({
        "entries": [
            {
                "actor_id":       str(r["actor_id"]) if r["actor_id"] else "",
                "actor_username": r["actor_username"],
                "action":         r["action"],
                "target":         r["target"],
                "detail":         r["detail"],
                "created_at":     r["created_at"],
            }
            for r in rows
        ]
    })


# ── Page views ───────────────────────────────────────────────────────────────
_VIEW_PAGES = {"site"}
_VIEW_DEDUP_TTL = 60 * 60 * 12


async def _handle_page_views(request):
    """Count a visitor once per 12h, whichever page they landed on.

    Deliberately not keyed by page: someone browsing Home then Dashboard is one
    visitor, not two. The dedup key is a salted hash of the IP held only in
    Redis with a TTL — the raw address is never written anywhere and nothing
    links it to a Discord identity.
    """
    page = (request.query.get("page") or "site").strip().lower()
    if page not in _VIEW_PAGES:
        return web.json_response({"error": "Unknown page."}, status=400)

    db = request.app["db"]
    ip = _client_ip(request)
    fresh = True
    if ip:
        digest = hashlib.sha256(f"{_view_salt()}:{ip}".encode()).hexdigest()[:32]
        try:
            fresh = await cache_set_nx(f"pv:{digest}", "1", ex=_VIEW_DEDUP_TTL)
        except Exception:
            fresh = False   # Redis down: report the count, do not double-count

    data = await (db.bump_page_view(page) if fresh else db.get_page_views(page))
    return web.json_response(
        {"page": page, **data},
        headers={"Cache-Control": "no-store"},
    )


async def _handle_admin_views(request):
    """Read-only — never increments, so opening the panel does not skew it."""
    return web.json_response(await request.app["db"].get_page_views("site"))


def _view_salt() -> str:
    return os.getenv("PSEUDONYM_SALT") or "sc-views-fallback"


# ── Site appearance ──────────────────────────────────────────────────────────
_BG_POSITIONS = ["center top", "center center", "center bottom", "left center", "right center"]


async def _handle_appearance(request):
    """Public JSON — drives the footer credit."""
    data = await request.app["db"].get_appearance()
    return web.json_response(data, headers={"Cache-Control": "public, max-age=30"})


async def _handle_appearance_css(request):
    """Public CSS override for theme.css's background tokens.

    Served as a stylesheet rather than applied by JS so the background is
    correct on first paint — no flash of the previous wallpaper.
    """
    a = await request.app["db"].get_appearance()
    url = (a.get("bg_image_url") or "").strip()
    # url() is the one place a stray quote or paren could break out of the
    # declaration, so strip those rather than trusting the stored value.
    safe = re.sub(r"""["'()\\\s]""", "", url)
    image = f"url('{safe}')" if safe.startswith(("http://", "https://")) else "none"
    scrim = max(0, min(100, int(a.get("bg_scrim", 86)))) / 100
    blur  = max(0, min(40, int(a.get("bg_blur", 0))))
    pos   = a.get("bg_position") if a.get("bg_position") in _BG_POSITIONS else "center top"

    css = (
        ":root{"
        f"--bg-image:{image};"
        f"--bg-image-position:{pos};"
        f"--bg-scrim:{scrim:.2f};"
        f"--bg-image-blur:{blur}px;"
        "}"
    )
    return web.Response(
        text=css,
        content_type="text/css",
        headers={"Cache-Control": "public, max-age=30"},
    )


async def _handle_admin_appearance_set(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    db = request.app["db"]

    if body.get("reset"):
        await db.reset_appearance()
        return web.json_response({"ok": True, "appearance": await db.get_appearance()})

    url = str(body.get("bg_image_url", "")).strip()[:500]
    if url and not url.startswith(("http://", "https://")):
        return web.json_response({"error": "Image URL must start with http:// or https://"}, status=400)

    credit_url = str(body.get("credit_url", "")).strip()[:500]
    if credit_url and not credit_url.startswith(("http://", "https://")):
        return web.json_response({"error": "Credit link must start with http:// or https://"}, status=400)

    try:
        scrim = int(body.get("bg_scrim", 86))
        blur  = int(body.get("bg_blur", 0))
    except (TypeError, ValueError):
        return web.json_response({"error": "Dim and blur must be numbers."}, status=400)

    pos = body.get("bg_position")
    if pos not in _BG_POSITIONS:
        pos = "center top"

    await db.set_appearance(
        bg_image_url = url,
        bg_position  = pos,
        bg_scrim     = max(0, min(100, scrim)),
        bg_blur      = max(0, min(40, blur)),
        credit_name  = str(body.get("credit_name", "")).strip()[:120],
        credit_url   = credit_url,
    )
    identity = await _admin_identity(request)
    await db.log_admin_action(
        identity.get("discord_id"), identity.get("username", ""),
        "appearance.set", url[:120], f"scrim={scrim} blur={blur}",
    )
    return web.json_response({"ok": True, "appearance": await db.get_appearance()})


# ── Character editor ─────────────────────────────────────────────────────────
_CHAR_FACTIONS = ["reds", "capitalists", "conquerors", "strongmen", "philosophers", "icons", "wildcards"]
_CHAR_RARITIES = ["legendary", "epic", "rare", "uncommon", "common"]


async def _handle_admin_characters(request):
    q = request.query
    try:
        page = max(1, int(q.get("page", "1")))
    except ValueError:
        page = 1
    limit = 40
    data = await request.app["db"].admin_search_characters(
        q              = (q.get("q") or "").strip()[:100],
        faction        = q.get("faction", "") if q.get("faction") in _CHAR_FACTIONS else "",
        rarity         = q.get("rarity", "")  if q.get("rarity")  in _CHAR_RARITIES else "",
        enabled        = q.get("enabled", ""),
        missing_images = q.get("missing_images") == "1",
        limit          = limit,
        offset         = (page - 1) * limit,
    )
    data["page"]  = page
    data["pages"] = max(1, -(-data["total"] // limit))
    return web.json_response(data)


async def _handle_admin_character_meta(request):
    stats = await request.app["db"].admin_character_stats()
    return web.json_response({
        "factions": _CHAR_FACTIONS,
        "rarities": _CHAR_RARITIES,
        "genders":  ["male", "female", "other"],
        "stats":    stats,
    })


async def _handle_admin_character_get(request):
    cid  = request.match_info["cid"]
    char = await request.app["db"].admin_get_character(cid)
    if not char:
        return web.json_response({"error": "Character not found."}, status=404)
    return web.json_response(char)


async def _handle_admin_character_save(request):
    cid = request.match_info["cid"]
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    db   = request.app["db"]
    char = await db.admin_get_character(cid)
    if not char:
        return web.json_response({"error": "Character not found."}, status=404)

    fields: dict = {}

    if "name" in body:
        name = str(body["name"]).strip()
        if not name or len(name) > 120:
            return web.json_response({"error": "Name must be 1-120 characters."}, status=400)
        fields["name"] = name
    if "title" in body:
        fields["title"] = str(body["title"]).strip()[:120]
    if "quote" in body:
        fields["quote"] = str(body["quote"]).strip()[:300]
    if "wiki" in body:
        fields["wiki"] = str(body["wiki"]).strip()[:200]
    if "wiki_lang" in body:
        lang = str(body["wiki_lang"]).strip().lower()[:8]
        fields["wiki_lang"] = lang or "en"
    if "faction" in body:
        if body["faction"] not in _CHAR_FACTIONS:
            return web.json_response({"error": "Unknown faction."}, status=400)
        fields["faction"] = body["faction"]
    if "rarity" in body:
        if body["rarity"] not in _CHAR_RARITIES:
            return web.json_response({"error": "Unknown rarity."}, status=400)
        fields["rarity"] = body["rarity"]
    if "gender" in body:
        g = body["gender"]
        fields["gender"] = g if g in ("male", "female", "other") else None
    if "enabled" in body:
        fields["enabled"] = bool(body["enabled"])
    if "vn_exclusive" in body:
        fields["vn_exclusive"] = bool(body["vn_exclusive"])

    for key in ("authority", "military", "charisma"):
        if key in body:
            try:
                val = int(body[key])
            except (TypeError, ValueError):
                return web.json_response({"error": f"{key} must be a number."}, status=400)
            fields[key] = max(0, min(100, val))

    if "image_urls" in body:
        urls = body["image_urls"]
        if not isinstance(urls, list):
            return web.json_response({"error": "image_urls must be a list."}, status=400)
        clean = [str(u).strip() for u in urls if str(u).strip()]
        if any(not u.startswith(("http://", "https://")) for u in clean):
            return web.json_response({"error": "Every image URL must start with http:// or https://"}, status=400)
        fields["image_urls"] = clean[:12]

    if not fields:
        return web.json_response({"error": "Nothing to update."}, status=400)

    await db.admin_update_character(cid, fields)
    await publish_guild_notify(0, "reload_gacha", {})

    identity = await _admin_identity(request)
    await db.log_admin_action(
        identity.get("discord_id"), identity.get("username", ""),
        "character.save", cid, ", ".join(sorted(fields.keys()))[:400],
    )
    return web.json_response({"ok": True, "character": await db.admin_get_character(cid)})


async def _handle_admin_character_delete(request):
    cid      = request.match_info["cid"]
    db       = request.app["db"]
    identity = await _admin_identity(request)

    # Deleting drops claims people already own, so keep it owner/admin only.
    if "users" not in identity["caps"]:
        return web.json_response(
            {"error": "Only an owner or admin can delete a character. Disable it instead."},
            status=403,
        )
    char = await db.admin_get_character(cid)
    if not char:
        return web.json_response({"error": "Character not found."}, status=404)

    await db.admin_delete_character(cid)
    await publish_guild_notify(0, "reload_gacha", {})
    await db.log_admin_action(
        identity.get("discord_id"), identity.get("username", ""),
        "character.delete", cid, char.get("name", ""),
    )
    return web.json_response({"ok": True})


async def _handle_admin_character_upload(request):
    """Mirror external image URLs into R2 so cards never hotlink."""
    cid = request.match_info["cid"]
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    urls = [str(u).strip() for u in (body.get("urls") or []) if str(u).strip()]
    if not urls:
        return web.json_response({"error": "No URLs supplied."}, status=400)
    if any(not u.startswith(("http://", "https://")) for u in urls):
        return web.json_response({"error": "Every URL must start with http:// or https://"}, status=400)

    db   = request.app["db"]
    char = await db.admin_get_character(cid)
    if not char:
        return web.json_response({"error": "Character not found."}, status=404)

    from cogs.gacha.pipeline import upload_r2_multi
    sem = asyncio.Semaphore(4)
    async with aiohttp.ClientSession() as session:
        hosted, errors = await upload_r2_multi(session, cid, urls, sem)

    if hosted:
        merged = (char.get("image_urls") or []) + hosted
        await db.admin_update_character(cid, {"image_urls": merged[:12]})
        await publish_guild_notify(0, "reload_gacha", {})

    return web.json_response({"ok": bool(hosted), "uploaded": hosted, "errors": errors})


async def _handle_admin_requests_ban(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    raw_id = body.get("discord_id")
    if isinstance(raw_id, str) and raw_id.isascii() and raw_id.isdigit():
        discord_id = int(raw_id)
    elif isinstance(raw_id, int) and not isinstance(raw_id, bool):
        discord_id = raw_id
    else:
        discord_id = 0
    if discord_id <= 0:
        return web.json_response({"error": "discord_id required"}, status=400)

    db = request.app["db"]
    await db.ban_submitter(discord_id)
    return web.json_response({"ok": True})


async def _handle_admin_requests_edit(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    request_id = body.get("request_id")
    if not isinstance(request_id, int) or isinstance(request_id, bool):
        return web.json_response({"error": "request_id required"}, status=400)

    rarity     = body.get("rarity") or None
    gender     = body.get("gender") or None
    faction    = body.get("faction") or None
    title      = (body.get("title") or "").strip()[:100] or None
    image_urls = [str(u).strip() for u in (body.get("image_urls") or []) if str(u).strip()]

    _VALID_RARITIES = {"legendary", "epic", "rare", "uncommon", "common"}
    _VALID_GENDERS  = {"male", "female", "other"}
    _VALID_FACTIONS = {"reds", "strongmen", "conquerors", "icons", "capitalists", "wildcards"}
    if rarity and rarity not in _VALID_RARITIES:
        return web.json_response({"error": "Invalid rarity"}, status=400)
    if gender and gender not in _VALID_GENDERS:
        return web.json_response({"error": "Invalid gender"}, status=400)
    if faction and faction not in _VALID_FACTIONS:
        return web.json_response({"error": "Invalid faction"}, status=400)

    db  = request.app["db"]
    req = await db.get_request_by_id(request_id)
    if not req:
        return web.json_response({"error": "Not found"}, status=404)

    await db.update_request_overrides(request_id, rarity, gender, image_urls, faction, title=title)
    return web.json_response({"ok": True})


async def _handle_admin_get_submit_settings(request):
    limit = await _get_submit_limit()
    return web.json_response({"submit_daily_limit": limit})


async def _handle_admin_set_submit_settings(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    value = body.get("submit_daily_limit")
    if not isinstance(value, int) or isinstance(value, bool) or value < 1 or value > 1000:
        return web.json_response({"error": "submit_daily_limit must be an integer between 1 and 1000"}, status=400)
    await cache_set(_SUBMIT_LIMIT_KEY, str(value))
    return web.json_response({"ok": True, "submit_daily_limit": value})


async def _handle_admin_requests_approve(request):
    """SSE endpoint — streams approval pipeline stages to the admin panel."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    request_id  = body.get("request_id")
    if not isinstance(request_id, int) or isinstance(request_id, bool):
        return web.json_response({"error": "request_id required"}, status=400)

    db  = request.app["db"]
    req = await db.get_request_by_id(request_id)
    if not req:
        return web.json_response({"error": "Not found"}, status=404)
    if req["status"] != "pending":
        return web.json_response({"error": "Request is not pending"}, status=409)

    response = web.StreamResponse(headers={
        "Content-Type":  "text/event-stream",
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    })
    await response.prepare(request)

    async def emit(stage: str, msg: str, ok: bool = True):
        payload = json.dumps({"stage": stage, "msg": msg, "ok": ok})
        await response.write(f"data: {payload}\n\n".encode())

    wiki_slug = req["wiki_slug"]
    wiki_lang = req.get("wiki_lang") or "en"

    try:
        has_full_overrides = (
            req.get("override_faction") and
            req.get("override_gender") and
            req.get("override_image_urls")
        )

        # Stage 1 — fetch Wikipedia data (skipped if all overrides set)
        if has_full_overrides:
            await emit("wiki", f"All fields set manually — skipping Wikipedia fetch.")
            wiki_title = req["wiki_title"]
        else:
            await emit("wiki", "Fetching Wikipedia article…")
            wiki = await _fetch_wikipedia_preview(wiki_slug, preferred_lang=wiki_lang)
            if wiki is None:
                await emit("wiki", "Wikipedia article not found. Approve anyway? Skipping enrichment.", ok=False)
                wiki_title = req["wiki_title"]
            else:
                wiki_title = wiki["title"]
                await emit("wiki", f"Found: {wiki_title}")

        # Stage 2 — run gacha pipeline (skipped if all overrides set)
        if has_full_overrides:
            await emit("pipeline", "All fields set manually — skipping pipeline.")
            from cogs.gacha.pipeline import derive_stats
            faction_for_stats = req["override_faction"]
            char_data = {
                "name":       wiki_title,
                "title":      req.get("override_title") or "",
                "faction":    req["override_faction"],
                "rarity":     req.get("override_rarity") or "common",
                "quote":      "",
                "wiki":       wiki_slug,
                "gender":     req["override_gender"],
                "image_urls": [],
                "stats":      derive_stats(faction_for_stats, 30),
            }
        else:
            await emit("pipeline", "Running gacha enrichment pipeline…")
            try:
                from cogs.gacha.pipeline import process_slug
                char_data = await process_slug(wiki_slug, lang=wiki_lang)
                if char_data is None:
                    langs_tried = {wiki_lang}
                    for fallback in _WIKI_LANGS:
                        if fallback in langs_tried:
                            continue
                        langs_tried.add(fallback)
                        char_data = await process_slug(wiki_slug, lang=fallback)
                        if char_data is not None:
                            await emit("pipeline", f"Enriched via {fallback}.wikipedia.org.")
                            break
            except Exception as exc:
                await emit("pipeline", f"Pipeline error: {exc}. Saving with minimal data.", ok=False)
                char_data = None

            if char_data:
                await emit("pipeline", f"Pipeline complete — {len(char_data.get('image_urls', []))} image(s) found.")
            else:
                await emit("pipeline", "Using minimal character entry (no enrichment).")

        # Stage 2b — normalize & upload any manually overridden image URLs
        char_id = wiki_slug.lower().replace(" ", "_")
        _r2_public_url = os.getenv("R2_PUBLIC_URL", "https://cdn.off-by-one.digital").rstrip("/")
        raw_override_urls = list(req.get("override_image_urls") or [])
        if raw_override_urls:
            already_hosted = [u for u in raw_override_urls if u.startswith(_r2_public_url)]
            external       = [u for u in raw_override_urls if not u.startswith(_r2_public_url)]
            if external:
                await emit("images", f"Normalizing & uploading {len(external)} override image(s) to R2…")
                try:
                    from cogs.gacha.pipeline import upload_r2_multi
                    r2_sem = asyncio.Semaphore(4)
                    async with aiohttp.ClientSession() as r2_sess:
                        uploaded, upload_errors = await upload_r2_multi(r2_sess, char_id, external, r2_sem)
                    normalized_override_urls = already_hosted + uploaded
                    ok_flag = len(uploaded) == len(external)
                    await emit("images", f"Uploaded {len(uploaded)}/{len(external)} image(s).", ok=ok_flag)
                    for err in upload_errors:
                        await emit("images", err, ok=False)
                except Exception as exc:
                    await emit("images", f"Image upload failed: {exc}", ok=False)
                    normalized_override_urls = already_hosted
            else:
                normalized_override_urls = already_hosted
        else:
            normalized_override_urls = None

        if normalized_override_urls is not None:
            if char_data is not None:
                char_data["image_urls"] = normalized_override_urls

        # Stage 3 — save to database
        await emit("db", "Saving character to database…")
        data_to_save = char_data or {
            "name":       wiki_title,
            "title":      "",
            "faction":    "wildcards",
            "rarity":     "common",
            "quote":      "",
            "wiki":       wiki_slug,
            "gender":     None,
            "image_urls": [],
            "stats":      {"authority": 50, "military": 50, "charisma": 50},
        }
        if not has_full_overrides:
            if req.get("override_rarity"):
                data_to_save["rarity"] = req["override_rarity"]
            if req.get("override_gender"):
                data_to_save["gender"] = req["override_gender"]
            if req.get("override_faction"):
                data_to_save["faction"] = req["override_faction"]
            if req.get("override_title"):
                data_to_save["title"] = req["override_title"]
            if normalized_override_urls is not None:
                data_to_save["image_urls"] = normalized_override_urls

        await db.upsert_gacha_character(
            character_id            = char_id,
            data                    = data_to_save,
            submitted_by_discord_id = req.get("discord_id"),
            submitted_by_username   = req.get("discord_username"),
            wiki_lang               = wiki_lang,
        )
        await publish_guild_notify(0, "reload_gacha", {})
        first_approval = await db.set_request_approved_atomic(
            request_id,
            reviewer_id   = _moderator_id(request),
            reviewer_name = _moderator_name(request),
        )
        await emit("db", f"Saved as `{char_id}`.")

        submitter_discord_id = req.get("discord_id")
        if submitter_discord_id:
            await cache_delete(f"account:{submitter_discord_id}")

        if first_approval:
            if submitter_discord_id:
                new_count = await db.increment_counter(submitter_discord_id, "gacha_contributions")
                asyncio.create_task(fire_admin_rpc("check_contribution_milestone", {
                    "user_id":       submitter_discord_id,
                    "contributions": new_count,
                }))

            # Stage 4 — notify voters
            voter_ids = await db.get_request_voters_for_dm(request_id)
            await emit("notify", f"Notifying {len(voter_ids)} voter(s)…")
            for uid in voter_ids:
                asyncio.create_task(fire_admin_rpc("dm_user", {
                    "user_id": uid,
                    "message": f"🎉 A character you supported — **{wiki_title}** — has been approved and added to the Social Credit gacha pool! It may take up to 10 minutes to appear in the bot.",
                }))
            submitter_id = req.get("discord_id")
            if submitter_id and submitter_id not in voter_ids:
                asyncio.create_task(fire_admin_rpc("dm_user", {
                    "user_id": submitter_id,
                    "message": f"🎉 Your character suggestion **{wiki_title}** has been approved and added to the Social Credit gacha pool! It will be credited as suggested by you. It may take up to 10 minutes to appear in the bot.",
                }))
        else:
            await emit("notify", "Already approved — skipping notifications.")
        await emit("notify", "Notifications dispatched.")

        # Stage 5 — post to the review log. Uses the blocking RPC rather than
        # fire-and-forget so a misconfigured channel surfaces in the panel
        # instead of failing silently on an audit trail.
        if first_approval:
            images = data_to_save.get("image_urls") or []
            await emit("log", "Posting to the review log…")
            try:
                log_res = await call_admin_rpc("submission_log", {
                    "approved":      True,
                    "name":          data_to_save.get("name") or wiki_title,
                    "wiki_title":    wiki_title,
                    "wiki_url":      f"https://{wiki_lang}.wikipedia.org/wiki/{urllib.parse.quote(wiki_slug)}" if wiki_slug else "",
                    "thumbnail_url": images[0] if images else "",
                    "submitted_by":  req.get("discord_username") or "",
                    "moderator":     _moderator_name(request),
                    "character_id":  char_id,
                    "rarity":        data_to_save.get("rarity") or "",
                    "faction":       data_to_save.get("faction") or "",
                }, timeout=5.0)
            except Exception as exc:
                log_res = {"error": str(exc)}
            if log_res.get("error"):
                await emit("log", f"Review log: {log_res['error']}", ok=False)
            else:
                await emit("log", "Posted to the review log.")

        # Stage 5 — done
        await emit("done", f"✓ {wiki_title} is now in the gacha pool.", ok=True)

    except Exception as exc:
        await emit("error", f"Unexpected error: {exc}", ok=False)

    return response


_ACCOUNT_COUNTER_KEYS = [
    "checkin:streak",
    "topgg_votes_total", "topgg_vote_streak:current",
    "prestige_level", "gacha_contributions",
]


async def _handle_account_page(request):
    user = await _discord_session(request)
    if not user:
        raise web.HTTPFound("/social-credit/auth/discord?next=/social-credit/account")
    return web.Response(text=await _load_template("account.html"), content_type="text/html")


async def _handle_account_api(request):
    user = await _discord_session(request)
    if not user:
        return web.json_response({"error": "Not logged in"}, status=401)

    user_id = user["discord_id"]
    cache_key = f"account:{user_id}"
    cached = await cache_get(cache_key)
    if cached:
        return web.json_response(json.loads(cached))

    db = request.app["db"]
    guild_data, req_data, ach_data, raw_badges, badge_pref, counters, best_streak_row, ach_counts, citizen_count = await asyncio.gather(
        db.get_user_all_guilds(user_id),
        db.get_user_requests_with_votes(user_id),
        db.get_unlocked_achievements(user_id),
        db.get_cosmetic_badges(user_id),
        db.get_badge_preference(user_id),
        db.get_user_counters(user_id, _ACCOUNT_COUNTER_KEYS),
        db._pool.fetchrow(
            "SELECT MAX(longest_checkin_streak) AS best FROM users WHERE user_id = $1",
            user_id,
        ),
        db.get_achievement_counts(),
        db.get_total_citizen_count(),
    )

    achievements = [
        {
            "achievement_id": a["achievement_id"],
            "unlocked_at":    a["unlocked_at"],
            "name":           ACHIEVEMENTS.get(a["achievement_id"], {}).get("name", a["achievement_id"]),
            "description":    ACHIEVEMENTS.get(a["achievement_id"], {}).get("description", ""),
            "tier":           ACHIEVEMENTS.get(a["achievement_id"], {}).get("tier", "silent"),
            "pct":            round(ach_counts.get(a["achievement_id"], 0) / citizen_count * 100, 1) if citizen_count else 0.0,
        }
        for a in ach_data
    ]
    achievements.sort(key=lambda a: a["unlocked_at"], reverse=True)

    badges = [
        {
            "id":    b,
            "label": COSMETIC_META.get(b, {}).get("label", ACHIEVEMENTS.get(b, {}).get("name", b.upper())),
            "color": COSMETIC_META.get(b, {}).get("color", 0x7D9D9C),
            "note":  COSMETIC_META.get(b, {}).get("note", "") or ACHIEVEMENTS.get(b, {}).get("description", ""),
        }
        for b in raw_badges
    ]

    data = {
        "discord": {
            "id":       str(user_id),
            "username": user["username"],
            "avatar":   user.get("avatar"),
        },
        "counters": {
            "checkin_streak":      counters.get("checkin:streak", 0),
            "checkin_best":        int(best_streak_row["best"] or 0) if best_streak_row else 0,
            "vote_total":          counters.get("topgg_votes_total", 0),
            "vote_streak":         counters.get("topgg_vote_streak:current", 0),
            "prestige_level":      counters.get("prestige_level", 0),
            "gacha_contributions": counters.get("gacha_contributions", 0),
        },
        "guilds": [
            {
                "guild_id":   str(g["guild_id"]),
                "score":      float(g["score"]),
                "yuan":       int(g["yuan"]),
                "rank":       g["rank"],
                "guild_name": g["guild_name"],
            }
            for g in guild_data
        ],
        "requests": [
            {
                "id":          r["id"],
                "wiki_title":  r["wiki_title"],
                "wiki_slug":   r["wiki_slug"],
                "status":      r["status"],
                "submitted_at": r["submitted_at"],
                "vote_count":  int(r["vote_count"]),
            }
            for r in req_data
        ],
        "achievements": achievements,
        "badges":       badges,
        "badge_preference": badge_pref,
    }

    await cache_set(cache_key, json.dumps(data), ex=60)
    return web.json_response(data)


# ── Portfolio helpers ──────────────────────────────────────────────────────────

def _stock_name(ticker: str) -> str:
    if ticker in REAL_STOCKS: return REAL_STOCKS[ticker]["name"]
    if ticker == ETF_TICKER:  return ETF_INFO["name"]
    return PENNY_STOCKS.get(ticker, {}).get("name", ticker)

def _stock_exchange(ticker: str) -> str:
    info = REAL_STOCKS.get(ticker)
    return info["exchange"] if info else "NYSE"

def _turbo_value_factor(direction: str, entry: float, knockout: float, current: float) -> float:
    if direction == "LONG":
        return (current - knockout) / (entry - knockout)
    return (knockout - current) / (knockout - entry)


async def _handle_portfolio_data(request):
    user = await _discord_session(request)
    if not user:
        return web.json_response({"error": "Not logged in"}, status=401)

    guild_id_str = request.rel_url.query.get("guild_id", "")
    if not guild_id_str.isdigit():
        return web.json_response({"error": "Invalid guild_id"}, status=400)

    guild_id = int(guild_id_str)
    user_id  = user["discord_id"]
    db       = request.app["db"]

    holdings, positions, prices_rows, user_row = await asyncio.gather(
        db.get_portfolio(guild_id, user_id),
        db.get_open_turbo_positions(guild_id, user_id),
        db._pool.fetch("SELECT ticker, price, open_price FROM stocks"),
        db._pool.fetchrow(
            "SELECT yuan FROM users WHERE guild_id = $1 AND user_id = $2",
            guild_id, user_id,
        ),
    )

    if not user_row:
        return web.json_response({"error": "Not a member of this server"}, status=403)

    prices     = {r["ticker"]: float(r["price"])      for r in prices_rows}
    day_opens  = {r["ticker"]: float(r["open_price"]) for r in prices_rows if r["open_price"]}

    holdings_out = []
    for h in holdings:
        ticker    = h["ticker"]
        cur       = prices.get(ticker, float(h["avg_cost"]))
        avg_cost  = float(h["avg_cost"])
        shares    = float(h["shares"])
        value     = cur * shares
        cost_val  = avg_cost * shares
        pnl       = value - cost_val
        pnl_pct   = (pnl / cost_val * 100) if cost_val > 0 else 0.0
        day_open  = day_opens.get(ticker)
        day_pct   = ((cur - day_open) / day_open * 100) if day_open else 0.0
        holdings_out.append({
            "ticker":        ticker,
            "name":          _stock_name(ticker),
            "exchange":      _stock_exchange(ticker),
            "shares":        shares,
            "avg_cost":      round(avg_cost, 4),
            "current_price": round(cur, 4),
            "value":         int(value),
            "pnl":           int(pnl),
            "pnl_pct":       round(pnl_pct, 2),
            "day_pct":       round(day_pct, 2),
        })

    turbos_out = []
    for p in positions:
        ticker   = p["ticker"]
        cur      = prices.get(ticker, float(p["entry_price"]))
        entry    = float(p["entry_price"])
        knockout = float(p["knockout"])
        factor   = max(0.0, _turbo_value_factor(p["direction"], entry, knockout, cur))
        cost     = int(p["cost"])
        value    = max(0, int(cost * factor))
        turbos_out.append({
            "position_id":   p["position_id"],
            "turbo_id":      p["turbo_id"],
            "ticker":        ticker,
            "name":          _stock_name(ticker),
            "direction":     p["direction"],
            "leverage":      p["leverage"],
            "entry_price":   round(entry, 4),
            "knockout":      round(knockout, 4),
            "current_price": round(cur, 4),
            "cost":          cost,
            "value":         value,
            "pnl":           value - cost,
        })

    held_shares = {h["ticker"]: float(h["shares"]) for h in holdings}

    market_status = all_exchange_status()

    ticker_groups = [
        ("NYSE",  ADR_TICKERS),
        ("LSE",   LSE_TICKERS),
        ("TSE",   TSE_TICKERS),
        ("BSE",   [ETF_TICKER]),
        ("Penny", PENNY_TICKERS),
    ]
    all_tickers_out = []
    for exchange_label, tickers in ticker_groups:
        for t in tickers:
            ex = _stock_exchange(t)
            cur      = prices.get(t, 0.0)
            day_open = day_opens.get(t)
            all_tickers_out.append({
                "ticker":         t,
                "name":           _stock_name(t),
                "exchange":       ex,
                "exchange_label": exchange_label,
                "current_price":  round(cur, 4),
                "owned_shares":   held_shares.get(t, 0.0),
                "day_pct":        round((cur - day_open) / day_open * 100, 2) if day_open else 0.0,
            })

    return web.json_response({
        "yuan":        int(user_row["yuan"]),
        "holdings":    holdings_out,
        "turbos":      turbos_out,
        "market":      market_status,
        "all_tickers": all_tickers_out,
    })


async def _handle_portfolio_history(request):
    user = await _discord_session(request)
    if not user:
        return web.json_response({"error": "Not logged in"}, status=401)

    guild_id_str = request.rel_url.query.get("guild_id", "")
    period       = request.rel_url.query.get("period", "1D").upper()
    if not guild_id_str.isdigit():
        return web.json_response({"error": "Invalid guild_id"}, status=400)
    if period not in _PERIOD_SECONDS:
        period = "1D"

    guild_id = int(guild_id_str)
    user_id  = user["discord_id"]
    since    = int(time.time()) - _PERIOD_SECONDS[period]
    db       = request.app["db"]

    _PRICE_CHART_PERIODS = {"5M", "1H", "6H", "1D"}
    if period in _PRICE_CHART_PERIODS:
        rows = await db.get_portfolio_price_chart(guild_id, user_id, since)
        return web.json_response({
            "period":   period,
            "points":   [{"ts": r["ts"], "value": int(r["value"])} for r in rows],
            "day_open": None,
        })

    now       = int(time.time())
    day_start = now - (now % 86400)

    rows, day_open_row = await asyncio.gather(
        db.get_portfolio_history(guild_id, user_id, since),
        db.get_portfolio_day_open(guild_id, user_id, day_start),
    )
    return web.json_response({
        "period":   period,
        "points":   [{"ts": r["ts"], "value": int(r["value"])} for r in rows],
        "day_open": int(day_open_row["value"]) if day_open_row else None,
    })


async def _handle_stock_chart(request):
    user = await _discord_session(request)
    if not user:
        return web.json_response({"error": "Not logged in"}, status=401)

    ticker = request.rel_url.query.get("ticker", "").upper()
    period = request.rel_url.query.get("period", "1D").upper()
    if ticker not in ALL_TICKERS:
        return web.json_response({"error": "Unknown ticker"}, status=400)
    if period not in _PERIOD_SECONDS:
        period = "1D"

    since = int(time.time()) - _PERIOD_SECONDS[period]
    db    = request.app["db"]

    rows, price_row = await asyncio.gather(
        db.get_price_history(ticker, since),
        db._pool.fetchrow("SELECT price, open_price FROM stocks WHERE ticker = $1", ticker),
    )
    current  = float(price_row["price"])      if price_row else None
    day_open = float(price_row["open_price"]) if price_row else None

    return web.json_response({
        "ticker":        ticker,
        "period":        period,
        "current_price": current,
        "day_open":      day_open,
        "points":        [{"ts": r["ts"], "close": float(r["close"])} for r in rows],
    })


async def _handle_portfolio_turbos_available(request):
    user = await _discord_session(request)
    if not user:
        return web.json_response({"error": "Not logged in"}, status=401)

    db    = request.app["db"]
    today = int(time.time()) // 86400
    rows, prices_rows = await asyncio.gather(
        db.get_daily_turbos(today),
        db._pool.fetch("SELECT ticker, price FROM stocks"),
    )
    prices = {r["ticker"]: float(r["price"]) for r in prices_rows}

    return web.json_response({
        "turbos": [
            {
                "id":            r["id"],
                "ticker":        r["ticker"],
                "name":          _stock_name(r["ticker"]),
                "exchange":      _stock_exchange(r["ticker"]),
                "direction":     r["direction"],
                "leverage":      r["leverage"],
                "entry_price":   round(float(r["entry_price"]), 4),
                "knockout":      round(float(r["knockout"]), 4),
                "current_price": round(prices.get(r["ticker"], float(r["entry_price"])), 4),
            }
            for r in rows
        ],
        "min_cost": TURBO_MIN_COST,
        "market":   all_exchange_status(),
    })


async def _handle_portfolio_buy(request):
    user = await _discord_session(request)
    if not user:
        return web.json_response({"error": "Not logged in"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    guild_id_str = str(body.get("guild_id", ""))
    ticker       = str(body.get("ticker", "")).upper()
    shares_raw   = body.get("shares")

    if not guild_id_str.isdigit():
        return web.json_response({"error": "Invalid guild_id"}, status=400)
    if ticker not in ALL_TICKERS:
        return web.json_response({"error": "Unknown ticker"}, status=400)
    try:
        shares = float(shares_raw)
        if shares <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return web.json_response({"error": "Invalid shares"}, status=400)

    guild_id = int(guild_id_str)
    user_id  = user["discord_id"]
    exchange = _stock_exchange(ticker)
    if not is_market_hours(exchange):
        return web.json_response({"error": f"{exchange} is closed right now."}, status=400)

    db     = request.app["db"]
    result = await db.buy_stock(guild_id, user_id, ticker, shares)
    if result is None:
        return web.json_response({"error": "Insufficient yuan or price unavailable"}, status=400)

    price      = result["price"]
    total_cost = result["total_cost"]
    new_row = await db._pool.fetchrow(
        "SELECT yuan FROM users WHERE guild_id = $1 AND user_id = $2", guild_id, user_id,
    )
    return web.json_response({
        "ok":         True,
        "ticker":     ticker,
        "shares":     shares,
        "price":      round(price, 4),
        "total_cost": total_cost,
        "new_yuan":   int(new_row["yuan"]) if new_row else 0,
    })


async def _handle_portfolio_sell(request):
    user = await _discord_session(request)
    if not user:
        return web.json_response({"error": "Not logged in"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    guild_id_str = str(body.get("guild_id", ""))
    ticker       = str(body.get("ticker", "")).upper()
    shares_raw   = body.get("shares")

    if not guild_id_str.isdigit():
        return web.json_response({"error": "Invalid guild_id"}, status=400)
    if ticker not in ALL_TICKERS:
        return web.json_response({"error": "Unknown ticker"}, status=400)
    try:
        shares = float(shares_raw)
        if shares <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return web.json_response({"error": "Invalid shares"}, status=400)

    guild_id = int(guild_id_str)
    user_id  = user["discord_id"]
    exchange = _stock_exchange(ticker)
    if not is_market_hours(exchange):
        return web.json_response({"error": f"{exchange} is closed right now."}, status=400)

    db        = request.app["db"]
    price_row = await db._pool.fetchrow("SELECT price FROM stocks WHERE ticker = $1", ticker)
    if not price_row:
        return web.json_response({"error": "Price unavailable"}, status=400)

    price  = float(price_row["price"])
    result = await db.sell_stock(guild_id, user_id, ticker, shares, price)
    if result is None:
        return web.json_response({"error": "Insufficient shares or position not found"}, status=400)

    new_row = await db._pool.fetchrow(
        "SELECT yuan FROM users WHERE guild_id = $1 AND user_id = $2", guild_id, user_id,
    )
    return web.json_response({
        "ok":       True,
        "ticker":   ticker,
        "shares":   shares,
        "price":    round(price, 4),
        "proceeds": result["proceeds"],
        "pnl":      result["pnl"],
        "new_yuan": int(new_row["yuan"]) if new_row else 0,
    })


async def _handle_portfolio_turbo_open(request):
    user = await _discord_session(request)
    if not user:
        return web.json_response({"error": "Not logged in"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    guild_id_str = str(body.get("guild_id", ""))
    turbo_id_raw = body.get("turbo_id")
    cost_raw     = body.get("cost")

    if not guild_id_str.isdigit():
        return web.json_response({"error": "Invalid guild_id"}, status=400)
    try:
        turbo_id = int(turbo_id_raw)
        cost     = int(cost_raw)
    except (TypeError, ValueError):
        return web.json_response({"error": "Invalid parameters"}, status=400)
    if cost < TURBO_MIN_COST:
        return web.json_response({"error": f"Minimum investment ¥{TURBO_MIN_COST:,}"}, status=400)

    guild_id = int(guild_id_str)
    user_id  = user["discord_id"]
    db       = request.app["db"]

    turbo = await db.get_turbo(turbo_id)
    if not turbo:
        return web.json_response({"error": "Turbo not found"}, status=404)

    today = int(time.time()) // 86400
    if int(turbo["day"]) != today:
        return web.json_response({"error": "This turbo has expired."}, status=400)

    exchange = _stock_exchange(turbo["ticker"])
    if not is_market_hours(exchange):
        return web.json_response({"error": f"{exchange} is closed right now."}, status=400)

    ok = await db.open_turbo_position(guild_id, user_id, turbo_id, cost)
    if not ok:
        return web.json_response({"error": "Insufficient yuan"}, status=400)

    new_row = await db._pool.fetchrow(
        "SELECT yuan FROM users WHERE guild_id = $1 AND user_id = $2", guild_id, user_id,
    )
    return web.json_response({
        "ok":       True,
        "turbo_id": turbo_id,
        "cost":     cost,
        "new_yuan": int(new_row["yuan"]) if new_row else 0,
    })


async def _handle_portfolio_turbo_close(request):
    user = await _discord_session(request)
    if not user:
        return web.json_response({"error": "Not logged in"}, status=401)

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    guild_id_str    = str(body.get("guild_id", ""))
    position_id_raw = body.get("position_id")

    if not guild_id_str.isdigit():
        return web.json_response({"error": "Invalid guild_id"}, status=400)
    try:
        position_id = int(position_id_raw)
    except (TypeError, ValueError):
        return web.json_response({"error": "Invalid position_id"}, status=400)

    guild_id = int(guild_id_str)
    user_id  = user["discord_id"]
    db       = request.app["db"]

    row = await db.get_turbo_position(guild_id, user_id, position_id)
    if not row or row["status"] != "open":
        return web.json_response({"error": "Position not found or already closed."}, status=404)

    turbo = await db.get_turbo(int(row["turbo_id"]))
    if not turbo:
        return web.json_response({"error": "Turbo data missing."}, status=500)

    exchange = _stock_exchange(turbo["ticker"])
    if not is_market_hours(exchange):
        return web.json_response({"error": f"{exchange} is closed right now."}, status=400)

    price_row = await db._pool.fetchrow("SELECT price FROM stocks WHERE ticker = $1", turbo["ticker"])
    current   = float(price_row["price"]) if price_row else float(turbo["entry_price"])
    entry     = float(turbo["entry_price"])
    knockout  = float(turbo["knockout"])
    factor    = max(0.0, _turbo_value_factor(turbo["direction"], entry, knockout, current))
    proceeds  = max(0, int(int(row["cost"]) * factor))
    pnl       = proceeds - int(row["cost"])

    closed = await db.close_turbo_position(position_id, pnl, "closed")
    if not closed:
        return web.json_response({"error": "Position already closed."}, status=409)
    await asyncio.gather(
        db.add_yuan(guild_id, user_id, proceeds),
        db.update_turbo_stats(guild_id, user_id, knocked=False, pnl=pnl),
    )

    new_row = await db._pool.fetchrow(
        "SELECT yuan FROM users WHERE guild_id = $1 AND user_id = $2", guild_id, user_id,
    )
    return web.json_response({
        "ok":       True,
        "proceeds": proceeds,
        "pnl":      pnl,
        "new_yuan": int(new_row["yuan"]) if new_row else 0,
    })


async def start_web_server(db):
    global _runner, _cache
    if _runner:
        print(f"Web dashboard already running at http://localhost:{PORT}")
        return

    hub = SSEHub()
    cache = StatCache(db, hub)
    await cache.start()
    _cache = cache

    app = web.Application(middlewares=[_suspended_middleware, _not_found_middleware])
    app["db"] = db
    app["cache"] = cache
    app["sse_hub"] = hub
    app.router.add_get("/social-credit/auth/discord",          _handle_discord_auth)
    app.router.add_get("/social-credit/auth/discord/callback", _handle_discord_callback)
    app.router.add_get("/social-credit/auth/discord/logout",   _handle_discord_logout)
    app.router.add_post("/social-credit/auth/discord/logout",  _handle_discord_logout)
    app.router.add_get("/api/discord/me",        _handle_discord_me)
    app.router.add_get("/social-credit/submit",                _rate_limit_public(_handle_submit_page))
    app.router.add_get("/social-credit/wishlist",              _rate_limit_public(_handle_wishlist_page))
    app.router.add_get("/api/requests/check",    _rate_limit_public(_handle_requests_check))
    app.router.add_post("/api/requests/submit",  _rate_limit_public(_handle_requests_submit))
    app.router.add_post("/api/requests/vote",    _rate_limit_public(_handle_requests_vote))
    app.router.add_post("/api/requests/delete",  _rate_limit_public(_handle_requests_delete))
    app.router.add_get("/api/requests/wishlist", _rate_limit_public(_handle_requests_wishlist))
    app.router.add_get("/social-credit/login", _require_admin_ip(_handle_login))
    app.router.add_post("/api/auth", _require_admin_ip(_handle_auth))
    app.router.add_get("/social-credit",            _rate_limit_public(_handle_landing))
    app.router.add_get("/social-credit/dashboard",  _rate_limit_public(_handle_index))
    app.router.add_get("/social-credit/privacy", _rate_limit_public(_handle_privacy))
    app.router.add_get("/social-credit/terms",   _rate_limit_public(_handle_terms))
    app.router.add_get("/social-credit/leaderboards", _rate_limit_public(_handle_leaderboards_page))
    app.router.add_get("/social-credit/admin", _require_admin(_handle_admin))
    app.router.add_post("/api/admin/command", _require_admin(_require_cap("system")(_handle_admin_command)))
    app.router.add_get("/api/routes", _rate_limit_public(_handle_routes))
    app.router.add_get("/social-credit/docs",       _rate_limit_public(_handle_docs))
    app.router.add_get("/api/stats", _rate_limit_public(_handle_stats))
    app.router.add_get("/api/stats/commands", _rate_limit_public(_handle_stats_commands))
    app.router.add_get("/api/stats/all", _rate_limit_public(_handle_stats_all))
    app.router.add_get("/api/stats/timeline", _rate_limit_public(_handle_stats_timeline))
    app.router.add_get("/api/stats/recent-events", _rate_limit_public(_handle_recent_events))
    app.router.add_get("/api/leaderboard", _rate_limit_public(_handle_leaderboard))
    app.router.add_get("/api/leaderboards/guilds", _rate_limit_public(_handle_guild_leaderboard))
    app.router.add_get("/api/stream", _rate_limit_public(_handle_sse))
    app.router.add_get("/api/admin/topgg-votes", _require_admin(_require_cap("system")(_handle_topgg_votes)))
    app.router.add_get("/api/admin/guild-list", _require_admin(_require_cap("broadcast")(_handle_guild_list)))
    app.router.add_get("/api/admin/user-lookup", _require_admin(_require_cap("users")(_handle_user_lookup)))
    app.router.add_post("/api/admin/user-yuan-adjust", _require_admin(_require_cap("users")(_handle_user_yuan_adjust)))
    app.router.add_post("/api/admin/broadcast-embed", _require_admin(_require_cap("broadcast")(_handle_broadcast_embed)))
    app.router.add_get("/api/announcement", _rate_limit_public(_handle_announcement))
    app.router.add_post("/api/admin/announcement",        _require_admin(_require_cap("broadcast")(_handle_admin_announcement_set)))
    app.router.add_get("/api/admin/requests",             _require_admin(_require_cap("gacha")(_handle_admin_requests)))
    app.router.add_post("/api/admin/requests/approve",    _require_admin(_require_reviewer(_handle_admin_requests_approve)))
    app.router.add_post("/api/admin/requests/reject",     _require_admin(_require_reviewer(_handle_admin_requests_reject)))
    app.router.add_post("/api/admin/requests/ban",        _require_admin(_require_reviewer(_handle_admin_requests_ban)))
    app.router.add_post("/api/admin/requests/edit",       _require_admin(_require_reviewer(_handle_admin_requests_edit)))
    app.router.add_get("/api/admin/whoami",               _require_admin(_handle_admin_whoami))
    app.router.add_get("/api/admin/submit-settings",      _require_admin(_require_cap("gacha")(_handle_admin_get_submit_settings)))
    app.router.add_post("/api/admin/submit-settings",     _require_admin(_require_cap("gacha")(_handle_admin_set_submit_settings)))
    app.router.add_get("/api/admin/logs/stream",          _require_admin(_require_cap("logs")(_handle_admin_logs_stream)))

    # Team management (owner only)
    app.router.add_get("/api/admin/team",                 _require_admin(_require_cap("team")(_handle_admin_team_list)))
    app.router.add_post("/api/admin/team/set",            _require_admin(_require_cap("team")(_handle_admin_team_set)))
    app.router.add_post("/api/admin/team/remove",         _require_admin(_require_cap("team")(_handle_admin_team_remove)))
    app.router.add_get("/api/admin/audit",                _require_admin(_require_cap("team")(_handle_admin_audit)))
    app.router.add_get("/api/admin/views",                _require_admin(_require_cap("system")(_handle_admin_views)))
    app.router.add_post("/api/admin/appearance",          _require_admin(_require_cap("appearance")(_handle_admin_appearance_set)))

    # Character editor (gacha capability)
    app.router.add_get("/api/admin/characters",              _require_admin(_require_cap("gacha")(_handle_admin_characters)))
    app.router.add_get("/api/admin/characters/meta",         _require_admin(_require_cap("gacha")(_handle_admin_character_meta)))
    app.router.add_get("/api/admin/characters/{cid}",        _require_admin(_require_cap("gacha")(_handle_admin_character_get)))
    app.router.add_post("/api/admin/characters/{cid}",       _require_admin(_require_cap("gacha")(_handle_admin_character_save)))
    app.router.add_post("/api/admin/characters/{cid}/images",_require_admin(_require_cap("gacha")(_handle_admin_character_upload)))
    app.router.add_post("/api/admin/characters/{cid}/delete",_require_admin(_require_cap("gacha")(_handle_admin_character_delete)))
    app.router.add_get("/social-credit/account",      _rate_limit_public(_handle_account_page))
    app.router.add_get("/api/account",  _rate_limit_public(_handle_account_api))
    app.router.add_get("/api/account/portfolio",                  _rate_limit_public(_handle_portfolio_data))
    app.router.add_get("/api/account/portfolio/history",          _rate_limit_public(_handle_portfolio_history))
    app.router.add_get("/api/account/portfolio/turbos/available", _rate_limit_public(_handle_portfolio_turbos_available))
    app.router.add_get("/api/account/stock/chart",                _rate_limit_public(_handle_stock_chart))
    app.router.add_post("/api/account/portfolio/buy",             _rate_limit_public(_handle_portfolio_buy))
    app.router.add_post("/api/account/portfolio/sell",            _rate_limit_public(_handle_portfolio_sell))
    app.router.add_post("/api/account/portfolio/turbo/open",      _rate_limit_public(_handle_portfolio_turbo_open))
    app.router.add_post("/api/account/portfolio/turbo/close",     _rate_limit_public(_handle_portfolio_turbo_close))
    app.router.add_post("/webhooks/topgg", _handle_topgg_webhook)
    app.router.add_get("/api/views",          _rate_limit_public(_handle_page_views))
    app.router.add_get("/api/appearance",     _rate_limit_public(_handle_appearance))
    app.router.add_get("/api/appearance.css", _handle_appearance_css)
    app.router.add_get("/robots.txt", _handle_robots)
    _STATIC_DIR = Path(__file__).parent / 'static'
    async def _handle_static(request: web.Request) -> web.Response:
        filename = request.match_info['filename']
        filepath = (_STATIC_DIR / filename).resolve()
        if not str(filepath).startswith(str(_STATIC_DIR.resolve())) or not filepath.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(filepath, headers={'Cache-Control': 'no-store'})
    app.router.add_get('/static/{filename:.+}', _handle_static)

    _mount_vn_editor(app)

    if using_fallback_salt():
        print("[web] WARNING: PSEUDONYM_SALT is not set - public stats are using a default, predictable salt. Set PSEUDONYM_SALT to a random secret.")
    if not os.getenv("ADMIN_ALLOWED_IPS"):
        print("[web] WARNING: ADMIN_ALLOWED_IPS is not set - /admin is reachable from any IP (still token-gated).")

    _runner = web.AppRunner(app)
    await _runner.setup()
    site = web.TCPSite(_runner, HOST, PORT)
    await site.start()
    print(f"Web dashboard running on {HOST}:{PORT}")
