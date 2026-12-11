from functools import lru_cache
from hashlib import sha256

from fastapi.templating import Jinja2Templates
from starlette.datastructures import URL

from ..config import PROJECT_ROOT, get_settings
from ..services.display import (
    bool_class,
    dash_if_empty,
    format_bool,
    format_birth_year,
    format_date,
    format_money,
    has_media_path,
    safe_external_url,
)
from ..services.dates import format_birth_year_input, format_date_input
from ..services.media import resolve_media_path
from ..services.notifications import transient_notifications


templates = Jinja2Templates(directory=PROJECT_ROOT / "backend" / "app" / "templates")


STATIC_ASSET_VERSION = "20260902-ale409-pdf-corrective"


@lru_cache(maxsize=256)
def static_asset_digest(path: str) -> str:
    # Hash the installed bytes, including assets transformed by the packager.
    # The normal updater restarts the process, so this cache is per build/run.
    root = (PROJECT_ROOT / "backend" / "app" / "static").resolve()
    asset = (root / path).resolve()
    if not asset.is_relative_to(root):
        raise ValueError("Static asset must be inside the application static directory")
    return sha256(asset.read_bytes()).hexdigest()


def static_url(path: str) -> str:
    return str(URL(path=f"/static/{path}").include_query_params(
        v=STATIC_ASSET_VERSION, sha=static_asset_digest(path),
    ))


def media_url(path: object, required: bool = False) -> str:
    value = path if isinstance(path, str) else ""
    url = URL(path="/media").include_query_params(path=value)
    from ..services.workspace import current

    if current is not None:
        url = url.include_query_params(_workspace=current.generation)
    return str(url.include_query_params(required="true") if required else url)


def photo_view_url(path: object, label: object = "", return_to: object = "") -> str:
    value = path if isinstance(path, str) else ""
    query = {"path": value}
    if isinstance(label, str) and label:
        query["label"] = label
    if isinstance(return_to, str) and return_to.startswith("/"):
        query["return_to"] = return_to
    return str(URL(path="/photo/view").include_query_params(**query))


def editable_media_exists(path: object) -> bool:
    from ..services.media import resolve_media
    resolution = resolve_media(get_settings(), path)
    return bool(resolution.serving_path and not resolution.fallback)


def media_exists(path: object) -> bool:
    settings = get_settings()
    value = path if isinstance(path, str) else ""
    return resolve_media_path(settings, value) is not None


templates.env.globals["media_url"] = media_url
templates.env.globals["photo_view_url"] = photo_view_url
templates.env.globals["static_url"] = static_url
templates.env.globals["STATIC_ASSET_VERSION"] = STATIC_ASSET_VERSION
templates.env.globals["media_exists"] = media_exists
templates.env.globals["transient_notifications"] = transient_notifications
templates.env.globals["has_media_path"] = has_media_path
templates.env.globals["safe_external_url"] = safe_external_url
templates.env.filters["bool_class"] = bool_class
templates.env.filters["dash"] = dash_if_empty
templates.env.filters["format_bool"] = format_bool
templates.env.filters["format_birth_year"] = format_birth_year
templates.env.filters["format_date"] = format_date
templates.env.filters["format_birth_year_input"] = format_birth_year_input
templates.env.filters["format_date_input"] = format_date_input
templates.env.filters["format_money"] = format_money

templates.env.globals["editable_media_exists"] = editable_media_exists
