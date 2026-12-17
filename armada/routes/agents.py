"""Agents, their threads and chat.

new/save/retire/reinstate/delete an agent, avatar management, thread listing/turns/rail/
truncate/new-thread/autoname, chat + chat-stream + chat-stop, run, reveal, job proposals.

Split out of serve.py (Phase 2, 2.3) — a pure move, no behaviour change; the route table
stays in serve.py, only the handler bodies moved.
"""
from __future__ import annotations
import http.server, io, json, logging, os, subprocess, sys, threading, time, urllib.parse, contextlib
from pathlib import Path
from .. import activerealm, reader, render, scheduler, util, brand
from ..util import safe_seg
from . import _shared
from ._shared import _derive_title, _llm_title
from ..util import swallowed

log = logging.getLogger("armada.serve")


class AgentRoutes:
    def _thread_answer(self,body):
        from .. import questions
        try:
            row=questions.answer(self.realm,body.get('agent'),body.get('thread','main'),
                body.get('run_id'),body.get('question_id'),body.get('answers',{}),body.get('cancelled',False))
            return {'ok':True,'request':row}
        except (ValueError,OSError) as exc:
            return {'ok':False,'error':str(exc)}

    def _repair_record(self, body):
        from .. import records
        if body.get("reviewed") is not True:
            return {"ok": False, "error": "Review the replacement and its permissions before applying it."}
        try:
            return records.repair(self.realm, body.get("agent"), body.get("job", ""),
                                  body.get("replacement"), body.get("expected_sha256"))
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}

    _streams_lock = threading.RLock()
    def _get_chat_stop(self):
        self._json(200, self._chat_stop(self._query()))

    def _get_retired_agents(self):
        """Who could be brought back, and what they were. Feeds the Appoint modal's Reinstate tab,
        which fills its form from this rather than making anyone retype a settled agent."""
        from .. import agentops
        self._json(200, {"agents": agentops.list_retired(self.realm)})

    def _get_new_agent(self):
        from .. import webui
        self._send(200, webui.render_new_agent(reader.read(self.realm), self.realm, dark=self._dark()))

    def _get_agent(self, path):
        from .. import webui
        parts = [p for p in path.split("/") if p]      # ['agent', '<id>', '<subtab>?']
        aid = safe_seg(parts[1], "agent") if len(parts) > 1 else ""
        subtab = parts[2] if len(parts) > 2 else "threads"
        try:
            self._send(200, webui.render_agent(reader.read(self.realm), self.realm, aid, subtab,
                                               dark=self._dark(), query=self._query()))
        except SystemExit as e:
            self._err_page(e)

    def _get_embed_thread(self):
        from .. import webui
        q = self._query()
        try:
            self._send(200, webui.render_thread_embed(
                reader.roster(self.realm), self.realm, safe_seg(q.get("agent", ""), "agent"),
                safe_seg(q.get("thread", "main"), "thread"), dark="dark" in q))
        except SystemExit as e:
            self._err_page(e, bare=True)

    def _thread_read(self,body):
        from ..thread_windows import target
        context,a,_,_=target(self.realm,body.get('agent',''),body.get('thread',''))
        from ..webui.threadsview import _clear_thread_unread
        _clear_thread_unread(Path(context.root)/'agents'/a.id,body['thread'])
        return {'ok':True}

    def _get_thread_window(self):
        from ..webui.thread_window import render
        q = self._query()
        try:
            self._send(200, render(self.realm, q.get("agent", ""), q.get("thread", "main")))
        except util.StateError as exc:
            from ..webui.thread_window import unavailable
            self._send(404, unavailable(str(exc)))

    def _open_thread_window(self, body):
        from .. import app
        from ..thread_windows import target
        context, agent, _, route = target(self.realm, body.get("agent", ""), body.get("thread", "main"))
        native = app.open_thread(context.root, agent.id, body.get("thread", "main"))
        return {"ok": True, "native": native, "url": route}

    def _get_thread_state(self):
        from ..thread_windows import state
        q = self._query()
        try:
            self._json(200, state(self.realm, q.get("agent", ""), q.get("thread", "main"), q.get("revision", "")))
        except util.StateError as exc:
            self._json(404, {"ok": False, "unavailable": True, "error": str(exc)})

    def _get_threads(self):
        q = self._query()
        self._json(200, self._threads_list(safe_seg(q.get("agent", ""), "agent")))

    def _get_proposals_count(self):
        from .. import jobs as jobs_mod
        try:
            n = jobs_mod.count_pending(self.realm)
        except Exception:  # noqa
            swallowed(log, '_get_proposals_count: failed; using a default')
            n = 0
        self._json(200, {"count": n})

    def _get_agent_activity(self):
        """Live activity state per agent ({id: 'working'|'input'|'unseen'|'idle'}) so the dashboard
        can refresh the status dots without a full reload."""
        from .. import webui
        try:
            realm = reader.roster(self.realm)
            out = {a.id: webui._agent_activity(self.realm, a.id) for a in realm.agents}
        except Exception:  # noqa
            swallowed(log, '_get_agent_activity: failed; using a default')
            out = {}
        self._json(200, out)

    def _get_thread_turns(self):
        from .. import webui
        q = self._query()
        self._send(200, webui.render_thread_turns(reader.roster(self.realm), self.realm,
                                                  safe_seg(q.get("agent", ""), "agent"),
                                                  safe_seg(q.get("thread", "main"), "thread")))

    def _get_thread_metrics(self):
        from ..webui.threadsview import thread_metrics
        q = self._query()
        self._json(200, thread_metrics(self.realm,
                                       safe_seg(q.get("agent", ""), "agent"),
                                       safe_seg(q.get("thread", "main"), "thread")))

    def _get_thread_rail(self):
        from .. import webui
        q = self._query()
        self._send(200, webui.render_thread_rail(reader.roster(self.realm), self.realm,
                                                 safe_seg(q.get("agent", ""), "agent"),
                                                 safe_seg(q.get("thread", "main"), "thread")))

    def _get_avatar(self, path):
        aid = safe_seg(path[len("/avatar/"):].strip("/"), "agent")
        from .. import webui
        f = webui._avatar_file(self.realm, aid)
        if f and f.is_file():
            self._send_user_image(f)
        else:
            self._send(404, "no avatar", "text/plain")

    def _get_thread_file(self):
        q = self._query()
        name = str(q.get("name", ""))
        # a filename may carry an extension (dots), unlike a path segment — validate leniently
        # but block traversal/separators, and confine the resolved path to the attachments dir.
        name_ok = bool(name) and ".." not in name and "/" not in name and "\\" not in name \
            and "\x00" not in name and not name.startswith(".") \
            and all(c.isalnum() or c in "._-" for c in name)
        try:
            agent = safe_seg(q.get("agent", ""), "agent")
            thread = safe_seg(q.get("thread", "main"), "thread")
        except util.UnsafeSegment:
            self._send(400, "bad path", "text/plain")
            return
        if not name_ok:
            self._send(400, "bad name", "text/plain")
            return
        base = (Path(self.realm) / "agents" / agent / "threads" / thread / "attachments").resolve()
        f = (base / name).resolve()
        if base in f.parents and f.is_file() and f.suffix.lower() in self._CT:
            self._send(200, f.read_bytes(), self._CT.get(f.suffix.lower(), "application/octet-stream"))
        else:
            self._send(404, "no file", "text/plain")

    def _new_agent(self, body: dict) -> dict:
        disp = (body.get("display") or "").strip()
        if not disp:
            return {"ok": False, "error": "name required"}
        aid = self._slug(disp)
        adir = Path(self.realm) / "agents" / safe_seg(aid, "agent")
        if adir.exists():
            return {"ok": False, "error": f"agent '{aid}' already exists"}
        try:
            (adir / "jobs").mkdir(parents=True); (adir / "memory").mkdir()
            import datetime as _dt
            util.write_json_atomic(adir / "agent.json", {
                "id": aid, "display": disp, "leader": body.get("leader", ""), "role": body.get("role", ""),
                "coordinator": bool(body.get("coordinator")), "membership": "cabinet",
                "autonomy": body.get("autonomy", "propose"), "model": body.get("model") or None,
                "effort": body.get("effort") or None,
                "color": body.get("color") or None,
                "appointed": _dt.date.today().isoformat(),
                "mandate": "mandate.md", "soul": "soul.md",
            })
            util.write_text_atomic(adir / "mandate.md", (body.get("mandate") or f"You are {disp}.").rstrip() + "\n")
            util.write_text_atomic(adir / "soul.md", (body.get("soul") or "").rstrip() + "\n")
            util.write_text_atomic(adir / "skills.json", "[]")
            from .. import run_policy
            run_policy.save(self.realm, {"may_propose_job_changes": bool(body.get("coordinator"))}, agent=aid)
            self._refresh_system("agent-appointed")
            return {"ok": True, "id": aid}
        except Exception as e:  # noqa
            swallowed(log, '_new_agent: failed; error returned to the caller')
            return {"ok": False, "error": str(e)}

    def _upload_avatar(self, body: dict) -> dict:
        adir = Path(self.realm) / "agents" / safe_seg(body.get("agent"), "agent")
        if not adir.is_dir():
            return {"ok": False, "error": f"no agent {body.get('agent')}"}
        try:
            return self._write_data_image(adir / "avatar", body.get("data", ""))
        except Exception as e:  # noqa
            swallowed(log, '_upload_avatar: failed; error returned to the caller')
            return {"ok": False, "error": str(e)}

    def _set_avatar_preset(self, body: dict) -> dict:
        import shutil
        adir = Path(self.realm) / "agents" / safe_seg(body.get("agent"), "agent")
        preset = str(body.get("preset", ""))
        src = Path(__file__).resolve().parent / "webui" / "static" / "avatars" / f"{preset}.png"
        if not adir.is_dir():
            return {"ok": False, "error": f"no agent {body.get('agent')}"}
        if ".." in preset or not src.is_file():
            return {"ok": False, "error": "unknown preset"}
        try:
            for old in adir.glob("avatar.*"):
                old.unlink()
            shutil.copyfile(src, adir / "avatar.png")
            return {"ok": True}
        except Exception as e:  # noqa
            swallowed(log, '_set_avatar_preset: failed; error returned to the caller')
            return {"ok": False, "error": str(e)}

    # --- user (owner) settings + avatar ---

    def _agent_retire(self, body: dict) -> dict:
        from .. import agentops
        return agentops.retire(self.realm, str(body.get("agent") or ""))

    def _agent_reinstate(self, body: dict) -> dict:
        from .. import agentops
        # Only the fields the Reinstate form offers. Everything else in agent.json comes back
        # untouched — the point is to restore an agent, not to fill in a new one with their name.
        keys = ("display", "role", "leader", "color", "autonomy", "model", "effort")
        over = {k: body[k] for k in keys if k in body}
        return agentops.reinstate(self.realm, str(body.get("agent") or ""), over)

    def _agent_delete(self, body: dict) -> dict:
        from .. import agentops
        aid = str(body.get("agent") or "")
        # Same shape as deleting a realm: type the name. An agent folder is threads, memories and
        # months of run history, and a misclick here is not recoverable from inside the app.
        want = str(body.get("confirm") or "").strip().lower()
        disp = str(body.get("display") or aid).strip().lower()
        if want not in (aid.lower(), disp):
            return {"ok": False, "error": f'Type "{body.get("display") or aid}" to confirm.'}
        return agentops.delete(self.realm, aid)

    def _chat_stream(self, q: dict):
        """SSE transport for a coordinator-owned turn; routing never writes turn state."""
        from ..request_context import RunContext
        from ..execution import RunSession
        context = RunContext.capture(self.realm, q.get("agent", ""), q.get("thread", "main"), q.get("tid"))
        with RunSession(context, self._streams, self._streams_lock) as session:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            from ..stream_observer import StreamObserver
            emit = StreamObserver(self)
            try:
                from ..runner import chat_stream
                from ..development import select
                grant = select(context, q.get("message", ""))
                result = chat_stream(context.realm.root, context.agent, context.thread,
                    q.get("message", ""), on_event=emit, engine="auto", on_proc=session.bind,
                    images=q.get("images") or [], files=q.get("files") or [],
                    allow_tools=True, context=context, session=session, **({"development": grant} if grant else {}))
                session.close()  # title helper is not part of the agent turn
                emit({"kind": "done", **result})
                if result.get("ok"):
                    try:
                        title = self._autoname_thread(context.agent, context.thread, q.get("message", ""), context)
                        if title:
                            emit({"kind": "rename", "thread_title": title})
                    except Exception:
                        log.exception("auto-name thread failed")
            except Exception as exc:
                log.exception("chat stream failed")
                emit({"kind": "error", "error": str(exc)})
            finally:
                emit.close()
        time.sleep(0.3)

    def _chat_steer(self, body: dict) -> dict:
        from .. import steering
        try:
            item = steering.submit(self.realm, safe_seg(body.get('agent', ''), 'agent'),
                safe_seg(body.get('thread', 'main'), 'thread'), body.get('tid'),
                body.get('request_id'), body.get('message'), registry=self._streams, lock=self._streams_lock)
            return {'ok': True, 'receipt': item}
        except (ValueError, util.StateError, OSError) as exc:
            return {'ok': False, 'error': str(exc), 'not_sent': isinstance(exc, ValueError)}

    def _chat_stop(self, q: dict) -> dict:
        from ..execution import RunSession
        from ..request_context import RealmContext
        realm_id = RealmContext.capture(self.realm).realm_id
        try:
            if "agent" in q or "thread" in q:
                agent = safe_seg(q.get("agent", ""), "agent")
                thread = safe_seg(q.get("thread", "main"), "thread")
                from .. import voice
                call = voice.current(self.realm, agent, thread)
                if call and not call.finished.is_set() and call.mode == 'voice':
                    call.flush_speech(force=True)
                # A viewing window may have a stale run ID. Resolve the conversation
                # here, and cancel only its owned turns in this immutable realm.
                with self._streams_lock:
                    keys = [key for key, active in self._streams.items()
                            if active.context.realm.realm_id == realm_id
                            and active.context.agent == agent and active.context.thread == thread
                            and getattr(active, 'kind', '') != 'voice_audio']
                    for key in keys:
                        RunSession.cancel(key, self._streams, self._streams_lock)
                from .. import execution_admission
                remote = execution_admission.cancel(realm_id, agent=agent, thread=thread)
                return {"ok": True, "stopped": bool(keys or remote)}
            result = RunSession.cancel((realm_id, q.get("tid", "")), self._streams, self._streams_lock)
            from .. import execution_admission
            remote = execution_admission.cancel(realm_id, run_id=q.get('tid', ''))
            return {**result, "stopped": "note" not in result or bool(remote)}
        except Exception as exc:
            log.exception("Could not cancel turn")
            return {"ok": False, "error": str(exc)}

    def _thread_truncate(self, body: dict) -> dict:
        """Keep only the first `keep` messages of a thread (drops the rest) — powers
        'restart from here' and 'edit': the caller then re-sends the (possibly edited) message."""
        agent = str(body.get("agent", ""))
        thread = str(body.get("thread", "main"))
        try:
            keep = int(body.get("keep", 0))
        except (TypeError, ValueError):
            return {"ok": False, "error": "bad keep"}
        try:
            from ..threads import Thread
            adir = Path(self.realm) / "agents" / safe_seg(agent, "agent")
            from .. import execution_admission
            if execution_admission.view(self.realm, agent, thread):
                return {'ok': False, 'error': 'Wait for this conversation to finish or stop it before editing its history.'}
            kept = Thread(adir, safe_seg(thread, "thread")).truncate(keep)
            return {"ok": True, "kept": kept}
        except Exception as e:  # noqa
            swallowed(log, '_thread_truncate: failed; error returned to the caller')
            return {"ok": False, "error": str(e)}

    def _threads_list(self, agent: str) -> dict:
        from .. import webui
        adir = Path(self.realm) / "agents" / safe_seg(agent, "agent")
        if not adir.is_dir():
            return {"ok": False, "error": f"no agent {agent}", "threads": []}
        names, meta = webui._ordered_threads(adir)
        return {"ok": True, "threads": [{"slug": n, "title": webui._thread_title(meta, n)} for n in names]}

    def _thread_action(self, body: dict) -> dict:
        agent = str(body.get("agent", ""))
        action = str(body.get("action", ""))
        adir = Path(self.realm) / "agents" / safe_seg(agent, "agent") / "threads"
        if not adir.parent.is_dir():
            return {"ok": False, "error": f"no agent {agent}"}
        adir.mkdir(parents=True, exist_ok=True)
        mf = adir / "meta.json"
        with util.file_lock(mf):     # read-modify-write of the thread index (4.3 L5)
            meta = {"titles": {}, "pinned": {}, "unread": {}, "order": [], "archived": {}}
            meta.update(util.read_json_state(mf, default=dict))
            slug = str(body.get("thread", ""))
            if action == "reorder":
                order = [str(s) for s in (body.get("order") or []) if str(s) != "main"]
                meta["order"] = order
            elif action == "pin":
                meta.setdefault("pinned", {})[slug] = True
            elif action == "unpin":
                if slug == "main":
                    return {"ok": False, "error": "the main thread cannot be unpinned"}
                meta.setdefault("pinned", {})[slug] = False
            elif action == "unread":
                meta.setdefault("unread", {})[slug] = True
            elif action == "read":
                meta.setdefault("unread", {})[slug] = False
            elif action == "rename":
                title = str(body.get("title", "")).strip()
                if not title:
                    return {"ok": False, "error": "title required"}
                meta.setdefault("titles", {})[slug] = title[:80]
            elif action == "archive":
                if slug == "main":
                    return {"ok": False, "error": "the main thread cannot be archived"}
                import datetime as _dt
                meta.setdefault("archived", {})[slug] = _dt.date.today().isoformat()
                if slug in meta.get("order", []):
                    meta["order"].remove(slug)
                meta.setdefault("pinned", {}).pop(slug, None)
            elif action == "unarchive":
                meta.setdefault("archived", {}).pop(slug, None)
            elif action == "delete":
                if slug == "main":
                    return {"ok": False, "error": "the main thread cannot be deleted"}
                import shutil
                tdir = adir / safe_seg(slug, "thread")
                if body.get("delete_artifacts"):
                    self._delete_thread_artifacts(agent, slug)   # remove output files this thread wrote
                if tdir.is_dir():
                    shutil.rmtree(tdir, ignore_errors=True)
                for k in ("titles", "pinned", "unread", "archived"):
                    meta.setdefault(k, {}).pop(slug, None)
                if slug in meta.get("order", []):
                    meta["order"].remove(slug)
            else:
                return {"ok": False, "error": f"unknown action {action}"}
            try:
                util.write_json_atomic(mf, meta)
                return {"ok": True}
            except Exception as e:  # noqa
                swallowed(log, '_thread_action: failed; error returned to the caller')
                return {"ok": False, "error": str(e)}

    def _delete_thread_artifacts(self, agent: str, slug: str) -> None:
        """Delete the output-artifact files a thread produced (paths recorded in its turns). Only
        touches files INSIDE the realm — never anything outside it. Best-effort."""
        try:
            from ..threads import Thread
            realm = Path(self.realm).resolve()
            adir = realm / "agents" / safe_seg(agent, "agent")
            th = Thread(adir, safe_seg(slug, "thread"))
            for m in th._messages():
                for o in (m.get("outputs") or []):
                    pth = o.get("path") if isinstance(o, dict) else None
                    if not pth:
                        continue
                    f = Path(pth)
                    f = f if f.is_absolute() else (realm / pth)
                    try:
                        f = f.resolve()
                    except Exception:  # noqa
                        log.debug('_delete_thread_artifacts: failed; skipping this one', exc_info=True)
                        continue
                    if str(f).startswith(str(realm)) and f.is_file():
                        f.unlink()
        except Exception:  # noqa — artifact cleanup must never block the thread delete
            log.exception("delete thread artifacts failed (%s/%s)", agent, slug)

    def _new_thread(self, body: dict) -> dict:
        import re
        agent = str(body.get("agent", ""))
        adir = Path(self.realm) / "agents" / safe_seg(agent, "agent")
        if not adir.is_dir():
            return {"ok": False, "error": f"no agent {agent}"}
        tbase = adir / "threads"
        raw = str(body.get("name", "")).strip()
        if raw:
            slug = re.sub(r"[^a-z0-9\- ]", "", raw.lower()).strip().replace(" ", "-")[:40] or "chat"
            if (tbase / slug).exists():
                return {"ok": False, "error": "a thread with that name already exists"}
        else:
            # instant new chat, like the Claude app — auto-name a fresh unique thread
            slug = "new-chat"
            n = 2
            while (tbase / slug).exists():
                slug = f"new-chat-{n}"; n += 1
        try:
            # place the new thread at the TOP of the secondary (non-main) list, not the bottom
            mf = tbase / "meta.json"
            with util.file_lock(mf):
                meta = {"titles": {}, "pinned": {}, "unread": {}, "order": [], "archived": {}}
                meta.update(util.read_json_state(mf, default=dict))
                (tbase / slug).mkdir(parents=True)
                order = [s for s in (meta.get("order") or []) if s not in (slug, "main")]
                meta["order"] = [slug] + order
                util.write_json_atomic(mf, meta)
            return {"ok": True, "thread": slug}
        except Exception as e:  # noqa
            swallowed(log, '_new_thread: failed; error returned to the caller')
            return {"ok": False, "error": str(e)}

    def _autoname_thread(self, agent: str, thread: str, first_msg: str, context=None):
        """After the first exchange, give a still-default 'New Chat' thread a title derived from the
        prompt (like the Claude app). Only touches auto-named 'new-chat*' threads that the owner
        hasn't renamed; returns the new title or None. The owner can still rename afterwards."""
        thread = str(thread)
        if thread == "main" or not thread.startswith("new-chat"):
            return None
        try:
            root = context.realm.root if context is not None else self.realm
            adir = Path(root) / "agents" / safe_seg(agent, "agent") / "threads"
        except util.UnsafeSegment:
            return None
        # a short topic summary from a cheap model (like the Claude app); fall back to a heuristic
        title = _llm_title(adir.parent, first_msg) or _derive_title(first_msg)
        if not title:
            return None
        mf = adir / "meta.json"
        with util.file_lock(mf):     # the model call above runs unlocked; only the RMW is held
            meta = {"titles": {}, "pinned": {}, "unread": {}, "order": [], "archived": {}}
            meta.update(util.read_json_state(mf, default=dict))
            if (meta.get("titles", {}) or {}).get(thread):
                return None                         # already named (owner renamed, or we already did)
            meta.setdefault("titles", {})[thread] = title
            try:
                util.write_json_atomic(mf, meta)
            except Exception:  # noqa
                swallowed(log, '_autoname_thread: failed; returning a fallback')
                return None
        return title

    def _remove_avatar(self, body: dict) -> dict:
        adir = Path(self.realm) / "agents" / safe_seg(body.get("agent"), "agent")
        if not adir.is_dir():
            return {"ok": False, "error": f"no agent {body.get('agent')}"}
        try:
            removed = 0
            for old in adir.glob("avatar.*"):
                old.unlink(); removed += 1
            return {"ok": True, "removed": removed}
        except Exception as e:  # noqa
            swallowed(log, '_remove_avatar: failed; error returned to the caller')
            return {"ok": False, "error": str(e)}

    def _save_agent(self, body: dict) -> dict:
        agent = body.get("agent")
        adir = Path(self.realm) / "agents" / safe_seg(agent, "agent")
        if not adir.is_dir():
            return {"ok": False, "error": f"no agent {agent}"}
        try:
            from .. import run_policy
            if 'run_controls' in body:
                run_policy.prepare(body['run_controls'], agent=agent)
            aj = adir / "agent.json"
            # Locked: capabilities.py writes grants into this same file under the same lock (4.3 L4).
            with util.file_lock(aj):
                ac = util.read_json_state(aj)
                from ..engine.selection import engine_for
                from ..connector_registry import model_change_warning
                warning = model_change_warning(self.realm, ac, engine_for(self.realm, ac),
                    engine_for(self.realm, {**ac, 'model': body.get('model', '')}))
                if warning and body.get('confirm_connector_change') is not True:
                    return {'ok': False, 'connector_warning': warning}
                if "is_inspector" in body:
                    from .. import inspection
                    inspection.approve(self.realm, agent, body["is_inspector"])
                    ac["is_inspector"] = body["is_inspector"]
                if body.get("display"):
                    ac["display"] = body["display"]
                for k in ("autonomy", "role", "leader", "inbox_frequency"):
                    if k in body:
                        ac[k] = body[k]
                if isinstance(body.get("inbox"), dict):
                    # Blank means "inherit the realm default", so an empty value clears the override
                    # rather than storing an invalid one.
                    from .. import inbox as _inbox
                    cur = ac.get("inbox") or {}
                    cad, acc = str(body["inbox"].get("cadence", "")), str(body["inbox"].get("accepts", ""))
                    if cad in _inbox.CADENCES:
                        cur["cadence"] = cad
                    else:
                        cur.pop("cadence", None)
                    if acc in _inbox.ACCEPTS:
                        cur["accepts"] = acc
                    else:
                        cur.pop("accepts", None)
                    # The master switch is stored only when off: on is the default, and writing it
                    # explicitly would pin every agent to today's default forever.
                    if "enabled" in body["inbox"]:
                        if body["inbox"].get("enabled"):
                            cur.pop("enabled", None)
                        else:
                            cur["enabled"] = False
                    ac["inbox"] = cur
                if "verbosity" in body:          # blank = inherit the realm default
                    from .. import verbosity as _verbosity
                    v = _verbosity.normalise(body.get("verbosity"))
                    if v:
                        ac["verbosity"] = v
                    else:
                        ac.pop("verbosity", None)
                for k in ("model", "effort", "color", "fallback_model"):
                    if body.get(k):
                        ac[k] = body[k]
                    else:
                        ac.pop(k, None)
                # Read-aloud was built and shelved before v1 (see docs/dev/VOICE_SHELVED.md). Agents
                # configured while it existed still carry the keys; drop them on the next save rather
                # than leaving settings in the file that nothing reads.
                for k in ("voice_enabled", "voice", "voice_provider", "voice_rate"):
                    ac.pop(k, None)
                if "max_budget_usd" in body:                  # Advanced: per-run spend cap ('' / 0 clears it)
                    try:
                        b = float(body["max_budget_usd"])
                    except (TypeError, ValueError):
                        b = 0.0
                    if b > 0:
                        ac["max_budget_usd"] = b
                    else:
                        ac.pop("max_budget_usd", None)
                util.write_json_atomic(aj, ac)
            if 'run_controls' in body:
                run_policy.save(self.realm, body['run_controls'], agent=agent)
            if "mandate" in body:
                util.write_text_atomic(adir / ac.get("mandate", "mandate.md"), body["mandate"].rstrip() + "\n")
            if "soul" in body:
                util.write_text_atomic(adir / ac.get("soul", "soul.md"), body["soul"].rstrip() + "\n")
            if "tenets" in body:
                util.write_text_atomic(adir / "tenets.md", body["tenets"].rstrip() + "\n")
            # Saving keeps you on the page, so the three document fields have to go back to reading
            # mode without a reload — and the HTML for that comes from here, through the same _md()
            # the page itself used. Rendering the markdown in the browser instead would mean a
            # second renderer, quietly disagreeing with the server about the same text.
            from ..webui._base import _md as _render_md
            rendered = {f"c-{k}": _render_md(str(body.get(k) or "").strip())
                        for k in ("mandate", "soul", "tenets") if k in body}
            from .. import memory
            memory.refresh_system_memory(self.realm, trigger='agent-settings')
            return {"ok": True, "path": f"agents/{agent}/", "display": ac.get("display", ""),
                    "rendered": rendered}
        except Exception as e:  # noqa
            swallowed(log, '_save_agent: failed; error returned to the caller')
            return {"ok": False, "error": str(e)}

    def _job_proposal(self, body: dict) -> dict:
        """Approve or reject an agent-authored pending job proposal (owner action)."""
        from .. import jobs as jobs_mod
        agent, slug, action = body.get("agent"), body.get("slug"), body.get("action")
        if not agent or not slug or action not in ("approve", "reject"):
            return {"ok": False, "error": "need agent, slug, action(approve|reject)"}
        try:
            agent = safe_seg(agent, "agent")
        except util.UnsafeSegment:
            return {"ok": False, "error": "bad agent"}
        if action == "approve":
            options = {"allow_tools": body["allow_tools"]} if "allow_tools" in body else {}
            return jobs_mod.approve(self.realm, agent, str(slug), **options,
                                   review_token=body.get('review_token', ''),
                                   tools_warning_ack=body.get("tools_warning_ack") is True)
        return jobs_mod.reject(self.realm, agent, str(slug))

    def _chat(self, body: dict) -> dict:
        from ..runner import chat
        agent, thread, msg = body.get("agent"), body.get("thread", "main"), body.get("message", "")
        engine = body.get("engine", "auto")
        if not agent or not msg.strip():
            return {"ok": False, "output": "missing agent/message"}
        try:
            return chat(self.realm, agent, thread, msg, engine=engine)
        except SystemExit as e:
            return {"ok": False, "output": str(e)}
        except Exception as e:  # noqa
            swallowed(log, '_chat: failed; error returned to the caller')
            return {"ok": False, "output": f"{type(e).__name__}: {e}"}
