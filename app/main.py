import hmac
import html
import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.routes import router as api_router
from app.api.webhooks import router as webhook_router
from app import seo
from app.core.config import get_settings
from app.core.guard import allowlisted, client_ip
from app.services import connections, growth, homepage_test

logging.basicConfig(level=logging.INFO)
# httpx logs every request URL at INFO, query string included, and some providers take the API
# key in the URL (OS Places): keep those loggers to warnings and errors.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

from app.core.errors import init_errors  # noqa: E402

init_errors("api")
# The interactive API docs are for local work: the public site doesn't list its endpoints.
_docs = {} if not get_settings().is_production else {"docs_url": None, "redoc_url": None, "openapi_url": None}
app = FastAPI(title=get_settings().brand_name, version="0.1.0", **_docs)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
app.include_router(api_router)
app.include_router(webhook_router)

WEB = Path(__file__).resolve().parent.parent / "web"


PREVIEW_TAGS = """<meta name="description" content="{desc}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="{{{{BRAND}}}}">
<meta property="og:title" content="{{{{BRAND}}}}: bin day reminders on WhatsApp">
<meta property="og:description" content="{desc}">
<meta property="og:url" content="{{{{PUBLIC_URL}}}}/">
{{{{LINK_PICTURE}}}}
""".format(desc="A free WhatsApp assistant that reminds you which bin to put out the night before "
                "collection. Works with 300+ UK councils.")


# The Christmas link picture goes when the website's Christmas banner does (the script at the end of
# web/designs/oat.html), then og.jpg is back by itself.
XMAS_PICTURE_ENDS = datetime(2027, 1, 11, tzinfo=UTC)


def link_picture(agent: str = "", now: datetime | None = None) -> str:
    """The picture tags for a shared link. Apps keep the picture they first fetched from an address, so a
    new picture needs a new file name or ?v=. WhatsApp can cut a wide picture down to a small square,
    which would chop the words, so its fetcher gets a square one."""
    if (now or datetime.now(UTC)) >= XMAS_PICTURE_ENDS:
        name, height, card = "og.jpg?v=4", 1200, "summary"
        alt = "{{BRAND}}, a blue bin with a yellow lid, giving a thumbs up"
    else:
        square = "whatsapp/" in agent.lower()
        name, height = ("og-xmas-square.jpg?v=1", 1200) if square else ("og-xmas.jpg?v=1", 630)
        card = "summary_large_image"
        alt = "Don't miss your Christmas bin collection. {{BRAND}}.uk. Three wheelie bins in the snow, with holly."
    return f"""<meta property="og:image" content="{{{{PUBLIC_URL}}}}/static/{name}">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="{height}">
<meta property="og:image:alt" content="{alt}">
<meta name="twitter:card" content="{card}">"""


def render_index(page: Path | None = None, home_test: str | None = None, agent: str = "") -> str:
    """The page with the brand and links filled in. Read on every request, so edits to web/
    (mounted into the container) show on refresh. {{BRAND}}, {{PARENT_NAME}}, {{PARENT_URL}},
    {{PRIVACY_URL}}, {{TERMS_URL}}, {{PUBLIC_URL}} and {{WA_HI_LINK}} are for HTML text and attributes; {{BRAND_JSON}} is a JS
    string literal, safe inside <script>."""
    s = get_settings()
    page = (page or WEB / "index.html").read_text(encoding="utf-8")
    if "{{LINK_PICTURE}}" not in page:  # every design gets the link preview (WhatsApp etc.)
        page = re.sub(r"(</title>\n?)", lambda m: m.group(1) + PREVIEW_TAGS, page, count=1)
    page = page.replace("{{LINK_PICTURE}}", link_picture(agent))
    brand_json = json.dumps(s.brand_name).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    page = page.replace("{{BRAND_JSON}}", brand_json)
    page = page.replace("{{TURNSTILE_SITE_KEY_JSON}}", json.dumps(s.turnstile_site_key).replace("<", "\\u003c"))
    # Product analytics (services/analytics.py): only on designs that ask for it with this token
    # (oat and og; each tags its events with design). null = off.
    ph = {"key": s.posthog_key, "host": s.posthog_web_host,
          "ui": s.posthog_host.replace(".i.posthog.com", ".posthog.com")} if s.posthog_key else None
    # Which side of the home page test this visitor is on (services/homepage_test.py). null = not in it.
    page = page.replace("{{HOME_TEST_JSON}}", json.dumps(home_test))
    page = page.replace("{{POSTHOG_JSON}}", json.dumps(ph).replace("<", "\\u003c"))
    from app.services.reminders import start_link

    # The last step's WhatsApp link, with "Hi Binjamin, please start my bin reminders" ready to
    # send (same for everyone: no code in it). Empty without a business number (local, demo):
    # the page then turns reminders on directly.
    wa_hi = start_link() if s.meta_display_number else ""
    for token, value in (("WA_HI_LINK", wa_hi), ("PUBLIC_URL", s.public_base_url.rstrip("/")),
                         ("BRAND", s.brand_name), ("PARENT_NAME", s.parent_name),
                         ("PARENT_URL", s.parent_url), ("PRIVACY_URL", s.privacy_url),
                         ("TERMS_URL", s.terms_url)):
        page = page.replace("{{" + token + "}}", html.escape(value))
    return page


if WEB.exists():
    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False, response_class=HTMLResponse)
    @app.get("/static/index.html", include_in_schema=False, response_class=HTMLResponse)
    @app.api_route("/about", methods=["GET", "HEAD"], include_in_schema=False, response_class=HTMLResponse)
    @app.api_route("/faqs", methods=["GET", "HEAD"], include_in_schema=False, response_class=HTMLResponse)
    @app.api_route("/privacy", methods=["GET", "HEAD"], include_in_schema=False, response_class=HTMLResponse)
    @app.api_route("/terms", methods=["GET", "HEAD"], include_in_schema=False, response_class=HTMLResponse)
    def index(request: Request):
        path = request.url.path if request.url.path in seo.PAGES else "/"
        home = _home_page()
        side = None
        agent = request.headers.get("user-agent", "")
        if request.method == "GET" and get_settings().home_design == homepage_test.USUAL:
            ip = client_ip(request)
            side = homepage_test.page_for(ip, agent, ours=allowlisted(ip))
        if side == homepage_test.TRY:
            home = WEB / "designs" / f"{homepage_test.TRY}.html"
        # Off the public address (the server's IP, a test copy) the page stays out of search.
        headers = {} if seo.is_canonical_host(request.url.hostname) else {"X-Robots-Tag": "noindex"}
        return HTMLResponse(seo.apply(render_index(home, side, agent), path, seo.lastmod_iso(home)), headers=headers)

    def _home_page() -> Path:
        """The page the public site serves: a design in web/designs (HOME_DESIGN), else index.html."""
        name = get_settings().home_design
        page = WEB / "designs" / f"{name}.html"
        return page if name and re.fullmatch(r"[a-z0-9-]{1,40}", name) and page.is_file() else WEB / "index.html"

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        """Search engines and old browsers ask for /favicon.ico whatever the page links."""
        return FileResponse(WEB / "favicon.ico", media_type="image/x-icon",
                            headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/robots.txt", include_in_schema=False, response_class=PlainTextResponse)
    def robots():
        return PlainTextResponse(seo.robots_txt())

    @app.get("/sitemap.xml", include_in_schema=False)
    def sitemap():
        return Response(seo.sitemap_xml(seo.lastmod_of(_home_page())), media_type="application/xml")

    @app.get("/llms.txt", include_in_schema=False, response_class=PlainTextResponse)
    def llms():
        return PlainTextResponse(seo.llms_txt(render_index(_home_page())))

    @app.api_route("/r/{code}", methods=["GET", "HEAD"], include_in_schema=False)
    @app.get("/s/{code}", include_in_schema=False)  # old Share-button links
    @app.get("/w/{code}", include_in_schema=False)  # old WhatsApp invite links
    def referral_link(code: str, request: Request):
        """Someone's share link (binjamin.uk/r/<code>): counts the visit (ChangeLog "ref_visit" on
        whoever shared it), then opens the website with the referral saved, so their friend's
        sign-up is credited to them. Link-preview fetches (WhatsApp, Facebook) aren't counted."""
        from sqlalchemy import select

        from app.core.db import session_factory
        from app.models import ChangeLog, User

        if not re.fullmatch(r"[A-Za-z0-9_-]{4,12}", code):
            return RedirectResponse("/", status_code=302)
        agent = request.headers.get("user-agent", "")
        if not re.search(r"WhatsApp|facebookexternalhit|Facebot|bot|crawl|preview", agent, re.I):
            db = session_factory()()
            try:
                u = db.scalar(select(User).where(User.referral_code == code))
                if u is not None:
                    db.add(ChangeLog(scope="user", scope_id=u.id, kind="ref_visit", diff={}))
                    db.commit()
            except Exception:
                logging.getLogger(__name__).exception("referral visit not recorded")
                db.rollback()
            finally:
                db.close()
        return RedirectResponse(f"/?ref={code}", status_code=302)

    @app.get("/d/{name}", include_in_schema=False, response_class=HTMLResponse)
    @app.get("/d/{name}/about", include_in_schema=False, response_class=HTMLResponse)
    @app.get("/d/{name}/faqs", include_in_schema=False, response_class=HTMLResponse)
    @app.get("/d/{name}/privacy", include_in_schema=False, response_class=HTMLResponse)
    @app.get("/d/{name}/terms", include_in_schema=False, response_class=HTMLResponse)
    def design(name: str):
        """Design variants side by side: web/designs/<name>.html at /d/<name> (e.g. /d/silly)."""
        page = WEB / "designs" / f"{name}.html"
        if not re.fullmatch(r"[a-z0-9-]{1,40}", name) or not page.is_file():
            raise HTTPException(404, "No such design")
        # previews of the same site: never indexed, so they can't compete with the real pages
        return HTMLResponse(render_index(page), headers={"X-Robots-Tag": "noindex, nofollow"})

    @app.get("/check/{token}", include_in_schema=False)
    def private_page(token: str, data: bool = False):
        """The home page test's numbers, the map of who brought whom and how we're growing, for whoever has the link.
        Anything else is a plain 404."""
        page = None
        headers = {"X-Robots-Tag": "noindex, nofollow, noarchive", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"}
        map_token = connections.token()
        if data and map_token and hmac.compare_digest(token.encode(), map_token.encode()):
            return Response(connections.page_data(), media_type="application/json", headers=headers)
        for right, build in ((homepage_test.token(), homepage_test.results_page), (map_token, connections.page),
                             (growth.token(), growth.page)):
            if right and hmac.compare_digest(token.encode(), right.encode()):
                page = build()
        if page is None:
            raise HTTPException(404, "Not Found")
        return HTMLResponse(page, headers=headers)

    HOSTED = Path(__file__).resolve().parent.parent / "hosted"

    @app.api_route("/p/{slug}", methods=["GET", "HEAD"], include_in_schema=False)
    def hosted_page(slug: str):
        """One-off pages we host for someone else (e.g. an Alfred survey landing page): hosted/<slug>.html
        at /p/<slug>. Unlisted: not in the sitemap or robots.txt, never indexed, never linked from the
        site; the slug has a random part so it can't be guessed."""
        page = HOSTED / f"{slug}.html"
        if not re.fullmatch(r"[a-z0-9-]{8,60}", slug) or not page.is_file():
            raise HTTPException(404, "No such page")
        return FileResponse(page, media_type="text/html; charset=utf-8", headers={
            "X-Robots-Tag": "noindex, nofollow, noarchive", "Referrer-Policy": "no-referrer",
            # no-cache: browsers check back every visit, so an edit shows on the next refresh
            "Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=WEB), name="static")


@app.exception_handler(StarletteHTTPException)
async def not_found_page(request, exc):
    """Pages that don't exist get the 404 page (Binji's already collected it); the API and anything
    that isn't a browser asking for a page keep the usual JSON error."""
    wants_page = "text/html" in request.headers.get("accept", "")
    if exc.status_code == 404 and wants_page and not request.url.path.startswith(("/api", "/webhooks")):
        page = WEB / "404.html"
        if page.is_file():
            return HTMLResponse(render_index(page), status_code=404)
    return await http_exception_handler(request, exc)
