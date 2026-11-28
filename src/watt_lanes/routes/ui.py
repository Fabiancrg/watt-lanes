"""HTML pages. Each page is a Jinja shell that loads its data from the JSON API.

Pages need a signed-in user (else: redirect to /login, or /setup on first run);
the Settings pages need their permission.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from .. import __version__, i18n
from ..auth import principal_from_request
from ..config import CONFIG
from ..database import get_db
from .auth import me_out, setup_needed

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates"))


def _asset_version() -> str:
    """A fingerprint of the static files: it changes whenever a script or style changes, so browsers
    fetch the new files after an update instead of running cached ones with new pages."""
    digest = hashlib.sha256()
    static = Path(__file__).parent.parent / "static"
    for f in sorted(static.rglob("*")):
        if f.is_file():
            digest.update(f.relative_to(static).as_posix().encode())
            digest.update(f.read_bytes())
    return digest.hexdigest()[:12]


templates.env.globals.update(
    languages=i18n.LANGUAGES,
    i18n_version=i18n.VERSION,
    app_version=__version__,
    asset_version=_asset_version(),
    currency=CONFIG.currency,
    poll_seconds=max(2, CONFIG.collector_poll_seconds),
)


def _render(request: Request, template: str, context: dict, user: object = None) -> Response:
    """Render a page in the person's language: the template gets `lang` and the translation function `t`."""
    lang = i18n.language_of(request, user)
    return templates.TemplateResponse(request, template, {**context, "lang": lang, "t": i18n.translator(lang)})


@router.get("/i18n/{language}.js")
def catalogue(language: str) -> Response:
    """The translations for the pages' scripts; the address changes with them, so browsers can keep it for long."""
    if i18n.valid(language) is None:
        return Response(status_code=404)
    return Response(i18n.catalogue_script(language), media_type="application/javascript; charset=utf-8", headers={"Cache-Control": "public, max-age=31536000, immutable"})


def _page(request: Request, db: Session, template: str, active: str, permission: str | None = None, managers: bool = False, extra: dict | None = None) -> Response:
    """managers: the page is also for group managers (their own group's data sources and members)."""
    principal = principal_from_request(db, request) if not request.headers.get("authorization") else None
    user = principal.user if principal else None
    if user is None:
        if setup_needed(db):
            return RedirectResponse("/setup", status_code=303)
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/login?next={quote(target)}", status_code=303)
    if permission and not (principal.has(permission) or (managers and principal.is_group_manager)):  # type: ignore[union-attr]
        return RedirectResponse("/", status_code=303)
    me = me_out(principal).model_dump(mode="json")  # type: ignore[arg-type]
    return _render(request, template, {"active": active, "user": user, "me": me, "can": set(me["permissions"]), **(extra or {})}, user)


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, db: Session = Depends(get_db)) -> Response:
    return _page(request, db, "dashboard.html", "dashboard")


@router.get("/houses", response_class=HTMLResponse)
def houses(request: Request, db: Session = Depends(get_db)) -> Response:
    return _page(request, db, "houses.html", "houses")


@router.get("/houses/{house_id}", response_class=HTMLResponse)
def house(house_id: int, request: Request, db: Session = Depends(get_db)) -> Response:
    return _page(request, db, "house.html", "house", extra={"house_id": house_id})


@router.get("/houses/{house_id}/setup", response_class=HTMLResponse)
def house_setup(house_id: int, request: Request, db: Session = Depends(get_db)) -> Response:
    return _page(request, db, "house_setup.html", "houses", extra={"house_id": house_id})


@router.get("/sources", response_class=HTMLResponse)
def sources(request: Request, db: Session = Depends(get_db)) -> Response:
    return _page(request, db, "sources.html", "sources", "sources:manage", managers=True)


@router.get("/prices", response_class=HTMLResponse)
def market_prices(request: Request, db: Session = Depends(get_db)) -> Response:
    return _page(request, db, "prices.html", "prices")


@router.get("/users", response_class=HTMLResponse)
def users(request: Request, db: Session = Depends(get_db)) -> Response:
    return _page(request, db, "users.html", "users", "users:manage", managers=True)


@router.get("/signup-requests", response_class=HTMLResponse)
def signup_requests(request: Request, db: Session = Depends(get_db)) -> Response:
    return _page(request, db, "signup_requests.html", "signup", "users:manage")


@router.get("/groups", response_class=HTMLResponse)
def groups(request: Request, db: Session = Depends(get_db)) -> Response:
    return _page(request, db, "groups.html", "groups", "groups:manage")


@router.get("/roles", response_class=HTMLResponse)
def roles(request: Request, db: Session = Depends(get_db)) -> Response:
    return _page(request, db, "roles.html", "roles", "roles:manage")


@router.get("/settings", response_class=HTMLResponse)
def settings_home() -> Response:
    return RedirectResponse("/settings/sso", status_code=303)


@router.get("/settings/sso", response_class=HTMLResponse)
def settings_sso(request: Request, db: Session = Depends(get_db)) -> Response:
    return _page(request, db, "settings.html", "settings", "settings:manage")


@router.get("/settings/email", response_class=HTMLResponse)
def settings_email(request: Request, db: Session = Depends(get_db)) -> Response:
    return _page(request, db, "settings_email.html", "email", "settings:manage")


@router.get("/settings/tokens", response_class=HTMLResponse)
def settings_tokens(request: Request, db: Session = Depends(get_db)) -> Response:
    return _page(request, db, "tokens.html", "tokens", "tokens:manage")


@router.get("/audit", response_class=HTMLResponse)
def audit(request: Request, db: Session = Depends(get_db)) -> Response:
    return _page(request, db, "audit.html", "audit", "audit:read")


@router.get("/account", response_class=HTMLResponse)
def account(request: Request, db: Session = Depends(get_db)) -> Response:
    return _page(request, db, "account.html", "account")


@router.get("/login", response_class=HTMLResponse)
def login(request: Request, db: Session = Depends(get_db)) -> Response:
    if setup_needed(db):
        return RedirectResponse("/setup", status_code=303)
    if principal_from_request(db, request):
        return RedirectResponse("/", status_code=303)
    from ..sso import get_config, local_login_allowed, sso_enabled
    from .onboarding import signup_enabled

    sso = {"enabled": sso_enabled(db), "name": get_config(db)["name"], "local_login": local_login_allowed(db)}
    return _render(request, "login.html", {"mode": "login", "sso": sso, "error": request.query_params.get("error"), "signup": signup_enabled(db)})


# ── Public pages of the sign-up requests and invitations (no sign-in: the link's token is the key) ──


@router.get("/signup", response_class=HTMLResponse)
def signup(request: Request, db: Session = Depends(get_db)) -> Response:
    from .onboarding import signup_enabled

    if setup_needed(db) or not signup_enabled(db):
        return RedirectResponse("/login", status_code=303)
    return _render(request, "public.html", {"mode": "signup"})


@router.get("/signup/verify", response_class=HTMLResponse)
def signup_verify(request: Request) -> Response:
    return _render(request, "public.html", {"mode": "verify"})


@router.get("/invite", response_class=HTMLResponse)
def invite(request: Request) -> Response:
    return _render(request, "public.html", {"mode": "invite"})


@router.get("/setup", response_class=HTMLResponse)
def setup(request: Request, db: Session = Depends(get_db)) -> Response:
    if not setup_needed(db):
        return RedirectResponse("/login", status_code=303)
    return _render(request, "login.html", {"mode": "setup", "sso": {"enabled": False, "local_login": True}, "error": None, "signup": False})
