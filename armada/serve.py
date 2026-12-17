"""`armada serve` — the interactive local app (SPEC §13).

A real, clickable cockpit served on 127.0.0.1: browse agents and jobs, read each job's actual
prompt, **run** a job (mock or the live engine) and watch the output, ask "what's due now", and
one-click **Update & Restart** (the signed updater in an installed copy, git pull in a checkout). stdlib-only, local-only, no deps — the
engine underneath is the same runner/scheduler the CLI uses. Later this same UI gets wrapped in a
native window; today it's the browser reaching http://127.0.0.1:<port>.
"""
from __future__ import annotations
from .background import process_options
import http.server, io, json, logging, os, socket, subprocess, sys, threading, time, urllib.parse, contextlib
from pathlib import Path
from . import activerealm, reader, render, scheduler, util, brand, origins, local_auth
from .util import safe_seg
from .http_limits import BoundedHTTPServer, RequestError, read_body, defer_refusal
from .routes import realm as routes_realm, agents as routes_agents, jobs as routes_jobs
from .routes import caps as routes_caps, catalogue as routes_catalogue, settings as routes_settings
from .routes import dashboard as routes_dashboard, _shared as routes_shared
from .routes import voice as routes_voice
from .realm_registry import ensure as _reg_ensure, load as _reg_load
from .util import swallowed
from .request_context import RealmContext, RealmMismatch, SELECTION_LOCK, content_path, bind_content_html

REPO = Path(__file__).resolve().parents[1]
STATIC_ROOT = Path(__file__).resolve().parent / "webui" / "static"
log = logging.getLogger("armada.serve")

# Set by Handler._restart just before it re-executes this process; see _serve_until_done.
RESTARTING = threading.Event()
_RESTART_LOCK = threading.Lock()
_content_httpd = None


class Handler(routes_voice.VoiceRoutes, routes_realm.RealmRoutes, routes_agents.AgentRoutes, routes_jobs.JobRoutes,
              routes_caps.CapabilityRoutes, routes_catalogue.CatalogueRoutes,
              routes_settings.SettingsRoutes, routes_dashboard.DashboardRoutes,
              routes_shared.SharedRoutes, http.server.BaseHTTPRequestHandler):
    realm = "."
    from .execution import ACTIVE_RUNS as _streams, RUNS_LOCK as _streams_lock

    def handle(self):
        # One request per connection: a second request must pass admission again.
        # Streaming responses can still remain open until their operation ends.
        self.close_connection = True
        self.handle_one_request()
        self.close_connection = True

    def _bind_request(self, *, mutation=False):
        """Capture once per HTTP request, including reused connections, before dispatching work."""
        self._body_cache = None
        self._sandbox_this = False
        body = self._body() if mutation else {}
        with SELECTION_LOCK:
            current = RealmContext.capture(type(self).realm)
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            route_identity = None
            if path.startswith("/r/"):
                pieces = path.split("/", 3)
                if len(pieces) != 4 or not content_path("/" + pieces[3]):
                    raise RealmMismatch("Invalid realm content link.")
                route_identity = pieces[2]
                path = "/" + pieces[3]
                self.path = urllib.parse.urlunsplit(parsed._replace(path=path))
            query_ids = urllib.parse.parse_qs(parsed.query).get("_realm", [])
            supplied = query_ids + ([self.headers["X-Armada-Realm"]] if self.headers.get("X-Armada-Realm") else [])
            if mutation:
                if body.get("_realm") is not None:
                    supplied.append(str(body["_realm"]))
            if route_identity:
                supplied.append(route_identity)
            if len(set(supplied)) > 1:
                raise RealmMismatch("Conflicting realm identities; reload the page.")
            identity = supplied[0] if supplied else None
            global_post = path in {"/restart", "/update", "/api/update-cancel", *self._WELCOME_POST}
            requires_identity = (mutation and not global_post) or content_path(path) or path == "/api/chat-stop"
            if requires_identity and not identity:
                raise RealmMismatch("This request needs a realm identity. Reload the page and retry.")
            from .thread_windows import COMPANION_GET, COMPANION_POST
            companion = (self.headers.get("X-Armada-Companion") == "thread"
                         and path in (COMPANION_POST if mutation else COMPANION_GET))
            if identity and identity != current.realm_id:
                if companion or (not mutation and (content_path(path) or path == "/api/chat-stop")):
                    current = RealmContext.resolve(identity, current)
                else:
                    raise RealmMismatch("The selected realm changed. Reload the page before continuing.")
            self.request_context = current
            self.realm = current.root  # instance shadow: later selector changes cannot retarget this request

    def _send(self, code, body, ctype="text/html; charset=utf-8", cache: str = "", csp: str = ""):
        if code >= 400:
            defer_refusal(self.connection)
        ctx = getattr(self, "request_context", None)
        if (ctx and isinstance(body, str) and ctype.startswith("text/html")
                and not getattr(self, "_sandbox_this", False) and not getattr(self, "_CONTENT_ONLY", False)):
            body = bind_content_html(body, ctx)
            if "<head>" in body:
                from .assets import js
                # Load before any inline app script; all requests inherit this page's immutable ID.
                body = body.replace("<head>", '<head><meta name="armada-realm" content="' + ctx.realm_id
                                    + '">' + js("realm-context"), 1)
        b = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if csp:
            self.send_header("Content-Security-Policy", csp)
        elif getattr(self, "_sandbox_this", False):
            # Untrusted content served from the app's own origin — only when the content server
            # couldn't start (5.8a). Opaque origin: its scripts can reach nothing of the app's.
            self.send_header("Content-Security-Policy",
                             "sandbox allow-scripts allow-forms allow-popups allow-downloads allow-modals")
        if cache:
            # Cacheable static assets (CSS/JS/fonts). Safe because their <link>/<script> URLs carry a
            # ?v=<mtime> cache-buster that changes on Update & Restart, forcing a refetch of changed
            # files. Caching stops the per-navigation re-download of CSS/JS/fonts that made every page
            # change flash the fallback font and jump the layout.
            self.send_header("Cache-Control", cache)
        else:
            # HTML/JSON: never cache — a full-page navigation must always get fresh server-rendered UI.
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        self.end_headers()
        self.wfile.write(b)

    def send_error(self, code, message=None, explain=None):
        defer_refusal(self.connection)
        return super().send_error(code, message, explain)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj), "application/json; charset=utf-8")

    def _query(self):
        q = urllib.parse.urlparse(self.path).query
        return {k: v[0] for k, v in urllib.parse.parse_qs(q).items()}

    def _body(self) -> dict:
        if getattr(self, "_body_cache", None) is not None:
            return self._body_cache
        self._body_cache = read_body(self)
        return self._body_cache

    def _same_origin(self) -> bool:
        """CSRF guard: a local server is reachable by any page in the browser. Block a mutating
        request whose Origin doesn't match our Host. Requests with no Origin (curl, the app's
        own tooling, non-browser clients) have no cross-site vector, so they pass."""
        origin = self.headers.get("Origin")
        if not origin:
            return True
        try:
            return urllib.parse.urlparse(origin).netloc == self.headers.get("Host", "")
        except Exception:  # noqa
            log.debug('_same_origin: failed; returning a fallback', exc_info=True)
            return False

    # Names this server answers to. It only ever binds 127.0.0.1, so a request naming any other host
    # arrived through DNS rebinding: a web page whose own domain has been re-pointed at 127.0.0.1.
    # To the browser that page is then same-origin with us — it can read every GET and its POSTs
    # carry a matching Origin/Host pair, so _same_origin() alone waves them through — and a POST to
    # /api/chat-stream starts an agent turn that runs with the engine's permissions skipped.
    # Checking Host closes it: a rebound request still says the attacker's name.
    _LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]", "::1")

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        if host.startswith("["):                       # [::1]:8756
            name = host[: host.find("]") + 1] if "]" in host else host
        else:
            name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
        return name in self._LOCAL_HOSTS

    def _refuse_host(self) -> None:
        log.warning("refused request for %s with Host=%r (not a local name — DNS rebinding?)",
                    self.path, self.headers.get("Host"))
        self._send(421, "misdirected request", "text/plain")

    def log_message(self, *args):  # noqa — silence default per-request stderr spam; we log our own
        pass

    # A page on another origin — a website, or the content server's own untrusted pages (5.8a) — can
    # make the browser GET any URL here (an <img>, a link), and a few GETs change things (/switch,
    # /api/chat-stop). Browsers say where a request came from; refuse the ones from elsewhere. Static
    # files stay loadable; the app window's own navigations are same-origin or "none".
    _REFUSE_CROSS_SITE = True

    def _cross_site(self) -> bool:
        sfs = (self.headers.get("Sec-Fetch-Site") or "").lower()
        # This public page contains no secret or realm data. Authentication still
        # requires a bearer token from the owner-only launch file on its POST.
        if urllib.parse.urlparse(self.path).path == '/auth':
            return False
        return self._REFUSE_CROSS_SITE and sfs in ("cross-site", "same-site") \
            and not urllib.parse.urlparse(self.path).path.startswith("/static/")

    def _document_request(self):
        path = urllib.parse.urlsplit(self.path).path
        return (self.command == "GET" and not getattr(self, "_CONTENT_ONLY", False)
                and not path.startswith(("/api/", "/static/"))
                and (self.headers.get("Sec-Fetch-Dest") == "document"
                     or "text/html" in self.headers.get("Accept", "")))

    def _recovery_page(self, status, message="", *, exception=False):
        from uuid import uuid4
        from .webui.recovery import page
        reference = uuid4().hex[:12]
        # Do not record query strings, cookies or credentials in navigation diagnostics.
        route = urllib.parse.urlsplit(self.path).path
        log.log(logging.ERROR if exception else logging.WARNING,
                "GET %s failed (HTTP %s; reference %s; browser=%s; credential=%s)",
                route, status, reference,
                'webview/edge' if 'Edg/' in self.headers.get('User-Agent', '') else
                'chrome' if 'Chrome/' in self.headers.get('User-Agent', '') else 'other',
                'present' if self.headers.get('Cookie') or self.headers.get('Authorization') else 'absent',
                exc_info=exception)
        self.request_context = None  # Home must drop the stale realm identity.
        self._send(status, page(status, reference, message),
                   csp="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'")

    def _authenticated(self) -> bool:
        session = getattr(self.server, "auth", None)
        if session is not None and session.allows(self.headers):
            return True
        if self._document_request():
            self._recovery_page(401)
        else:
            self._json(401, {"ok": False, "error": "Open ARMADA to access this local session."})
        return False

    def do_GET(self):
        self._sandbox_this = False             # per request, even on a kept-alive connection
        if not self._host_ok():
            self._refuse_host()
            return
        if self._cross_site():
            log.warning("refused cross-site GET %s (Sec-Fetch-Site=%s)", self.path,
                        self.headers.get("Sec-Fetch-Site"))
            self._send(403, "cross-site request refused", "text/plain")
            return
        route = urllib.parse.urlsplit(self.path).path
        if not getattr(self, "_CONTENT_ONLY", False):
            if route == "/health":
                self._json(200, {"app": "ARMADA"})
                return
            if route == "/auth":
                self._send(200, local_auth.BOOTSTRAP_HTML,
                           csp="default-src 'none'; script-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
                return
        if not route.startswith("/static/") and not self._authenticated():
            return
        if route == "/api/instance":
            # Startup must be able to identify a live ARMADA server even when its
            # dashboard cannot render (for example, a damaged realm/job file).
            from . import __version__, instance
            self._json(200, {"app": "ARMADA", "version": __version__,
                            "nonce": instance.current().get('nonce'),
                            "desktop_ready": bool(instance.current().get('desktop_ready')),
                            "realm_id": RealmContext.capture(type(self).realm).realm_id})
            return
        try:
            self._bind_request()
            self._route_get()
        except RealmMismatch as e:
            if self._document_request():
                self._recovery_page(409, str(e))
            else:
                self._json(409, {"ok": False, "error": str(e), "code": "realm_mismatch"})
        except util.UnsafeSegment as e:
            if self._document_request():
                self._recovery_page(400)
            else:
                self._send(400, f"bad request: {e}", "text/plain")
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            log.debug("Browser disconnected from GET %s", route)
        except Exception:  # noqa — never crash the handler thread; log the traceback
            try:
                if self._document_request():
                    self._recovery_page(500, exception=True)
                else:
                    log.exception("GET %s failed", route)
                    self._send(500, "internal error (see server log)", "text/plain")
            except Exception:  # noqa
                log.debug('do_GET: failed; ignored', exc_info=True)

    # Declarative routing: exact paths → handler-method name; prefix paths → (prefix, method) in
    # order. Handlers for exact routes take no args; prefix handlers take the request path.
    _REALM_PAGES = ("ministers", "goals", "jobs", "memory", "skills", "artefacts", "inbox")
    _GET_EXACT = {
        "/": "_get_index", "/index.html": "_get_index", "/settings": "_get_settings",
        "/alexander": "_get_alexander",
        "/approvals": "_get_approvals", "/docs": "_get_docs", "/setup": "_get_setup", "/new/realm": "_get_new_realm", "/switch": "_get_switch",
        "/api/pick-folder": "_get_pick_folder", "/api/check-update": "_get_check_update",
        "/api/chat-stop": "_get_chat_stop", "/api/realms": "_get_realms",
        "/api/retired-agents": "_get_retired_agents", "/api/catalogue": "_get_catalogue", "/api/smart-search": "_get_smart_search", "/add-section": "_get_add_section",
        "/new/agent": "_get_new_agent", "/new/job": "_get_new_job", "/embed/thread": "_get_embed_thread",
        "/api/threads": "_get_threads", "/api/proposals-count": "_get_proposals_count",
        "/api/agent-activity": "_get_agent_activity",
        "/api/activity-monitor": "_get_activity_monitor",
        "/api/thread-turns": "_get_thread_turns", "/api/thread-rail": "_get_thread_rail",
        "/api/thread-metrics": "_get_thread_metrics",
        "/thread-window": "_get_thread_window", "/api/thread-state": "_get_thread_state",
        "/api/job-calendar": "_get_job_calendar", "/api/usage": "_get_usage",
        "/api/usage-limits": "_get_usage_limits", "/api/auth-status": "_get_auth_status",
        "/api/providers": "_get_providers",
        "/api/font-size": "_get_font_size",
        "/api/capability-connections": "_get_capability_connections",
        "/api/connector-health": "_get_connector_health",
        "/api/capabilities-content": "_get_capabilities_content",
        "/api/artefacts-content": "_get_artefacts_content",
        "/api/capability-reviews": "_get_capability_reviews",
        "/api/engine-impact": "_get_engine_impact",
        "/api/notifications": "_get_notifications", "/api/system-jobs": "_get_system_jobs",
        "/api/telegram-status": "_telegram_status", "/api/scheduler-status": "_get_scheduler_status",
        "/api/update-status": "_get_update_status",
        "/api/dry-runs": "_get_dry_runs",
        "/api/skill-content": "_get_skill_content",
        "/realm-icon": "_get_realm_icon", "/user-avatar": "_get_user_avatar",
        "/thread-file": "_get_thread_file", "/api/realm": "_get_realm", "/api/job": "_get_job_detail",
    }
    _GET_PREFIX = [
        ("/edit-section/", "_get_edit_section"), ("/section-asset/", "_section_asset"),
        ("/section-raw/", "_section_raw"), ("/section/", "_get_section"), ("/job/", "_get_job"),
        ("/agent/", "_get_agent"), ("/avatar/", "_get_avatar"), ("/static/", "_static"),
        ("/docs/", "_get_doc_page"),
    ]

    # --- welcome mode (5.3): no realm open yet --------------------------------------------------
    # Every route below assumes a realm. With none, the server answers only what the first-run
    # page needs; any other page is the welcome page, and any other API call a plain refusal
    # (never a traceback from a handler reading realm files out of "").
    welcome_note = ""
    _WELCOME_GET = {"/api/pick-folder": "_get_pick_folder", "/api/auth-status": "_get_auth_status",
                    "/api/providers": "_get_providers", "/api/font-size": "_get_font_size",
                    "/switch": "_get_switch"}
    _WELCOME_POST = {"/api/set-approot": "_set_approot", "/api/first-realm": "_first_realm",
                     "/api/save-appearance": "_save_appearance",
                     "/api/new-realm": "_new_realm", "/api/auth-login": "_auth_login",
                     "/api/provider-action": "_provider_action",
                     "/api/api-fallback": "_api_fallback_action",
                     "/api/install-claude": "_install_claude"}

    def _route_welcome_get(self, path: str):
        if path.startswith("/static/"):
            self._static(path)
        elif path in self._WELCOME_GET:
            getattr(self, self._WELCOME_GET[path])()
        elif path.startswith("/api/"):
            self._json(409, {"ok": False, "error": "no realm is open yet"})
        else:
            from .webui import welcome, layout as _layout
            self._send(200, welcome.render_welcome(_reg_load(), note=type(self).welcome_note,
                                                   dark=_layout.dark_default()))

    def _route_welcome_post(self, path: str):
        name = self._WELCOME_POST.get(path)
        if name:
            self._json(200, getattr(self, name)(self._body()))
        else:
            self._json(409, {"ok": False, "error": "no realm is open yet"})

    def _untrusted(self, path: str) -> bool:
        """Is this request for content ARMADA didn't write (5.8a)? Section pages always; a thread
        attachment only when it's a type that runs as a document (HTML, SVG, …)."""
        if path.startswith(("/section-raw/", "/section-asset/")):
            return True
        if path == "/thread-file":
            return origins.is_active(self._query().get("name", ""))
        return False

    def _route_get(self):
        path = urllib.parse.urlparse(self.path).path
        if not self.realm:
            self._route_welcome_get(path)
            return
        if self._untrusted(path):
            if origins.content_port():
                self.send_response(302)
                self.send_header("Location", origins.content_url(self.path, realm_root=self.realm))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._sandbox_this = True          # no content server: serve it here, sandboxed
        if path.lstrip("/") in self._REALM_PAGES:
            self._get_realm_page(path.lstrip("/"))
            return
        name = self._GET_EXACT.get(path)
        if name:
            getattr(self, name)()
            return
        for prefix, mname in self._GET_PREFIX:
            if path.startswith(prefix):
                getattr(self, mname)(path)
                return
        self._send(404, "not found", "text/plain")

    # --- GET handlers (one per route; wired through _GET_EXACT / _GET_PREFIX above) ---------------
    def _err_page(self, e, bare: bool = False):
        body = f"{e}" if bare else f"<h2>{brand.NAME}</h2><p>{e}</p>"
        self._send(200, f"<body style='font:15px system-ui;padding:24px'>{body}</body>")

    def _dark(self) -> bool:
        """Whether to render this page dark.

        Was `"dark" in self._query()` at a dozen call sites, which made the colour mode a property
        of the URL rather than a preference: it applied to the page Settings navigated to and was
        lost the moment you clicked anything. The ?dark=1 override stays, for embeds and for
        linking someone straight to a dark page."""
        from .webui import layout as _layout
        return ("dark" in self._query()) or _layout.dark_default()

    def do_POST(self):
        if not self._host_ok():
            self._refuse_host()
            return
        if not self._same_origin():
            log.warning("blocked cross-origin POST %s from Origin=%s", self.path, self.headers.get("Origin"))
            self._json(403, {"ok": False, "error": "cross-origin request blocked"})
            return
        if not self._authenticated():
            return
        if urllib.parse.urlsplit(self.path).path == "/auth":
            session = self.server.auth
            self.send_response(204)
            self.send_header("Set-Cookie", f"{session.cookie_name}={session.token}; HttpOnly; SameSite=Strict; Path=/")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        try:
            self._bind_request(mutation=True)
            from . import page_cache
            page_cache.invalidate()
            self._route_post()
        except RequestError as e:
            self.close_connection = True
            self._json(e.status, {"ok": False, "error": str(e)})
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            return
        except RealmMismatch as e:
            self._json(409, {"ok": False, "error": str(e), "code": "realm_mismatch"})
        except util.FileLockTimeout as e:
            self._json(423, {"ok": False, "error": str(e)})
        except util.StateError as e:
            self._json(409, {"ok": False, "error": str(e)})
        except util.UnsafeSegment as e:
            self._json(400, {"ok": False, "error": f"bad request: {e}"})
        except Exception:  # noqa — never crash the handler thread; log the traceback
            log.exception("POST %s failed", self.path)
            try:
                self._json(500, {"ok": False, "error": "internal error (see server log)"})
            except Exception:  # noqa
                log.debug('do_POST: failed; ignored', exc_info=True)
        finally:
            # This caches presentation only; every mutation still validates live state.
            # Also clear after a partial/failed write, and fence in-flight renderers.
            from . import page_cache
            page_cache.invalidate()

    # Most POSTs are uniform: take the JSON body, return a dict that's sent as JSON. Path → method.
    _POST_JSON = {
        "/api/worker": "_worker_action",
        "/api/run-controls": "_save_run_controls",
        "/api/connector-watches": "_connector_watches",
        "/api/connector-health-check": "_check_connector_health",
        "/api/command-secret": "_command_secret",
        "/api/api-fallback": "_api_fallback_action",
        "/api/repair-record": "_repair_record",
        "/api/voice-start": "_voice_start", "/api/voice-state": "_voice_state", "/api/voice-stop": "_voice_stop",
        "/api/run": "_run", "/api/chat": "_chat", "/api/save-job": "_save_job",
        "/api/dry-run": "_start_dry_run", "/api/dry-run-stop": "_stop_dry_run",
        "/api/job-proposal": "_job_proposal", "/api/save-agent": "_save_agent",
        "/api/thread-answer": "_thread_answer",
        "/api/render-md": "_render_md",
        "/api/job-enable": "_job_enable", "/api/delete-job": "_delete_job",
        "/api/upload-avatar": "_upload_avatar", "/api/upload-realm-icon": "_upload_realm_icon",
        "/api/development": "_development",
        "/api/save-realm-settings": "_save_realm_settings", "/api/set-avatar-preset": "_set_avatar_preset",
        "/api/set-all-agent-defaults": "_set_all_agent_defaults",
        "/api/remove-avatar": "_remove_avatar", "/api/save-user": "_save_user",
        "/api/user-avatar": "_user_avatar_upload", "/api/user-avatar-preset": "_user_avatar_preset",
        "/api/user-avatar-remove": "_user_avatar_remove", "/api/new-thread": "_new_thread",
        "/api/save-dashboard": "_save_dashboard", "/api/section-snapshot": "_section_snapshot",
        "/api/thread-action": "_thread_action", "/api/thread-truncate": "_thread_truncate",
        "/api/chat-steer": "_chat_steer",
        "/api/reveal": "_reveal", "/api/refresh-system": "_refresh_system_ep",
        "/api/save-appearance": "_save_appearance",
        "/api/save-capability": "_save_capability", "/api/delete-capability": "_delete_capability",
        "/api/toggle-capability": "_toggle_capability", "/api/cap-permission": "_set_cap_permission",
        "/api/cap-update": "_update_capability_version", "/api/scan-updates": "_scan_updates",
        "/api/reveal-skill": "_reveal_skill", "/api/notify-test": "_notify_test",
        "/api/save-channels": "_save_channels",
        "/api/reveal-system-memory": "_reveal_system_memory",
        "/api/telegram-token": "_telegram_token", "/api/telegram-env": "_telegram_env",
        "/api/telegram-link": "_telegram_link", "/api/telegram-forget": "_telegram_forget",
        "/api/open-file": "_open_file", "/api/delete-artefact": "_delete_artefact",
        "/api/auth-login": "_auth_login", "/api/scheduler-start": "_scheduler_start",
        "/api/provider-action": "_provider_action", "/api/alexander-settings": "_save_alexander_settings",
        "/api/update-auto": "_update_auto",
        "/api/update-cancel": "_cancel_update",
        "/api/tray-setting": "_tray_setting",
        "/api/setup-step": "_setup_step", "/api/setup-capability": "_setup_capability",
        "/api/setup-finish": "_setup_finish", "/api/setup-team": "_setup_team", "/api/setup-folder": "_setup_folder",
        "/api/alexander-addon": "_alexander_addon", "/api/alexander-history": "_alexander_history",
        "/api/open-alexander": "_open_alexander_window",
        "/api/open-thread-window": "_open_thread_window",
        "/api/thread-read": "_thread_read",
        "/api/alexander-main-action": "_alexander_main_action",
        "/api/support-preview": "_support_preview", "/api/support-send": "_support_send",
        "/api/notifications-read": "_notifications_read",
        "/api/system-job-run": "_system_job_run", "/api/system-job-toggle": "_system_job_toggle",
        "/api/inbox-unread": "_inbox_unread", "/api/inbox-delete": "_inbox_delete",
        "/api/inbox-process": "_inbox_process",
        "/api/realm-archive": "_realm_archive", "/api/realm-export": "_realm_export",
        "/api/realm-delete": "_realm_delete",
        "/api/catalogue-refresh": "_catalogue_refresh", "/api/catalogue-add": "_catalogue_add",
        "/api/catalogue-reveal": "_catalogue_reveal",
        "/api/catalogue-review": "_catalogue_review", "/api/catalogue-add-link": "_catalogue_add_link",
        "/api/capability-review-start": "_capability_review_start",
        "/api/smart-search": "_smart_search", "/api/smart-search-add": "_smart_search_add",
        "/api/smart-search-warm": "_smart_search_warm", "/api/smart-search-check": "_smart_search_check",
        "/api/agent-retire": "_agent_retire", "/api/agent-reinstate": "_agent_reinstate",
        "/api/agent-delete": "_agent_delete",
        "/api/realm-preflight": "_realm_preflight", "/api/set-workspace": "_set_workspace",
        "/api/workspace-migrate": "_workspace_migrate", "/api/set-approot": "_set_approot",
        "/api/cap-grant": "_cap_grant", "/api/cap-revoke": "_cap_revoke",
        "/api/save-access-policy": "_save_access_policy",
        "/api/preview-access-policy": "_preview_access_policy",
        "/api/refresh-tool-inventory": "_refresh_tool_inventory",
        "/api/save-tool-inventory": "_save_tool_inventory",
        "/api/capability-move": "_capability_move", "/api/capability-exclusive": "_capability_exclusive",
        "/api/codex-connector": "_codex_connector",
        "/api/connector-action": "_connector_action",
        "/api/codex-connector-status": "_codex_connector_status",
        "/api/cap-request-approve": "_cap_request_approve",
        "/api/cap-request-reject": "_cap_request_reject",
        "/api/refresh-connectors": "_refresh_connectors", "/api/new-agent": "_new_agent",
        "/api/new-job": "_new_job", "/api/new-realm": "_new_realm", "/api/adopt-release": "_adopt_release", "/api/add-section": "_add_section",
        "/api/update-section": "_update_section", "/api/delete-section": "_delete_section",
        "/api/rename-section": "_rename_section", "/api/reorder-sections": "_reorder_sections",
        "/api/add-widget-section": "_add_widget_section",
        "/api/save-covenant": "_save_covenant",
        "/api/add-memory": "_add_memory", "/api/delete-memory": "_delete_memory",
        "/api/add-goal": "_add_goal", "/api/delete-goal": "_delete_goal",
        "/api/set-goal-agents": "_set_goal_agents",
    }

    def _route_post(self):
        path = urllib.parse.urlparse(self.path).path
        if path == '/api/startup-abort':
            from . import __version__, app, updater
            import armada_bootstrap as bootstrap
            if (self._body().get('version') != __version__ or
                    not (updater.ROOT/bootstrap.HEALTH).is_file()):
                self._json(409, {'ok':False, 'error':'This is not an unacknowledged update startup.'})
                return
            self._json(200, {'ok':True})
            def close_failed_start():
                time.sleep(.2)
                if app._main_window is not None: app._quit_windows(app._main_window)
            threading.Thread(target=close_failed_start, daemon=True).start()
            return
        if not self.realm and path not in {"/restart", "/api/update-cancel"}:
            self._route_welcome_post(path)
            return
        if self.realm and path not in {"/restart", "/update", "/api/update-cancel", "/api/realm-export", "/api/realm-preflight",
                                       "/api/dryrun", "/api/render-md", "/api/new-realm", "/api/save-appearance",
                                       "/api/reveal-system-memory", "/api/provider-action"}:
            util.assert_realm_writable(Path(self.realm) / "realm.json")
        if path == "/api/chat-stream":                      # streams its own response, not JSON
            self._chat_stream(self._body())
            return
        if path == "/api/alexander-ask":                    # Alexander streams too (6.2)
            self._alexander_ask(self._body())
            return
        if path == "/update":                                # takes no body
            self._json(200, self._update_now())
            return
        if path == "/api/dryrun":                            # 400-on-error, so kept explicit
            try:
                self._json(200, {"due": scheduler.tick(self.realm, engine="mock", dry_run=True)})
            except Exception as e:  # noqa
                swallowed(log, '_route_post: failed; reported to the caller')
                self._json(400, {"error": str(e)})
            return
        if path == "/restart":                               # reply first, then re-exec off-thread
            from . import updater
            if updater.installed() and updater.pending_work():
                self._json(409, {'ok': False, 'error': 'Finish current work and close older ARMADA windows before restarting.'})
                return
            self._json(200, {"ok": True, "msg": "restarting"})
            threading.Thread(target=self._restart, daemon=True).start()
            return
        name = self._POST_JSON.get(path)
        if name:
            out = getattr(self, name)(self._body())
            # A handler returning None has already written its own response — /api/speak sends WAV
            # bytes, not JSON. Anything else is a dict for the usual envelope.
            if out is None:
                return
            self._json(200, out)
            return
        self._send(404, "not found", "text/plain")

    _CT = {".css": "text/css", ".ttf": "font/ttf", ".png": "image/png", ".svg": "image/svg+xml",
           ".js": "text/javascript", ".woff2": "font/woff2", ".gif": "image/gif", ".jpg": "image/jpeg",
           ".jpeg": "image/jpeg", ".webp": "image/webp", ".json": "application/json",
           ".ico": "image/x-icon", ".webmanifest": "application/manifest+json", ".woff": "font/woff",
           ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8"}

    def _static(self, path: str):
        # Decode once, reject ambiguous Windows names, then check the resolved target. Joining a
        # drive-qualified path discards the base on Windows; replacing '..' never confined it.
        rel = urllib.parse.unquote(path[len("/static/"):])
        parts = rel.split("/")
        if (not rel or any(c in rel for c in ("\\", ":", "\x00"))
                or any(p in ("", ".", "..") or p.endswith((".", " ")) for p in parts)):
            self._send(400, "bad asset path", "text/plain")
            return
        try:
            base = STATIC_ROOT.resolve(strict=True)
            f = (base / rel).resolve(strict=True)
            valid = f.is_relative_to(base) and f.is_file()
        except (OSError, ValueError, RuntimeError):
            valid = False
        if not valid:
            self._send(404, "not found", "text/plain")
            return
        ct = self._CT.get(f.suffix.lower(), "application/octet-stream")
        # Cache static assets so navigating between pages doesn't re-download CSS/JS/fonts (which
        # flashed the fallback font and jumped the layout on every page change). The ?v= buster on
        # CSS/JS links forces a refetch when a file changes on Update & Restart.
        self._send(200, f.read_bytes(), ct, cache="public, max-age=604800")

    def _git_check(self) -> dict:
        """Fetch and report whether the local checkout is behind its upstream."""
        try:
            subprocess.run(["git", "-C", str(REPO), "fetch", "--quiet"],
                           stdin=subprocess.DEVNULL, **process_options(), capture_output=True, text=True, timeout=60)
            up = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--abbrev-ref", "@{u}"],
                                stdin=subprocess.DEVNULL, **process_options(), capture_output=True, text=True, timeout=15)
            if up.returncode != 0:
                return {"ok": True, "newer": False, "error": "no upstream configured"}
            cnt = subprocess.run(["git", "-C", str(REPO), "rev-list", "--count", "HEAD..@{u}"],
                                 stdin=subprocess.DEVNULL, **process_options(), capture_output=True, text=True, timeout=15)
            behind = int((cnt.stdout or "0").strip() or "0")
            latest = ""
            desc = subprocess.run(["git", "-C", str(REPO), "describe", "--tags", "--abbrev=0", "@{u}"],
                                  stdin=subprocess.DEVNULL, **process_options(), capture_output=True, text=True, timeout=15)
            if desc.returncode == 0:
                latest = desc.stdout.strip().lstrip("v")
            return {"ok": True, "newer": behind > 0, "behind": behind, "latest": latest}
        except Exception as e:  # noqa
            log.debug('_git_check: failed; error returned to the caller', exc_info=True)
            return {"ok": True, "newer": False, "error": str(e)[:200]}

    def _update_now(self) -> dict:
        """Update & Restart / Restart to update. An installed copy puts the checked, staged release in
        place (5.4) — or asks the scheduler to, when it's running — and the page restarts after; a
        development checkout pulls from git as it always has."""
        from . import updater
        if updater.installed():
            return updater.request_apply()
        return self._git_pull()

    def _get_update_status(self):
        from . import updater
        self._json(200, updater.status())

    def _cancel_update(self, body):
        from . import updater, schedsvc
        result = updater.cancel_apply()
        if result.get('ok') and self.realm:
            threading.Thread(target=lambda: schedsvc.ensure_running(self.realm), daemon=True).start()
        return result

    def _update_auto(self, body: dict) -> dict:
        from . import updater
        return updater.set_auto(bool(body.get("on")))

    def _tray_setting(self, body: dict) -> dict:
        from . import appconfig
        appconfig.save({"keep_in_tray": bool(body.get("on"))})
        return {"ok": True}

    def _git_pull(self) -> dict:
        try:
            r = subprocess.run(["git", "-C", str(REPO), "pull", "--ff-only"],
                               stdin=subprocess.DEVNULL, **process_options(), capture_output=True, text=True, timeout=90)
            return {"ok": r.returncode == 0, "out": (r.stdout + r.stderr).strip()[:1500] or "up to date"}
        except Exception as e:  # noqa
            log.debug('_git_pull: failed; error returned to the caller', exc_info=True)
            return {"ok": False, "out": f"no git remote / {e}"}

    def _restart(self):
        from . import updater
        monitored = (updater.installed() and updater.MARKER.is_file() and
                     updater.apply_requested() and _launch_mode() == 'app')
        plan = None
        with _RESTART_LOCK:
            if RESTARTING.is_set():
                return
            if monitored:
                from . import restart, schedsvc, setupflow
                with updater.admission_lock():
                    if not updater.apply_requested() or updater.pending_work() or updater.scheduler_running():
                        return
                    try:
                        required = bool(self.realm and schedsvc.autostart_enabled() and
                                        str(Path(self.realm).resolve()) in schedsvc.eligible_realms(self.realm))
                        plan = restart.begin(updater.ROOT, self.realm, self.server.server_address[1],
                                             updater.staged_version() or updater.code_on_disk(), required)
                    except Exception as exc:
                        log.exception('Could not prepare monitored restart; keeping ARMADA open')
                        state = restart.state()
                        util.write_json_atomic(util.data_dir() / 'restart-status.json',
                                               {**state, 'phase': 'error', 'message': str(exc)})
                        return
            RESTARTING.set()
        time.sleep(0.4)
        from . import app
        if _launch_mode() == 'app' and app._main_window is not None:
            # Do not exit/exec from this HTTP thread while WinForms/WebView2 are
            # alive. app.run invokes this continuation after its UI loop and tray
            # have closed. In particular, close-to-tray must not cancel restart.
            if plan is None:
                app.save_before_close()
            app.restart_desktop(lambda: Handler._finish_restart(self, plan))
            return
        Handler._finish_restart(self, plan)

    def _finish_restart(self, plan):
        """Release listeners and replace only a headless or fully closed desktop."""
        # Tell the main thread first: closing the socket below makes its serve_forever() raise, and
        # a main thread that then returns ends the process — racing the execv on this thread. That
        # race is why a restart occasionally never came back, with nothing logged (v0.99.51).
        RESTARTING.set()
        if _content_httpd is not None:           # hand the content port (5.8a) over too
            try:
                _content_httpd.socket.close()
            except Exception:  # noqa
                log.debug('_restart: content socket close failed; ignored', exc_info=True)
        # Hand the port over cleanly. os.execv replaces this process, but the launcher chain means
        # the listening socket can outlive the swap for a moment — long enough for the *new* image
        # to see a live server on 8756 and refuse to start as a duplicate of itself. Closing it
        # here makes the handover explicit rather than a race.
        try:
            self.server.socket.close()
        except Exception:  # noqa — best-effort; the exec below tears it down regardless
            log.debug('_restart: failed; ignored', exc_info=True)
        os.chdir(REPO)
        from .updater import launch_arguments
        argv = [sys.executable, *launch_arguments(_launch_mode(), self.realm,
                "--port", str(self.server.server_address[1]))]
        # Under pythonw nothing sees stderr, so a restart that fails to come back used to leave no
        # trace at all (seen once, 2026-09-24). Say what's about to run; the new process's own
        # start-up failures are logged by cli.
        log.info("restart: re-executing %s", argv)
        if plan is not None:
            # Return normally through the GUI/CLI and installation lease cleanup.
            # The acknowledged supervisor waits for process exit before launch.
            return
        try:
            from .desktop_launch import replace_process
            replace_process(sys.executable, argv)
        except OSError:
            log.exception("restart: re-exec failed; this process is exiting without a server")
            RESTARTING.clear()
            raise

    def log_message(self, *a):  # quiet
        pass


def _say(msg: str) -> None:
    """print() that survives having no console.

    Under pythonw.exe (how ARMADA.vbs starts the app) there is no stdout at all — sys.stdout is
    None — so a bare print() raises AttributeError. serve() runs on a daemon thread of the app
    process, so that exception killed the thread *after* the socket was bound but *before*
    serve_forever(): the app logged "serving on :8756", then nothing ever listened, and the window
    timed out waiting for a server that had already died. Console chatter must never be load-bearing.
    """
    try:
        if sys.stdout is not None:
            print(msg)
    except Exception:  # noqa — a broken/closed stream must not take the server down
        log.debug('_say: failed; ignored', exc_info=True)


def _launch_mode() -> str:
    """How this process was started: 'app' (native window) or 'serve' (headless).

    Update & Restart re-execs us, and it must come back the same way it went in. When `armada app`
    is running, serve.serve() is on a background thread of the app process — so re-execing a bare
    'serve' would silently swap the user's window for a headless server (the window just disappears
    and never returns). A headless owner can open its desktop later, so prefer its runtime role;
    argv is the fallback for older entry points and tests.
    """
    from . import instance
    role = instance.owned_role()
    if role in ('app', 'serve'):
        return role
    for a in sys.argv[1:]:
        if a in ("app", "serve"):
            return a
    return "serve"


def _init_logging(realm: str) -> None:
    """Log to stderr and to ~/.armada/logs/armada.log (outside the versioned realm) so swallowed
    handler errors are visible during daily use and the stress test."""
    util.init_logging("armada.log")


class _Server(BoundedHTTPServer):
    """The cockpit's HTTP server.

    Windows SO_REUSEADDR allows two live listeners to bind the same address. Use
    exclusive binding there; POSIX retains address reuse for restart handover.
    The account-wide instance lock also prevents launches on different ports.
    """

    def __init__(self, address, handler, *, session=None):
        if os.name == 'nt':
            self.allow_reuse_address = False
        super().__init__(address, handler)
        self._owns_auth = session is None
        try:
            self.auth = session or local_auth.Session(self.server_port)
        except Exception:
            super().server_close()
            raise

    def server_bind(self):
        if os.name == 'nt':
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def server_close(self):
        from .voice import close_all
        close_all()
        super().server_close()
        if getattr(self, "_owns_auth", False) and hasattr(self, "auth"):
            self.auth.close()


def port_owner(port: int = 8756) -> bool:
    """True if something is already listening on the loopback port."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.35)
        return s.connect_ex(("127.0.0.1", port)) == 0


class ContentHandler(Handler):
    """The content-only server (5.8a): the untrusted pages and nothing else — no API, no POST.

    Each content URL identifies its realm independently of the app's current selection.
    It reuses file handlers with a captured request context. A different port is a different origin:
    what runs here can't read the app, and the app refuses its POSTs and its cross-site GETs.
    """
    _REFUSE_CROSS_SITE = False     # the app's own frames load it from :8756 — "same-site" by design
    _CONTENT_ONLY = True

    def _route_get(self):
        path = urllib.parse.urlparse(self.path).path
        if not self.realm:
            self._send(404, "no realm open", "text/plain")
            return
        if path == "/thread-file":
            self._get_thread_file()
            return
        for prefix, mname in (("/section-raw/", "_section_raw"), ("/section-asset/", "_section_asset")):
            if path.startswith(prefix):
                getattr(self, mname)(path)
                return
        self._send(404, "not found", "text/plain")

    def do_POST(self):
        self._send(403, "this server serves content only", "text/plain")


def _content_loop(httpd) -> None:
    try:
        httpd.serve_forever()
    except OSError:
        if not RESTARTING.is_set():              # a restart closes this socket on purpose
            swallowed(log, "content server stopped")


def start_content_server(port: int, *, session=None) -> int | None:
    """Bind the content server on `port` (the app's port + 1), or any free port if that one is still
    held — Update & Restart hands ports over, and for a moment the old process may keep it. Returns
    the port bound, or None if nothing could be (the app then sandboxes that content itself)."""
    deadline = time.monotonic() + 3.0
    for want in (port, 0):
        while True:
            try:
                httpd = _Server(("127.0.0.1", want), ContentHandler, session=session)
                break
            except OSError:
                if want == 0 or time.monotonic() > deadline:
                    httpd = None
                    break
                time.sleep(0.25)
        if httpd is not None:
            got = httpd.server_address[1]
            global _content_httpd
            _content_httpd = httpd
            threading.Thread(target=_content_loop, args=(httpd,), name="armada-content", daemon=True).start()
            origins.set_content_port(got)
            log.info("content server on :%s (untrusted pages, no API)", got)
            return got
    log.error("content server could not bind; untrusted pages will be sandboxed on the app's port")
    origins.set_content_port(None)
    return None


def _serve_until_done(httpd) -> None:
    """serve_forever(), except that a restart in progress is not a failure and not an exit: the
    socket was closed on purpose, and this thread waits for the re-exec to replace the process."""
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        _say("\nstopped.")
        return
    except OSError:
        if not RESTARTING.is_set():
            raise
    if RESTARTING.is_set():
        # os.execv on the restart thread replaces this process; wait for it rather than exiting
        # first. If it hasn't happened in a minute, something is wrong: exit and say so.
        for _ in range(600):
            time.sleep(0.1)
            if not RESTARTING.is_set():          # the re-exec failed and said so
                break
        log.error("restart: still here a minute after re-exec was requested; exiting")


def serve(realm: str, port: int = 8756):
    started = time.monotonic()
    Handler.realm = realm
    _init_logging(realm)
    deadline = time.monotonic() + 4.0
    while port_owner(port):
        if time.monotonic() > deadline:
            raise OSError(f"port {port} is already serving — ARMADA may already be running")
        time.sleep(0.25)
    if realm:
        from . import realmformat
        realmformat.ensure(realm)
        _reg_ensure(realm, reader.name(realm))
        from . import memory
        memory.refresh_startup(realm)
        try:
            from . import sysjobs
            if not os.environ.get("ARMADA_NO_MODEL_SYNC") and sysjobs.due(realm, "model-catalog"):
                threading.Thread(target=lambda: sysjobs.run_one(realm, "model-catalog"), daemon=True).start()
        except Exception:
            swallowed(log, 'serve: model refresh unavailable')
    # Bind before publishing a credential: a losing startup cannot replace a live server's token.
    httpd = _Server(("127.0.0.1", port), Handler)
    log.info('Startup phase=server-bound elapsed_ms=%d', (time.monotonic()-started)*1000)
    from . import instance, updater
    instance.publish_port(httpd.server_port)
    update_stop = threading.Event()
    from . import job_tools
    threading.Thread(target=job_tools.monitor, args=(realm, update_stop),
                     name="job-tools-lint", daemon=True).start()
    def update_watch():
        while not update_stop.wait(1):
            try:
                if updater.installed() and updater.apply_requested():
                    if updater.progress()['phase'] == 'restarting':
                        updater._restart_window(httpd.server_port)
            except Exception:
                log.exception('Could not coordinate the pending update')
    threading.Thread(target=update_watch, daemon=True).start()
    content = None
    try:
        if start_content_server(httpd.server_port + 1, session=httpd.auth) is not None:
            content = _content_httpd
        log.info("ARMADA serving on :%s", httpd.server_port)
        _say(f"ARMADA app → http://127.0.0.1:{httpd.server_port}")
        _say(f"Open the private browser launch file: {httpd.auth.launch_file}")
        instance.server_ready()
        _serve_until_done(httpd)
    finally:
        update_stop.set()
        if content is not None:
            content.shutdown()
            content.server_close()
        httpd.server_close()
