"""FastAPI server exposing Xplogent over REST + WebSocket.

REST is convenient for one-shot calls and inspection; the WebSocket streams the
full agent event log live and carries the approval round-trip (the browser
dashboard resolves ``approval_required`` events). The server is created lazily so
importing this module never requires FastAPI unless you actually serve.

This module only assembles the app: routes live in ``interfaces/api/routes/*``,
shared auth/origin checks and run state in ``interfaces/api/deps.py``.
"""

import asyncio
import os

from xplogent.core import repo_info
from xplogent.core.config import load_config, save_user_config
from xplogent.core.logging import get_logger
from xplogent.interfaces.api import deps

_startup_log = get_logger("startup")


def create_app():
    from contextlib import asynccontextmanager

    from fastapi import FastAPI
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import JSONResponse

    from xplogent.interfaces.api.routes import ALL_ROUTERS
    from xplogent.interfaces.api.security import configured_origins

    @asynccontextmanager
    async def lifespan(app: "FastAPI"):
        from xplogent.core.logging import install_redaction
        install_redaction()                 # after uvicorn set its loggers up
        cfg = load_config()
        sip_task = None
        from xplogent.voip.config_check import check_voip
        for problem in check_voip(cfg.voip or {}):
            _startup_log.warning("settings: %s", problem)
        from xplogent.voip.telephony import sip as sip_mod
        if sip_mod.wants_sip(cfg.voip or {}):
            sip_task = asyncio.create_task(sip_mod.apply_settings(cfg))
        ext_task = None
        if sip_mod.wants_extension(cfg.voip or {}):
            ext_task = asyncio.create_task(sip_mod.apply_settings(cfg, line="extension"))
        from xplogent.voip.service import get_service, recover_interrupted_calls
        try:                                # calls cut off by a stop mid-call
            recover_interrupted_calls(cfg, set(get_service().active))
        except Exception:  # noqa: BLE001 - never block start-up
            _startup_log.exception("could not recover interrupted calls")
        from xplogent.voip.hours import refresh_loop
        holidays_task = asyncio.create_task(refresh_loop())   # UK bank holidays, weekly
        callbacks_task = asyncio.create_task(get_service().callback_loop())   # promised callbacks
        dialler_task = asyncio.create_task(get_service().dialler.loop())     # campaigns
        from xplogent.voip.crm import outbox_loop
        outbox_task = asyncio.create_task(outbox_loop())     # CRM summaries not delivered yet
        from xplogent.core import nightly
        nightly_task = asyncio.create_task(nightly.loop())   # the automatic backup
        try:
            yield
        finally:
            holidays_task.cancel()
            callbacks_task.cancel()
            dialler_task.cancel()
            outbox_task.cancel()
            nightly_task.cancel()
            if sip_task is not None:
                sip_task.cancel()
            if ext_task is not None:
                ext_task.cancel()
            await sip_mod.shutdown()

    # Swagger lives at /api-docs: "/docs" is the knowledge base (it used to shadow GET /docs).
    app = FastAPI(title="Xplogent Agent API", version="0.1.0", lifespan=lifespan,
                  docs_url="/api-docs", redoc_url=None)
    # No wildcard CORS: the dashboard is served same-origin. Only explicitly configured
    # origins (server.allowed_origins / XPLOGENT_ALLOWED_ORIGINS, plus the Vite dev server)
    # may make cross-origin calls.
    _server_cfg = load_config().raw.get("server", {}) or {}
    app.add_middleware(
        CORSMiddleware,
        allow_origins=sorted(configured_origins(_server_cfg)),
        allow_methods=["*"], allow_headers=["*"], allow_credentials=True,
    )

    @app.middleware("http")
    async def _auth_mw(request, call_next):
        path = request.scope["path"]         # decoded, exactly what the router will match
        # Carrier/webhook callbacks come from servers (no browser Origin) and authenticate
        # with their own path secret, so they skip the browser checks too.
        if not path.startswith(deps.WEBHOOK_PREFIXES) and path not in deps.CRM_SIGNED_PATHS:
            problem = deps.browser_check(request.headers, path, "on" if deps.auth_required() else "")
            if problem:
                return JSONResponse({"error": problem}, status_code=403)
        deps.set_current(None)
        if not deps.is_public(path, request.method):
            access = deps.check_access(deps.request_token(request), deps.client_ip(request))
            access = deps.allowed(access, request.method, path)
            if access.identity is None:
                headers = {"Retry-After": str(access.retry_after)} if access.retry_after else None
                return JSONResponse({"error": access.error, **({"code": access.code} if access.code else {})},
                                    status_code=access.status, headers=headers)
            deps.set_current(access.identity)
        return await call_next(request)

    for router in ALL_ROUTERS:
        app.include_router(router)

    # Serve the built dashboard (same origin); declared after the API routes.
    _mount_dashboard(app)
    return app


def _dashboard_dir():
    from pathlib import Path

    candidates = []
    if os.environ.get("XPLOGENT_WEB_DIR"):                       # explicit override (Docker)
        candidates.append(Path(os.environ["XPLOGENT_WEB_DIR"]))
    candidates.append(Path(__file__).resolve().parents[2] / "web_dist")   # packaged build
    root = repo_info.repo_root()
    if root:
        candidates.append(root / "web" / "dist")
    candidates.append(Path(__file__).resolve().parents[3] / "web" / "dist")
    for path in candidates:
        if path.is_dir():
            return path
    return None


def _mount_dashboard(app) -> None:
    """Mount the built React dashboard at '/' if it exists (declared after the API)."""
    dist = _dashboard_dir()
    if not dist:
        # API-only mode: say so at '/', instead of a bare 404 that reads
        # like the server is broken.
        @app.get("/")
        async def _no_dashboard() -> dict:
            return {"service": "xplogent", "dashboard": "not built",
                    "detail": "The API is running, but no dashboard build was found. "
                              "Build it once: cd web && npm install && npm run build "
                              "(or use the Docker install, which includes it). "
                              "API docs pattern: /health, /status, /config."}
        return
    from fastapi.staticfiles import StaticFiles

    class Dashboard(StaticFiles):
        """The page itself is always revalidated (a new build shows up on the next load,
        instead of a cached old page running against the new API); the hashed files
        under assets/ never change, so they may be cached for good."""

        async def get_response(self, path, scope):
            resp = await super().get_response(path, scope)
            resp.headers["Cache-Control"] = ("public, max-age=31536000, immutable"
                                             if path.startswith("assets/") else "no-cache")
            return resp

    app.mount("/", Dashboard(directory=str(dist), html=True), name="dashboard")


def run_server(host: str | None = None, port: int | None = None,
               open_browser: bool = False) -> None:
    import uvicorn

    host = host or os.environ.get("XPLOGENT_API_HOST", "127.0.0.1")
    port = int(port or os.environ.get("XPLOGENT_API_PORT", 8765))
    # Keep the bind address after a self-update restart, and never pop a browser tab.
    deps.SERVE_ARGS[:] = ["up", "--port", str(port), "--host", host, "--no-browser"]

    # Security: when exposed beyond localhost, require an access token. Generate
    # and persist one automatically if the operator hasn't set their own.
    _is_local = host in ("127.0.0.1", "localhost", "::1", "")
    # Behind a reverse proxy the app binds to localhost but is still internet-facing,
    # so the deployment files set XPLOGENT_BEHIND_PROXY=1 to demand a token anyway.
    _behind_proxy = os.environ.get("XPLOGENT_BEHIND_PROXY", "").lower() in ("1", "true", "yes")
    if not _is_local or _behind_proxy:
        cfg = load_config()
        if (not os.environ.get("XPLOGENT_AUTH_TOKEN", "").strip()
                and not str(cfg.raw.get("server", {}).get("auth_token") or "").strip()):
            import secrets as _pysecrets

            token = _pysecrets.token_urlsafe(32)
            save_user_config({"server": {"auth_token": token}})
            import sys as _sys

            from xplogent.core.config import xplogent_home as _home

            print("\n  Access token enabled (exposed or behind a proxy).")
            if _sys.stdout.isatty():
                print(f"  Your dashboard token:  {token}")
            else:
                # Not a terminal (service / `xplogent start` log file): don't write the
                # secret into a log; point at where it's stored instead.
                print(f"  Token saved in {_home() / 'config.yaml'} (server.auth_token); "
                      "run `xplogent token` to rotate.")
            print("  Paste it when the dashboard prompts (Settings → re-generate to rotate).\n")

    if open_browser:
        import threading
        import webbrowser

        url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}"
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
        if _dashboard_dir() is None:
            print("Dashboard not built yet — serving API only. "
                  "Build it with: cd web && npm install && npm run build")

    uvicorn.run(create_app(), host=host, port=port, proxy_headers=True,
                forwarded_allow_ips=os.environ.get("XPLOGENT_FORWARDED_ALLOW_IPS", "127.0.0.1"))
