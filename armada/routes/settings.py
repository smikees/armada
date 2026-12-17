"""Settings, the signed-in user, notification channels (incl. Telegram), auth, and system
jobs.

Split out of serve.py (Phase 2, 2.3) — a pure move, no behaviour change; the route table
stays in serve.py, only the handler bodies moved.
"""
from __future__ import annotations
import http.server, io, json, logging, os, subprocess, sys, threading, time, urllib.parse, contextlib
from pathlib import Path
from uuid import uuid4
from .. import activerealm, reader, render, scheduler, util, brand
from ..util import safe_seg
from . import _shared
from ..realm_registry import load as _reg_load
from ..util import swallowed

log = logging.getLogger("armada.serve")
# Survives page navigation and realm switches; a restarted app gets a fresh notice session.
_APP_SESSION_ID = uuid4().hex


class SettingsRoutes:
    def _development(self, body):
        from .. import development
        try:
            if self.headers.get('X-Armada-Companion'):
                raise ValueError('Open Settings in the main window.')
            return {'ok': True, **development.change(self.realm, body)}
        except (KeyError, TypeError, ValueError, OSError, util.StateError) as exc:
            return {'ok': False, 'error': str(exc)}

    def _check_connector_health(self, body):
        from .. import connector_health, capabilities
        from ..connector_registry import provider_cap
        try:
            if self.headers.get('X-Armada-Companion') == 'thread':
                raise ValueError('Check connector monitoring in the main app.')
            ids = body.get('ids', [])
            catalogue = capabilities.catalogue(self.realm)['connectors']
            if not isinstance(ids, list) or not ids or any(not isinstance(cid, str) or cid not in {c['id'] for c in catalogue} for cid in ids):
                raise ValueError('Choose connectors to check.')
            for provider in ('claude', 'codex', 'gemini'):
                selected = [c['id'] for c in catalogue if c['id'] in ids and not provider_cap(c, provider).get('_unbound')]
                if selected:
                    connector_health.request(self.realm, provider, selected, not_before=time.time())
            return {'ok': True, 'detail': 'Check requested. Readings update here when it finishes; no model tokens are used.'}
        except (OSError, ValueError, TypeError) as exc:
            return {'ok': False, 'error': str(exc)}

    def _get_connector_health(self):
        from .. import connector_health
        data = connector_health.snapshot(self.realm)
        self._json(200, {'connectors': {key: {k:v for k,v in row.items() if k!='checks'}
                                      for key,row in data['connectors'].items()}})

    def _connector_watches(self, body):
        from .. import connector_health
        try:
            if self.headers.get('X-Armada-Companion') == 'thread':
                raise ValueError('Manage connector monitoring in the main app.')
            return {'ok': True, 'settings': connector_health.save(self.realm, body.get('values', {}))}
        except (OSError, ValueError, TypeError) as exc:
            return {'ok': False, 'error': str(exc)}

    def _command_secret(self, body):
        from .. import command_secrets
        try:
            if self.headers.get('X-Armada-Companion') == 'thread':
                raise ValueError('Manage command credentials in the main app Settings.')
            return {'ok': True, 'names': command_secrets.save(self.realm, body.get('name'), body.get('value'))}
        except (OSError, ValueError, TypeError) as exc:
            return {'ok': False, 'error': str(exc)}

    def _api_fallback_action(self, body):
        from .. import api_fallback
        try:
            if self.headers.get('X-Armada-Companion') == 'thread':
                raise ValueError('Configure API fallback in the main app Settings or agent settings.')
            provider = body.get('provider', 'claude')
            if provider not in api_fallback.SUPPORTED:
                raise ValueError('API usage fallback is currently available for Claude only.')
            agent = body.get('agent') or ''
            if not isinstance(agent, str):
                raise ValueError('Choose a valid agent.')
            if agent:
                safe_seg(agent, 'agent')
                if not self.realm or not (Path(self.realm)/'agents'/agent/'agent.json').is_file():
                    raise ValueError('This agent is no longer available.')
            action = body.get('action', 'status')
            api_key = body.get('api_key')
            if api_key is not None and not isinstance(api_key, str):
                raise ValueError('Enter a valid API key.')
            if action == 'save':
                state = api_fallback.save(provider, root=self.realm, agent=agent,
                    enabled=body.get('enabled'), key_source=body.get('key_source'),
                    api_key=api_key or None, remove_key=body.get('remove_key') is True,
                    **({'display_budget_usd': body['display_budget_usd']} if 'display_budget_usd' in body else {}))
                return {'ok': True, 'state': state}
            if action == 'test':
                message = api_fallback.verify(provider, root=self.realm, agent=agent,
                    api_key=api_key or None, key_source=body.get('key_source'))
                return {'ok': True, 'message': message}
            if action != 'status':
                raise ValueError('Unknown API fallback action.')
            return {'ok': True, 'state': api_fallback.settings(provider, self.realm, agent)}
        except (ValueError, OSError) as exc:
            return {'ok': False, 'error': str(exc)}

    def _worker_action(self, body):
        from .. import worker, realm_registry, execution_admission
        try:
            action = body.get('action', 'status')
            if action == 'setup':
                if any(row.get('state') == 'running' for row in execution_admission.snapshot()):
                    raise ValueError('Let active agent runs finish before setting up the worker.')
                folders = body.get('folders')
                if folders is None:
                    folders = [record['path'] for record in realm_registry.load()]
                if not isinstance(folders, list) or any(not isinstance(p, str) for p in folders):
                    raise ValueError('Worker folders must be a list of absolute folder paths.')
                return {'ok':True, **worker.setup(folders)}
            if action == 'verify':
                return {'ok':True, 'proof':worker.verify(), **worker.status()}
            if action != 'status':
                raise ValueError('Unknown worker action.')
            return {'ok':True, **worker.status()}
        except (ValueError, OSError) as exc:
            return {'ok':False, 'error':str(exc)}

    def _save_run_controls(self, body):
        from .. import run_policy, provider_keys
        try:
            global_provider = body.get('global_provider') is True
            agent = str(body.get('agent') or '')
            if agent:
                safe_seg(agent, 'agent')
            values = body.get('values', {})
            if not isinstance(values, dict):
                raise ValueError('Run controls must be an object.')
            run_policy.save(self.realm, values, agent=agent, global_provider=global_provider)
            if 'api_key' in body:
                if not global_provider:
                    raise ValueError('API keys belong in App Settings.')
                provider_keys.save('claude', body['api_key'])
            return {'ok':True}
        except (ValueError, OSError) as exc:
            return {'ok':False, 'error':str(exc)}

    def _reveal_system_memory(self, _body):
        from .. import system_memory
        try:
            return self._reveal({'path': str(system_memory.load().path)})
        except (ValueError, OSError) as exc:
            return {'ok': False, 'error': str(exc)}

    def _get_font_size(self):
        from .. import fonts
        self._json(200, {'font_size':fonts.reference_size(), 'font_size_default':fonts.default_size()})

    def _get_providers(self):
        from .. import providers, models
        from ..app import webview2_version
        from ..alexander import config as alex_config
        states = providers.statuses(force=self._query().get("force") == "1")
        if states["codex"].get("connected"):
            from .. import codex_usage
            states["codex"]["plan"] = codex_usage.cached_plan()
        root = self.realm or ""
        if root:
            options = models.options(root)
        else:
            from ..engine.codex import cached_models
            options = ([(m["id"], m["label"]) for m in models._SEED] if states["claude"]["connected"] else [])
            if states["codex"]["connected"]:
                options += [(m["slug"], "OpenAI · " + (m.get("display_name") or m["slug"])) for m in cached_models()]
                options += [("codex:default", "OpenAI · Codex default model")]
            if states["gemini"]["connected"]:
                from ..engine.gemini import model_options
                options += model_options()
        self._json(200, {"providers": states, "models": options,
                        "runtime": {"python": sys.version.split()[0],
                                    "python_available": Path(sys.executable).is_file(),
                                    "bundled": (Path(sys.executable).parent.parent / 'installed.json').is_file(),
                                    "webview2": webview2_version()},
                        "efforts": {m: alex_config.efforts(m) for m, _ in options},
                        "automatic_efforts": alex_config.efforts("auto")})

    def _provider_action(self, body):
        from .. import providers
        try:
            action = body.get("action")
            provider = body.get("provider")
            providers._check(provider)
            if action == "install":
                from .. import provider_install, provider_login
                provider_login.cancel(provider)
                return provider_install.start(provider)
            if action in ("cancel-login", "open-login"):
                from .. import provider_login
                return (provider_login.cancel(provider) if action == "cancel-login"
                        else provider_login.open_page(provider))
            if action == "disconnect":
                return providers.disconnect(provider)
            if action == "set-enabled":
                return providers.set_enabled(provider, body.get("enabled"))
            if action in ("connect", "reconnect"):
                return providers.connect(provider)
            return {"ok": False, "error": "Unknown connection action"}
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}

    def _save_alexander_settings(self, body):
        from ..alexander import config
        try:
            return config.save(self.realm, str(body.get("model", "auto")), str(body.get("effort", "auto")),
                               body.get("verbosity"))
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}

    def _get_settings(self):
        from .. import webui
        ok, detail = False, "Checking sign-in…"
        self._send(200, webui.render_settings(reader.read(self.realm), self.realm, ok, detail, _reg_load(),
                                              dark=self._dark()))

    def _get_alexander(self):
        from ..webui.alexander_window import render
        self._send(200, render(self.realm))

    def _open_alexander_window(self, body: dict) -> dict:
        from .. import app
        return {"ok": app.open_alexander(body)}

    def _alexander_main_action(self, body: dict) -> dict:
        from .. import app
        return {"ok": app.show_main(href=str(body.get("href") or ""),
                                    report=str(body.get("report") or ""))}

    def _get_approvals(self):
        from .. import webui
        self._send(200, webui.render_approvals(reader.read(self.realm), self.realm, dark=self._dark()))

    def _get_docs(self):
        from .. import webui
        self._send(200, webui.render_docs(reader.read(self.realm), self.realm, dark=self._dark()))

    def _get_doc_page(self, path: str):
        from .. import webui
        slug = path[len("/docs/"):].strip("/")
        self._send(200, webui.render_docs(reader.read(self.realm), self.realm, dark=self._dark(), slug=slug))

    def _get_user_avatar(self):
        from .. import webui
        f = webui._user_avatar_file(self.realm)
        if f and f.is_file():
            self._send_user_image(f)
        else:
            self._send(404, "no user avatar", "text/plain")

    def _save_user(self, body: dict) -> dict:
        rj = Path(self.realm) / "realm.json"
        if not rj.exists():
            return {"ok": False, "error": "no realm.json"}
        try:
            with util.file_lock(rj):
                cfg = json.loads(rj.read_text(encoding="utf-8-sig"))
                user = dict(cfg.get("user") or {})
                # Timezone is no longer here: it belongs to the realm (the scheduler runs jobs
                # against it), so it's edited in Realm settings and lives at the top level.
                for k in ("name", "gender", "birthdate"):
                    if k in body:
                        user[k] = (body.get(k) or "").strip()
                if "about" in body:                       # free text, every agent reads it
                    user["about"] = (body.get("about") or "").strip()[:4000]
                user.pop("timezone", None)
                cfg["user"] = user
                # keep the top-level owner in sync (used by the Hand gate)
                if user.get("name"):
                    cfg["owner"] = user["name"]
                util.write_json_atomic(rj, cfg)
            # realm.json/user is the source of truth for owner facts; regenerate the (read-only)
            # System memory so every agent sees the new values.
            self._refresh_system("user-settings")
            return {"ok": True}
        except Exception as e:  # noqa
            swallowed(log, '_save_user: failed; error returned to the caller')
            return {"ok": False, "error": str(e)}

    def _user_avatar_upload(self, body: dict) -> dict:
        try:
            d = Path(self.realm) / "user"
            d.mkdir(parents=True, exist_ok=True)
            return self._write_data_image(d / "avatar", body.get("data", ""))
        except Exception as e:  # noqa
            swallowed(log, '_user_avatar_upload: failed; error returned to the caller')
            return {"ok": False, "error": str(e)}

    def _user_avatar_preset(self, body: dict) -> dict:
        import shutil
        preset = str(body.get("preset", ""))
        src = Path(__file__).resolve().parent / "webui" / "static" / "avatars" / f"{preset}.png"
        if ".." in preset or not src.is_file():
            return {"ok": False, "error": "unknown preset"}
        try:
            d = Path(self.realm) / "user"
            d.mkdir(parents=True, exist_ok=True)
            for old in d.glob("avatar.*"):
                old.unlink()
            shutil.copyfile(src, d / "avatar.png")
            return {"ok": True}
        except Exception as e:  # noqa
            swallowed(log, '_user_avatar_preset: failed; error returned to the caller')
            return {"ok": False, "error": str(e)}

    def _user_avatar_remove(self, body: dict) -> dict:
        try:
            d = Path(self.realm) / "user"
            if d.is_dir():
                for old in d.glob("avatar.*"):
                    old.unlink()
            return {"ok": True}
        except Exception as e:  # noqa
            swallowed(log, '_user_avatar_remove: failed; error returned to the caller')
            return {"ok": False, "error": str(e)}

    def _get_system_jobs(self):
        from .. import sysjobs
        self._json(200, {"jobs": sysjobs.status(self.realm)})

    def _system_job_run(self, body: dict) -> dict:
        """Run a system job on demand. `manual` so it runs even when switched off — pressing the
        button is an explicit request, not a schedule."""
        from .. import sysjobs
        return sysjobs.run_one(self.realm, str(body.get("id", "")), manual=True)

    def _system_job_toggle(self, body: dict) -> dict:
        from .. import sysjobs
        return sysjobs.set_enabled(self.realm, str(body.get("id", "")), bool(body.get("on", True)))

    def _get_notifications(self):
        from .. import notify as _n
        items = _n.feed(self.realm, limit=50)
        from ..request_context import navigation_url
        items = [{**item, "href": navigation_url(item.get("href", ""), self.realm)} for item in items]
        self._json(200, {"items": items, "unread": _n.unread_count(self.realm, items),
                         "last_read": _n.last_read(self.realm)})

    def _notifications_read(self, body: dict) -> dict:
        from .. import notify as _n
        return _n.mark_read(self.realm)

    def _get_auth_status(self):
        from .. import auth, providers
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        provider = (q.get("provider") or ["claude"])[0]
        if provider not in providers.NAMES:
            self._json(400, {"ok": False, "error": "Unknown provider"})
            return
        st = providers.status(provider, force=(q.get("force") or [""])[0] == "1")
        if provider != "claude":
            self._json(200, st)
            return
        st["app_session"] = _APP_SESSION_ID
        st["notice_enabled"] = st["enabled"] and not any(p in providers.connected() for p in ("codex", "gemini"))
        from ..alexander import MIN_CLAUDE_CODE
        st["min_version"] = MIN_CLAUDE_CODE          # what Alexander's model needs (setup wizard)
        st["version_ok"] = auth.version_ok(st.get("version") or "", MIN_CLAUDE_CODE)
        self._json(200, st)

    def _auth_login(self, body: dict) -> dict:
        """Start Claude Code's own sign-in in its own window. ARMADA never handles the credential:
        the owner completes the flow in their browser and Claude Code stores the result itself."""
        return self._provider_action({"provider": body.get("provider", "claude"), "action": "connect"})

    # --- Alexander (6.2/6.3/6.6; alexander/support.py) -----------------------------------------

    def _alexander_ask(self, body: dict):
        """One support turn, as Server-Sent Events: 'status' while he thinks, 'text' as he writes,
        then 'done' with the reply taken apart into prose and cards."""
        from ..alexander import support as alex
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def emit(obj):
            try:
                self.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8"))
                self.wfile.flush()
            except OSError:
                log.debug('alexander emit: client gone; the turn carries on', exc_info=True)

        def on_event(ev):
            k = ev.get("kind")
            if k == "thinking":
                emit({"kind": "status", "text": "thinking"})
            elif k == "text":
                emit({"kind": "text", "text": ev.get("text", "")})
        item = body.get("item") if isinstance(body.get("item"), dict) else None
        try:
            r = alex.ask(self.realm, str(body.get("id") or ""), str(body.get("message") or ""),
                         page=str(body.get("page") or "")[:300], item=item, on_event=on_event)
        except Exception as e:  # noqa — whatever went wrong, the drawer must hear about it
            swallowed(log, '_alexander_ask: failed; reported to the caller')
            r = {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
        if r.get("ok"):
            from ..webui._base import _md
            r["html"] = _md(r.get("text") or "")
        emit({"kind": "done", **r})
        self.close_connection = True

    def _alexander_history(self, body: dict) -> dict:
        from ..alexander import support as alex
        from ..webui._base import _md
        cid = str(body.get("id") or "")
        msgs = [{**m, "html": _md(m.get("text") or "")} for m in alex.history(cid)]
        return {"ok": True, "id": cid, "messages": msgs}

    def _alexander_addon(self, body: dict) -> dict:
        from ..alexander import support as alex
        scope = "app" if body.get("scope") == "app" else "realm"
        return alex.install_addon(self.realm, body.get("manifest") or {}, scope)

    def _support_preview(self, body: dict) -> dict:
        """Report an issue (5.6), step 1: build the report and show it. Nothing is sent here."""
        from .. import support
        if not str(body.get("message") or "").strip():
            return {"ok": False, "error": "Say what happened first — a sentence is enough."}
        return support.preview(self.realm, message=body.get("message"), page=body.get("page"),
                               title=body.get("title"), email=body.get("email"),
                               include_logs=bool(body.get("include_logs", True)))

    def _support_send(self, body: dict) -> dict:
        """Step 2: send exactly what was previewed (by its token)."""
        from .. import support
        return support.send(str(body.get("token") or ""))

    def _get_scheduler_status(self):
        from .. import schedsvc
        self._json(200, schedsvc.status(self.realm))

    def _scheduler_start(self, body: dict) -> dict:
        """The bar's Start button. Starts the one scheduler process (which ticks every realm), not a
        per-realm one — see schedsvc."""
        from .. import schedsvc
        if schedsvc.status(self.realm)["running"]:
            return {"ok": True, "already": True}
        return schedsvc.retry_start()

    def _notify_test(self, body: dict) -> dict:
        """Send a sample notification down ONE channel, so 'does this actually reach me?' can be
        answered per destination. Bypasses the per-event grid on purpose — it's a delivery test."""
        from .. import notify as _n
        ch = str(body.get("channel") or "desktop")
        if ch not in _n.CHANNELS:
            return {"ok": False, "error": "Unknown channel."}
        if not _n.channel_enabled(ch):
            return {"ok": False, "error": f"{_n.CHANNELS[ch]} notifications are switched off in App settings."}
        title, msg = f"{brand.NAME} notifications are on", "This is what a notification looks like."
        if ch == "inapp":
            item = _n.record(self.realm, "test", title, msg, "/settings")
            return ({"ok": True, "detail": "added to the bell"} if item
                    else {"ok": False, "error": "Could not write to the notification feed."})
        # Off-realm channels are named for the realm, exactly as a real notification would be —
        # a delivery test that doesn't look like the thing it's testing isn't much of a test.
        if ch == "desktop":
            if os.name != "nt":
                return {"ok": False, "error": "Desktop notifications are Windows-only for now."}
            ok = _n.toast(title, msg, realm_root=self.realm)
            return {"ok": True, "detail": "sent to your desktop"} if ok else {
                "ok": False, "error": "Could not send the notification."}
        if ch == "telegram":
            from .. import telegram as _tg
            if not _tg.ready():
                return {"ok": False, "error": "Telegram isn't connected — set it up in App settings."}
            return ({"ok": True, "detail": "sent to Telegram"}
                    if _tg.send(f"{_n._titled(self.realm, title)}\n\n{msg}")
                    else {"ok": False, "error": "Telegram didn't accept the message."})
        return {"ok": False, "error": "Unknown channel."}

    # ---- Telegram setup ------------------------------------------------------------------------

    def _telegram_status(self):
        """GET handler: writes its own response (POST handlers return a dict; these don't)."""
        from .. import telegram as _tg
        s = _tg.status()
        s.pop("chat_id", None)          # not a secret, but no reason to echo it into a page
        self._json(200, {"ok": True, **s})

    def _telegram_token(self, body: dict) -> dict:
        from .. import telegram as _tg
        return _tg.save_token(str(body.get("token", "")))

    def _telegram_env(self, body: dict) -> dict:
        from .. import telegram as _tg
        return _tg.save_env_file(str(body.get("path", "")))

    def _telegram_link(self, body: dict) -> dict:
        from .. import telegram as _tg
        r = _tg.link_chat()
        if r.get("ok"):
            # Connecting is the whole point of switching the channel on, so do it rather than
            # leaving a connected integration that silently sends nothing.
            try:
                from .. import appconfig, notify as _n
                appconfig.save({"notify_telegram": True})
                _tg.register_commands(self.realm)
                _tg.send("ARMADA is connected. Send /agents to see who's here.")
                _ = _n
            except Exception:  # noqa
                swallowed(log, '_telegram_link: failed; ignored')
        return r

    def _telegram_forget(self, body: dict) -> dict:
        from .. import telegram as _tg, appconfig
        _tg.save_token("")
        _tg.save_env_file("")
        try:
            p = _tg._store_path()
            if p.exists():
                p.unlink()
        except OSError:
            pass
        appconfig.save({"notify_telegram": False})
        return {"ok": True}

    def _save_channels(self, body: dict) -> dict:
        """Persist the per-machine notification channel switches (~/.armada/config.json)."""
        from .. import appconfig, notify as _n
        try:
            upd = {}
            for c in _n.CHANNELS:
                key = f"notify_{c}"
                if key in body:
                    upd[key] = bool(body[key])
            appconfig.save(upd)
            return {"ok": True, "channels": _n.channels_enabled()}
        except Exception as e:  # noqa
            swallowed(log, '_save_channels: failed; error returned to the caller')
            return {"ok": False, "error": str(e)}

    def _save_appearance(self, body: dict) -> dict:
        """Persist the per-app visual theme or colour mode (~/.armada/config.json).

        The mode used to live only in localStorage, written and never read — so it applied to the
        one page Settings navigated to and was lost on the next click. It belongs here, next to the
        theme: both are properties of this machine."""
        from .. import appconfig, vtheme
        from ..webui import layout as _layout
        if 'startup_sound' in body:
            if type(body['startup_sound']) is not bool:
                return {"ok": False, "error": "Startup sound must be on or off."}
            appconfig.save({'startup_sound': body['startup_sound']})
            return {"ok": True}
        if 'font_size' in body:
            from .. import fonts
            return fonts.save_size(body['font_size'], default=body.get('font_size_default'))
        if body.get("font_role"):                  # Appearance → Fonts (temporary, v0.99.62)
            from .. import fonts
            return fonts.save(str(body.get("font_role")), str(body.get("font") or ""))
        mode = str(body.get("mode") or "").strip().lower()
        if mode:
            if mode not in _layout.APPEARANCE_MODES:
                return {"ok": False, "error": "unknown colour mode"}
            appconfig.save({"appearance": mode})
            return {"ok": True, "mode": mode}
        theme = str(body.get("theme") or "").strip()
        if theme not in vtheme.THEMES:
            return {"ok": False, "error": "unknown theme"}
        try:
            appconfig.save(vtheme.preferences(theme))
            return {"ok": True}
        except Exception as e:  # noqa
            swallowed(log, '_save_appearance: failed; error returned to the caller')
            return {"ok": False, "error": str(e)}
