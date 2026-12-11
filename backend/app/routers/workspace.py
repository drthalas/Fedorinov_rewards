from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from ..services import workspace


router = APIRouter()
ABOUT = "/legacy?tab=about"
PREFIX = "/legacy/about/workspace/"
BROWSER_KEY = "_workspace"
OPEN_ROUTES = {"/runtime/identity", "/version", "/updates/status", "/updates/check"}


def _local_origin(request: Request, controller: workspace.Workspace) -> str:
    host = request.headers.get("host", "")
    expected = controller.base.app_port
    if not request.client or request.client.host not in {"127.0.0.1", "::1"}:
        return ""
    if host not in {f"127.0.0.1:{expected}", f"localhost:{expected}", f"[::1]:{expected}"}:
        return ""
    return f"http://{host}"


def _local_action(request: Request, controller: workspace.Workspace) -> bool:
    origin = _local_origin(request, controller)
    return bool(
        origin and request.headers.get("origin") == origin
        and request.headers.get("sec-fetch-site") == "same-origin"
    )


def _generations(request: Request) -> set[str]:
    values = set(request.query_params.getlist(BROWSER_KEY))
    header = request.headers.get("x-rewards-workspace")
    if header:
        values.add(header)
    try:
        referer = urlsplit(request.headers.get("referer", ""))
        if referer.netloc == request.headers.get("host"):
            values.update(parse_qs(referer.query).get(BROWSER_KEY, []))
    except ValueError:
        pass
    return values


def _response(request: Request, detail: str, kind: str, status: int):
    if request.method == "GET" and request.headers.get("sec-fetch-mode") == "navigate" and kind in {"changed", "recovery"}:
        return RedirectResponse(f"{ABOUT}&workspace_notice={kind}", status_code=303, headers={"Cache-Control": "no-store"})
    return JSONResponse({"ok": False, "detail": detail}, status_code=status, headers={"Cache-Control": "no-store"})


class WorkspaceMiddleware:
    """Hold the current profile through routing, file streaming and response send."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        controller = workspace.current
        path = scope.get("path", "")
        if (
            controller is None or scope["type"] != "http" or path.startswith("/static/")
            or path in OPEN_ROUTES
        ):
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        about = path == "/legacy" and request.method in {"GET", "HEAD"} and request.query_params.get("tab") == "about"
        action = path.startswith(PREFIX)
        applying = path in {PREFIX + "apply", PREFIX + "recent"} and request.method == "POST"
        writes = request.method not in {"GET", "HEAD", "OPTIONS"}
        response = None
        with controller.lock:
            expected = {controller.generation}
            observed = _generations(request)
            if action and not _local_action(request, controller):
                response = _response(request, "Выбор папки доступен из локального окна программы.", "local", 403)
            elif not about and ((observed and observed != expected) or (writes and observed != expected)):
                response = _response(request, workspace.STALE, "changed", 409)
            elif controller.error and not (about or action):
                response = _response(request, workspace.RECOVERY, "recovery", 503)
            elif controller.switching or (applying and controller.requests):
                response = _response(request, workspace.BUSY, "busy", 409)
            elif applying:
                controller.switching = True
            else:
                controller.requests += 1
        if response is not None:
            await response(scope, receive, send)
            return

        request.state.workspace_generation = controller.generation
        request.state.workspace_error = controller.error
        request.state.workspace_recent = controller.recent
        request.state.workspace_local = bool(_local_origin(request, controller))

        async def send_uncached(message):
            if message["type"] == "http.response.start":
                headers = [(key, value) for key, value in message["headers"] if key not in {b"cache-control", b"referrer-policy"}]
                headers.extend(((b"cache-control", b"no-store"), (b"referrer-policy", b"same-origin")))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_uncached)
        finally:
            with controller.lock:
                if applying:
                    controller.switching = False
                else:
                    controller.requests -= 1


def _run(operation, *args):
    try:
        return operation(*args)
    except workspace.WorkspaceBusy as exc:
        raise HTTPException(409, str(exc)) from exc
    except workspace.WorkspaceError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post(PREFIX + "choose")
def choose():
    return _run(workspace.current.choose)


@router.post(PREFIX + "apply")
def apply(selection: str = ""):
    return {"generation": _run(workspace.current.apply, selection)}


@router.post(PREFIX + "recent")
def apply_recent(position: int):
    return {"generation": _run(workspace.current.apply_recent, position)}
