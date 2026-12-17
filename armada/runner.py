"""Runner (SPEC §8) — runs ONE job through an engine and writes a tokenized run-report.

This closes the telemetry gap the P1 cockpit surfaced: every run now records
input/output/cache tokens + cost, per agent, in the realm files.

v0.2 reads a minimal ARMADA-native realm (JSON configs + .md context) so a job has a
prompt to run — legacy imports may keep prompts in a separate scheduler, so the native
format is what the runner operates on. Context assembly is the P2 slice of §5: realm
objectives + tenets + agent mandate + soul + the job prompt. (Threads/compaction = P3.)
"""
from __future__ import annotations
import json, datetime, subprocess, shlex, time, os, re, sys, logging, threading
from pathlib import Path
from typing import Optional

log = logging.getLogger("armada.runner")
from .engine import get_engine, EngineAdapter, engine_for, model_provider
from .engine.authentication import recipient_access
from . import memory, model, models, workspace
from .capabilities import CapabilityPolicyError, execution_policy, _policy_json
from .memory_boundary import MemoryAudit, claude_denials
from .request_context import RunContext
from .threads import Thread
from .util import swallowed, read_json_state


# Tool names whose file_path we treat as an OUTPUT artifact of the turn.
_OUT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}


def _fs_snapshot(agent_dir: Path) -> dict:
    """{abs_path: mtime} for candidate artifact files under the agent dir — pruning the plumbing
    subtrees (jobs/threads/memory) and dot/underscore files. Used to detect files a turn creates via
    ANY tool (Bash, scripts, …), not just the Write/Edit tools we can see in the event stream."""
    snap: dict = {}
    root = Path(agent_dir)
    if not root.is_dir():
        return snap
    skip = {"jobs", "threads", "memory", "memory-audits"}
    for dp, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in skip and not d.startswith((".", "_"))]
        for fn in files:
            if fn.startswith((".", "_")):
                continue
            p = os.path.join(dp, fn)
            try:
                snap[p] = os.path.getmtime(p)
            except OSError:
                pass
    return snap


def _is_internal_artifact(path: str, agent_dir: Path) -> bool:
    """True for files that are plumbing, not a user-facing artifact: the agent's own realm records
    (job proposals, ledgers, thread logs/attachments, memory). We still surface anything the agent
    writes OUTSIDE its own agent dir (e.g. into a shared workspace folder), which is where real deliverables land."""
    try:
        p = Path(path).resolve()
    except Exception:  # noqa
        log.debug('_is_internal_artifact: failed; returning a fallback', exc_info=True)
        return False
    try:
        rel = p.relative_to(Path(agent_dir).resolve())
    except Exception:  # noqa
        log.debug('_is_internal_artifact: failed; returning a fallback', exc_info=True)
        return False                                    # outside the agent dir → a real deliverable
    parts = set(rel.parts)
    return bool(parts & {"jobs", "threads", "memory", "memory-audits"}) or rel.name.startswith("_")


def _running_marker(agent_dir: Path, job_id: str, on: bool) -> None:
    """Write/remove a transient marker so the UI can show a job as 'running' while it executes.
    Best-effort: any filesystem error is swallowed (telemetry, not correctness)."""
    p = Path(agent_dir) / "runs" / ".running" / f"{job_id}.json"
    try:
        if on:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"owner_pid": os.getpid(), "ts": datetime.datetime.now().astimezone().isoformat(timespec="seconds")}),
                         encoding="utf-8")
        else:
            p.unlink(missing_ok=True)
    except OSError:
        pass


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8-sig") if p.exists() else ""


def _load_json(p: Path) -> dict:
    return json.loads(_read(p)) if p.exists() else {}


def _select_engine(realm_root, agent_id, engine, job=None):
    if not isinstance(engine, (str, type(None))):
        return engine
    eng = get_engine(engine_for(realm_root, agent_id, job, override=engine))
    return eng


def _engine_model(eng, value):
    """An explicit --engine override uses that CLI's default if the stored model is incompatible."""
    provider = model_provider(value)
    return value if not provider or eng.name in (provider, "mock") else ""


def _prepare_agent_run(realm_root, agent_id, engine, allow_tools, job=None, scheduled=False):
    """Resolve permissions before context assembly or any provider/model call."""
    from . import util, job_tools
    if scheduled:
        job_tools.guard(job or {})
        allow_tools = (job or {}).get("allow_tools") is True
    util.assert_realm_writable(Path(realm_root) / "agents" / agent_id / "agent.json", allow_invalid_realm=True)
    agent = _policy_json(Path(realm_root) / "agents" / agent_id / "agent.json")
    from . import records
    records.validate(agent, "agent", agent_id)
    if job is not None:
        records.validate(job, "job")
        from .run_policy import verify_job
        verify_job(realm_root, agent_id, job)
    from .access_policy import load as load_access_policy
    load_access_policy(realm_root, agent)
    if "allow_tools" in agent and type(agent["allow_tools"]) is not bool:
        raise CapabilityPolicyError("Capability policy: allow_tools must be true or false.")
    if scheduled and agent:
        agent = {**agent, "allow_tools": allow_tools}
    command = job and (job.get("kind") == "command" or job.get("run") or job.get("command"))
    inspector = bool(job and job.get("inspector") is True and not command)
    policy = execution_policy(realm_root, agent_id) if (allow_tools or agent.get("allow_tools")) and not command and not inspector else None
    eng = _select_engine(realm_root, agent_id, engine, job)
    connector_requirements = {}
    unavailable = []
    if policy:
        from . import capabilities
        from .connector_registry import provider_cap
        from .connector_runtime import codex_endpoint
        from .engine.mcp import registration_id, server_id
        from .capreach import reach as _reach
        for cap in capabilities.catalogue(realm_root)['connectors']:
            if cap.get('id') not in policy.allowed_mcp_ids or not (cap.get('provider_bindings') or cap.get('connection_type') in ('provider-mcp', 'provider-native')):
                continue
            if eng.name in ('claude', 'codex', 'gemini') and not _reach('connectors', cap).available_on(eng.name):
                # Out of this engine's reach, or held on another engine: withheld by provider_policy
                # and named to the agent, not a reason to fail the whole turn.
                continue
            actual = provider_cap(cap, eng.name)
            if actual.get('_unbound'):
                unavailable.append({'server': cap.get('name', cap['id']), 'state': 'missing', 'tool_names': [],
                                    'error': 'No linked connection for this engine. Use connect_connector or Capabilities to connect it.'})
                continue
            if actual.get('_native_app'):
                continue
            sid = server_id(actual['id']) if eng.name == 'claude' else registration_id(actual['id'])
            connector_requirements[sid] = codex_endpoint(actual)
        from .capabilities import provider_policy
        policy = provider_policy(policy, eng.name)
    from .engine.contracts import ExecutionPolicy
    from . import job_access
    grant = job_access.grant_for(realm_root, agent_id, job) if job and not command and not inspector else job_access.Grant()
    roots = [str(Path(realm_root).resolve())]
    work = workspace.root(realm_root)
    if work:
        roots.append(work)
    roots.extend(grant.roots)
    binding = ExecutionPolicy(policy.allowed_mcp_ids if policy else frozenset(),
                              () if inspector else tuple(dict.fromkeys(roots)), False if inspector else grant.network,
                              policy.allowed_app_ids if policy else frozenset())
    if isinstance(eng, EngineAdapter):
        eng = eng.configure(binding)
        eng.connector_requirements = connector_requirements
        eng.connector_unavailable = unavailable
    else:  # legacy injected adapter compatibility
        eng.allowed_mcp_ids = binding.allowed_mcp_ids
    return eng, agent


def _cli_model(display: str, realm_root=None) -> str:
    """Map a ARMADA model label ('Claude Opus 4.8', 'Claude Sonnet 5', …) to a selector the
    Claude Code CLI accepts.

    The synced catalogue is the authority, because it IS a label -> id table kept in step with
    what this account can actually use. A label naming a specific version must resolve to that
    version's id, or the chip the UI shows is not the model that runs: 'Claude Opus 4.8' used to
    fall through to the family alias 'opus', and the run reports prove the CLI then served
    claude-opus-5 — a silent upgrade the user never asked for and could not see.

    Family aliases (opus/sonnet/haiku) remain the fallback for when the catalogue cannot answer:
    they are always valid, but they resolve to the newest version of the family rather than the
    one named, so they are a last resort and not the first choice. Unknown -> '' (CLI decides).
    """
    d = (display or "").strip().lower()
    if not d:
        return ""
    if model_provider(display) == "gemini":
        return display.strip()
    if model_provider(display) == "codex":
        # Keep the sentinel until engine selection; the adapter translates it to CLI default.
        from .engine.codex import model_id
        return model_id(display) or "codex:default"
    if d.startswith("claude-"):
        return display.strip()      # already a concrete model id (from the synced catalog) — pass through
    if realm_root is not None:
        # Active entries only: a retired model would be a pin the CLI rejects, and retirement is
        # also what disambiguates the two 'Claude Haiku 4.5' rows in a synced catalogue.
        for m in models.load(realm_root).get("models", []):
            if m.get("active") and str(m.get("label") or "").strip().lower() == d:
                return str(m.get("id") or "").strip()
    exact = {
        "claude opus 5": "claude-opus-5",
        "claude sonnet 5": "claude-sonnet-5",
        "claude fable 5": "claude-fable-5",
        "claude haiku 4.5": "haiku",
    }
    if d in exact:
        return exact[d]
    if "haiku" in d:
        return "haiku"
    if "sonnet" in d:
        return "sonnet"
    if "opus" in d:
        return "opus"
    if "fable" in d:
        return "claude-fable-5"
    return ""


def _resolve_model(realm_root: Path, agent: dict) -> str:
    """Effective CLI model for an agent: its own model, else the realm default, mapped to a
    CLI selector. Always returns a valid selector (or '') — never the raw display label, so a
    label like 'Claude Opus 4.8' can't reach the CLI verbatim and error."""
    m = agent.get("model")
    if not m:
        rj = _load_json(Path(realm_root) / "realm.json")
        m = rj.get("default_model")
    return _cli_model(m, realm_root)


_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


def _resolve_effort(realm_root: Path, agent: dict) -> str:
    """Effective reasoning-effort level to pass to the engine (--effort): the agent's effort, else the
    realm default, else 'high'. (Effort IS the thinking level in current Claude models; the CLI has no
    hard 'off' — 'low' is the floor — so there's no separate Thinking toggle.)"""
    eff = str(agent.get("effort") or "").strip().lower()
    if not eff:
        rj = _load_json(Path(realm_root) / "realm.json")
        eff = str(rj.get("default_effort") or "").strip().lower()
    if eff == "auto":
        return ""  # Let an unfamiliar provider-default model use its own supported effort.
    return eff if eff in _EFFORT_LEVELS else "high"


def _resolve_fallback_model(realm_root: Path, agent: dict) -> str:
    """Model to fall back to if the primary is overloaded/unavailable (--fallback-model): the agent's
    own choice, else the realm default, else '' (no fallback). Run through _cli_model so a display
    label ('Claude Opus 4.8') can't reach the CLI verbatim."""
    m = agent.get("fallback_model")
    if not m:
        m = _load_json(Path(realm_root) / "realm.json").get("default_fallback_model")
    return _cli_model(m, realm_root) if m else ""


def _resolve_timeout(realm_root: Path, job: dict) -> Optional[float]:
    """How long to let one agent run take: the job's own `timeout`, else the realm's
    `default_job_timeout`, else no wall-clock deadline."""
    from . import run_policy
    policy = run_policy._read()
    identity = run_policy.scope_id(realm_root)
    default = (policy.get('scopes', {}).get(identity, {}).get('default_job_timeout')
               if identity in policy.get('legacy_imported', []) else
               _load_json(Path(realm_root) / "realm.json").get("default_job_timeout"))
    for v in (job.get("timeout"), default):
        try:
            n = float(v)
        except (TypeError, ValueError):
            continue
        if 0 < n < float('inf'):
            return int(n) if n.is_integer() else n
    return None


def _resolve_max_budget(realm_root: Path, agent: dict) -> Optional[float]:
    """Per-run spend ceiling in USD (--max-budget-usd): the agent's value, else the realm default,
    else None (uncapped). 0/blank means 'no cap'."""
    v = agent.get("max_budget_usd")
    if v in (None, ""):
        v = _load_json(Path(realm_root) / "realm.json").get("default_max_budget_usd")
    if isinstance(v, bool):
        raise ValueError("Invalid per-run dollar budget.")
    try:
        f = float(v)
    except (TypeError, ValueError):
        if v in (None, ""):
            return None
        raise ValueError("Invalid per-run dollar budget.")
    return f


def _disallowed_tools(realm_root: Path, agent: dict) -> list:
    """MCP tool patterns to withhold for this run — every capability this agent may NOT use.

    This is where the grant model stops being a description and starts being enforcement. It used
    to block only capabilities switched off for the whole realm, which meant an empty agent toolkit
    inherited everything; now an agent gets what it was granted, the coordinator gets the catalogue,
    and everything else is denied by name. See armada.capabilities for the rule and for what this
    can and cannot reach (MCP servers yes, skills no).
    """
    from . import capabilities
    return list(capabilities.execution_policy(realm_root, agent).denied_tools)


def _tool_grants(realm_root, agent_id, eng, use_tools):
    """Refresh grants at launch, including revocations made during context assembly."""
    policy = execution_policy(realm_root, agent_id) if use_tools else None
    eng.allowed_mcp_ids = policy.allowed_mcp_ids if policy else frozenset()
    eng.allowed_app_ids = frozenset()
    eng.native_filesystem_ids = policy.native_filesystem_ids if policy else frozenset()
    # Production adapters enforce MCP grants against their own effective inventory.
    # Catalogue IDs may be Claude-only display names, not executable Codex/Gemini
    # tool patterns. Do not transport those as individual tool restrictions.
    # Legacy injected adapters retain their existing denial contract.
    inventory_gated = isinstance(eng, EngineAdapter) and eng.name in ('claude', 'codex', 'gemini')
    if policy and inventory_gated:
        from .engine.mcp import server_id
        # An explicitly disabled alias also revokes its canonical grant. Translate
        # only to remove access; unknown catalogue names cannot create a grant.
        blocked = {server_id(t.removeprefix('mcp__')) for t in policy.denied_tools}
        eng.allowed_mcp_ids = frozenset(sid for sid in policy.allowed_mcp_ids
                                      if server_id(sid) not in blocked)
        from .capabilities import provider_policy, CapabilityPolicy
        translated = provider_policy(CapabilityPolicy(
            eng.allowed_mcp_ids, policy.denied_tools, policy.native_filesystem_ids,
            policy.provider_bindings, engine_scope=policy.engine_scope), eng.name)
        eng.allowed_mcp_ids = translated.allowed_mcp_ids
        eng.native_filesystem_ids = translated.native_filesystem_ids
        eng.allowed_app_ids = translated.allowed_app_ids
    denied = list(policy.denied_tools) if policy and not inventory_gated else []
    if use_tools and getattr(eng, "name", "") == "claude":
        try:
            denied += claude_denials(realm_root, Path(realm_root) / "agents" / agent_id)
        except OSError as exc:
            raise CapabilityPolicyError("Cannot establish Claude memory restrictions; run blocked.") from exc
    return denied


def _record_used_capabilities(realm_root: Path, tool_names) -> None:
    """Ensure every MCP capability an agent actually used shows up in the REALM's list, keyed by its
    real server name. Best-effort; never breaks a run.

    Realm level and only realm level. A capability discovering itself mid-run must not also grant
    itself to the agent that tripped over it — that would make "first use wins" a way around the
    grant model, and the owner would learn about it only by noticing a new row. Discovery adds to
    the catalogue; granting stays a decision.
    """
    from . import util
    servers = []
    for nm in (tool_names or []):
        m = re.match(r"mcp__([A-Za-z0-9_.\-]+)__", str(nm or ""))
        if m and m.group(1).startswith(('armada_setup_', 'armada_managed', 'armada_files_')):
            continue  # Invocation-local host tools are not realm connectors.
        # Provider applications are system dependencies, not user connectors. Earlier
        # discovery created a phantom `codex` connector from this tool namespace.
        if m and m.group(1).lower() not in ("claude", "codex", "codex_apps", "gemini") and m.group(1) not in servers:
            servers.append(m.group(1))
    if not servers:
        return
    try:
        rp = Path(realm_root) / "realm.json"
        with util.file_lock(rp):
            js = _load_json(rp)
            conns = js.setdefault("toolkit", {}).setdefault("connectors", [])
            have = {str(c.get("id") or "").lower() for c in conns} | {str(c.get("name") or "").lower() for c in conns}
            from .engine.mcp import registration_id, server_id
            have |= {alias.lower() for c in conns for alias in
                     (registration_id(c.get("id", "")), server_id(c.get("id", ""))) if c.get("id")}
            from .connector_registry import policy_bindings
            have |= {actual.lower() for c in conns for _, _, actual in policy_bindings(c) if actual and not actual.startswith('app:')}
            added = False
            for srv in servers:
                if srv.lower() in have:
                    continue
                conns.append({"id": srv, "name": srv, "icon": "cap-connector", "scope": "MCP server (Claude)",
                              "status": "connected", "source": "3p", "discovered": True,
                              "runs": "service", "touch": ["network"]})
                have.add(srv.lower())
                added = True
            if added:
                util.write_json_atomic(rp, js)
    except Exception:  # noqa — auto-discovery must never break the turn
        log.exception("record used capabilities failed")


def _model_label(realm_root: Path, agent: dict, job: dict | None = None) -> str:
    """The human model label used for context sizing (job override → agent → realm default)."""
    m = (job or {}).get("model") or agent.get("model")
    if not m:
        m = _load_json(Path(realm_root) / "realm.json").get("default_model")
    return m or ""


def _compact_threshold(realm_root: Path, agent: dict, job: dict | None = None) -> int:
    return model.compaction_threshold_chars(_model_label(realm_root, agent, job))


def _host_preamble(realm_root: Path) -> str:
    """Runtime/host parity: tell the agent the real environment so prompts written for another
    runtime (e.g. the Cowork sandbox) resolve here. Provider- and host-aware, ~60 tokens."""
    import platform, datetime
    osname = "Windows" if os.name == "nt" else platform.system()
    py = "python" if os.name == "nt" else "python3"
    ws = workspace.root(realm_root)
    # Naming the root and the token together is what keeps jobs portable: an agent writing a new
    # job prompt has to know the token exists, or it bakes today's drive letter into next year's job.
    ws_line = (f"- Your workspace root is `{ws}`. In any job prompt you WRITE, refer to it as "
               f"`{{workspace}}` (ARMADA expands it at run time) so the job still works if this "
               f"realm moves to another machine. Use the real path in commands you run now.\n"
               if ws else "")
    return ("[ARMADA runtime — read first]\n"
            f"- Host OS: {osname}. Today: {datetime.date.today().isoformat()}. Run Python as `{py}`.\n"
            f"- This realm's folder: {realm_root}\n"
            + ws_line +
            "- You run under ARMADA on the user's own machine (not the Cowork sandbox). Any "
            "`/sessions/<...>/mnt/Work` path in the instructions is a sandbox artifact that DOES NOT "
            "EXIST here — use the absolute native path given alongside it (e.g. `D:\\Work\\...`).\n"
            + ("- In the Bash tool on Windows, quote Windows paths or use forward slashes "
               "(`\"D:\\Work\\...\"` or `/d/Work/...`); UTF-8 is already set, so Python Unicode output "
               "won't crash.\n" if os.name == "nt" else ""))


def _jobs_capability(agent_dir: Path) -> str:
    """The self-service job-proposal contract, addressed to THIS agent (absolute pending path)."""
    pend = str(Path(agent_dir) / "jobs" / "_pending")
    return (
        "[Creating scheduled jobs — you can do this yourself]\n"
        "- When the owner asks you to set up / schedule / create a job, DO NOT inspect the realm, "
        "list folders, or look for how jobs are registered — the contract below is complete and "
        "authoritative. Just write ONE file with your Write tool. Do not use Bash/PowerShell for this.\n"
        f"- Write it to: {pend}\\<slug>.json  (this `_pending` folder is inside your own agent "
        "folder — create it if it doesn't exist; `./jobs/_pending/<slug>.json` relative to your "
        "working directory is the same place).\n"
        "- To CHANGE an existing job, copy its full JSON to your own _pending folder with the SAME id, then edit that proposal. Never edit the live jobs/<id>.json: that invalidates approval and holds the job. The approved version keeps running until the owner reviews the field-by-field diff and approves.\n"
        "- You may propose changes to another agent's existing job only when allowed in your agent Settings (enabled by default for owner-appointed coordinators). Put target_agent in the proposal, and still write it in YOUR OWN _pending folder. Only the owner can approve changes.\n"
        "- Multi-time cron schedules run at each scheduled time. Overlapping starts are skipped; missed times catch up only at the most recent eligible time.\n"
        "- File contents (JSON):\n"
        "    {\n"
        "      \"id\": \"<lowercase-kebab-slug>\",   // also the file name\n"
        "      \"name\": \"Human Readable Name\",\n"
        "      \"kind\": \"agent\",                   // \"agent\" = you run a prompt; \"command\" = run a shell/Python command\n"
        "      \"allow_tools\": true,                 // REQUIRED for agent jobs: explicitly true or false\n"
        "      \"prompt\": \"what you should do on each run\",   // for kind:agent\n"
        "      \"run\": \"python foo.py\",            // instead of prompt, for kind:command\n"
        "      \"schedule\": \"daily 09:00\"          // or a 5-field cron like \"0 9 * * 1-5\", or \"manual\"\n"
        "    }\n"
        "- Schedule grammar: \"daily HH:MM\", \"mon-fri HH:MM\", \"mon,wed,fri HH:MM\", \"sat HH:MM\", a "
        "standard 5-field cron, or \"manual\". Prefer kind:agent unless a deterministic command is "
        "genuinely needed.\n"
        "- Agent jobs and inbox tasks have no default wall-clock time limit. timeout is an OPTIONAL "
        "positive number of seconds. Omit it unless the owner wants a ceiling; a realm default_job_timeout "
        "still applies when configured. Inactivity supervision can stop a silent engine. "
        "Fallback, API spending and critical priority are owner-approved controls, not agent permissions.\n"
        "- Optional start conditions: requires_connectors is a list of already-granted connector IDs; "
        "start_deadline_minutes defaults to 90. start_window is {from: HH:MM, until: HH:MM} in the realm timezone. "
        "after is a list of {agent, job, outcome: [ok, warn], max_age_minutes: 60}. Waiting holds no provider slot. "
        "on_window_end defaults to fail; run_anyway permits unmet job dependencies, never missing required connectors. "
        "retry_backoff_seconds supplies up to three delays, one per retry. fallback_job is {agent, job}; "
        "only enabled, approved jobs may be fallbacks and existing replay safeguards still apply. "
        "A command job may name owner-configured secrets (names only) and reads ARMADA_SECRET_NAME. Never handle the value. "
        "coordinator_may_start defaults false; when the owner opts in, a coordinator may use start_approved_job "
        "with IDs and a reason, subject to per-job (default 2) and realm (default 6) daily caps. "
        "All these controls are sealed by owner approval; proposing them does not grant them.\n"
        "- Every agent job MUST set allow_tools to the JSON boolean true or false. Missing values "
        "are rejected. Draft true when reading/writing files or using shell, web, connectors, "
        "Telegram or inbox; use false only for text-only work. Tools remain limited to the "
        "owner's existing grants. The owner reviews this choice before approval.\n"
        "- The job is a PROPOSAL: it appears on the owner's Jobs page for approval and only runs "
        "AFTER they approve it — you cannot enable it yourself; only explicitly opted-in coordinator starts use the setup tool. After writing the file, tell "
        "the owner you've proposed \"<name>\" and it's awaiting their approval on the Jobs page.\n"
        "- Whether a proposal is still pending, was approved, or was rejected is given to you in the "
        "'Your scheduled jobs — current status' snapshot below — treat that as ground truth and never "
        "guess from this conversation's history (a proposal you made earlier may already be approved "
        "or rejected). The owner approves/rejects proposals on the Jobs page; you can't, and you must "
        "not offer to delete or clean up proposal files yourself.\n")


def _say(*parts) -> None:
    """print() that can't take a run down.

    A run's console output is diagnostics, never the work. But these lines contain '─', '·' and '→',
    and stdout on Windows is often cp1252 — a pipe, a redirected file, an inherited handle from
    whatever launched us. Printing a 60-character rule then raised UnicodeEncodeError *after* the
    agent had finished successfully, so a completed task was reported as a failure.

    Falls back to an ASCII-safe rendering rather than staying silent, so a real console still gets
    something readable.
    """
    msg = " ".join(str(p) for p in parts)
    try:
        if sys.stdout is None:
            return
        print(msg)
    except UnicodeEncodeError:
        try:
            enc = getattr(sys.stdout, "encoding", None) or "ascii"
            print(msg.encode(enc, "replace").decode(enc, "replace"))
        except Exception:  # noqa
            log.debug('_say: failed; ignored', exc_info=True)
    except Exception:  # noqa — a closed or broken stream is not a reason to fail a job
        log.debug('_say: failed; ignored', exc_info=True)


def _thread_href(agent_id: str, thread: str = "main") -> str:
    """Where to go to read what a run produced — the agent's thread."""
    import urllib.parse as _up
    return (f"/agent/{_up.quote(str(agent_id), safe='')}/threads"
            f"?thread={_up.quote(str(thread or 'main'), safe='')}")


def _took(seconds) -> str:
    try:
        s = int(float(seconds))
    except (TypeError, ValueError):
        return ""
    if s < 60:
        return f"{s}s"
    return f"{s // 60}m {s % 60:02d}s"


def _note(headline: str, subject: str = "", rows=()) -> tuple:
    """(title, body) for any notification: a headline, who or what it's about, then labelled rows.

    One shape for everything ARMADA tells you. The body is the entire message on Telegram and on a
    desktop toast — there's no page to click through to — so "Needs your approval / x" was, fairly,
    useless. Blank rows are dropped rather than printed empty."""
    title = f"{headline} · {subject}" if subject else headline
    body = "\n".join(f"{k}: {v}" for k, v in rows if str(v or "").strip())
    return title, body


def _cadence_text(job: dict) -> str:
    """A schedule in words. Deliberately a small local reader rather than the UI's full humaniser:
    that lives in the web layer, and the runner shouldn't drag the whole UI in to write a sentence."""
    cron = str(job.get("cron") or "").strip()
    if not cron:
        c = str(job.get("cadence") or "").strip()
        return c or "on demand (no schedule)"
    f = cron.split()
    if len(f) != 5:
        return f"cron: {cron}"
    mi, hh, dom, mon, dow = f
    at = f"{hh.zfill(2)}:{mi.zfill(2)}" if hh.isdigit() and mi.isdigit() else ""
    days = {"*": "every day", "1-5": "every weekday", "0": "Sundays", "1": "Mondays",
            "2": "Tuesdays", "3": "Wednesdays", "4": "Thursdays", "5": "Fridays", "6": "Saturdays"}
    if mon == "*" and dom == "*" and dow in days:
        return f"{days[dow]}{(' at ' + at) if at else ''}"
    if mon == "*" and dom.isdigit():
        return f"day {dom} of each month{(' at ' + at) if at else ''}"
    return f"cron: {cron}"


def _approval_note(agent_disp: str, agent_id: str, job: dict) -> tuple:
    """What the owner needs in order to decide without opening the app: which agent wants what,
    what kind of thing it is, when it would run, and what it would actually do."""
    kind = str(job.get("kind") or "").lower()
    if kind == "command" or job.get("run") or job.get("command"):
        what_it_does = job.get("run") or job.get("command") or ""
        if isinstance(what_it_does, list):
            what_it_does = " ".join(str(x) for x in what_it_does)
        type_label = "command job (runs a script — no agent, no tokens)"
    else:
        what_it_does = str(job.get("prompt") or "")
        type_label = "agent job (a prompt run on a schedule)"
    does = " ".join(str(what_it_does).split())[:280]
    return _note("Approval needed", agent_disp, (
        ("Job", job.get("name") or job.get("id") or "(unnamed)"),
        ("Proposed by", f"{agent_disp} ({agent_id})" if agent_disp != agent_id else agent_id),
        ("Type", type_label),
        ("Runs", _cadence_text(job)),
        ("Does", does or "(nothing specified)"),
        ("To decide", "Approvals in ARMADA — nothing runs until you say so"),
    ))


def _job_note(state: str, who: str, what: str, *, why: str = "", took=None,
              thread: str = "", agent_id: str = "") -> tuple:
    """One shape for every job notification: (title, body).

    These used to be assembled ad hoc at each call site, so a failure could arrive as nothing but
    "Marcus: job failed" and a bare exception class — no job name, no reason you could act on, and
    a different layout depending on which branch produced it. On Telegram, where there's no page to
    click through to, that's the whole message. Same fields, same order, every time; empty ones are
    dropped rather than printed blank."""
    labels = {"started": "Job started", "finished": "Job finished", "failed": "Job failed"}
    rows = [("Job", what), ("Agent", who)]
    if state == "failed":
        rows.append(("Why", (why or "no reason reported").strip()))
    elif why:
        rows.append(("Result", why.strip()))
    if took:
        rows.append(("Took", _took(took)))
    if thread:
        rows.append(("Thread", thread))
    if agent_id:
        rows.append(("Open", f"{agent_id} → {thread or 'main'}"))
    return _note(labels.get(state, "Job"), who, rows)


def _notify(realm_root, event: str, title: str, body: str = "", href: str = "") -> None:
    """Announce an event: archive it in the in-app feed and, if it warrants interrupting, raise a
    desktop notification too. Never raises, never blocks — a failure to notify must not disturb the
    run that triggered it."""
    try:
        from . import notify as _n
        _n.emit(realm_root, event, title, body, href)
    except Exception:  # noqa — notifications are strictly cosmetic
        swallowed(log, '_notify: failed; ignored')


def _cap_request_note(agent_disp: str, agent_id: str, req: dict) -> tuple:
    """What the owner needs to decide on a capability request without opening the app.

    The reason is the whole message — "Warren wants the filesystem extension" is not a decision,
    "Warren wants it to read the quarterly CSVs you asked about" is. So the reason is quoted as the
    agent gave it, and a request with no reason says so rather than looking like a formatting slip.
    """
    return _note("Capability requested", agent_disp, (
        ("Capability", req.get("name") or req.get("capability") or "(unnamed)"),
        ("Kind", str(req.get("kind") or "").rstrip("s") or "capability"),
        ("Asked by", f"{agent_disp} ({agent_id})" if agent_disp != agent_id else agent_id),
        ("In thread", req.get("thread") or "—"),
        ("Why", " ".join(str(req.get("reason") or "").split())[:280] or "(no reason given)"),
        ("If approved", f"{agent_disp} can use it from its next run. Until then it cannot."),
    ))


def _sync_cap_requests(realm_root, agent_id: str, thread: str = "") -> None:
    """Notice a capability the agent just asked for, and tell the owner.

    The agent writes the request file itself during its turn (same contract as a job proposal), so
    nothing here grants anything — it stamps the thread if the agent left it out and raises the
    approval. An unnoticed request is worse than no request: the agent has said it's blocked, told
    the owner it asked, and then nothing ever arrives.
    """
    try:
        from . import capabilities as _caps
        d = _caps.requests_dir(realm_root, agent_id)
        if not d.is_dir():
            return
        adir = Path(realm_root) / "agents" / agent_id
        disp = _load_json(adir / "agent.json").get("display") or agent_id
        for f in sorted(d.glob("*.json")):
            req = _load_json(f)
            if not req or req.get("notified"):
                continue
            if thread and not req.get("thread"):
                req["thread"] = thread      # the agent rarely knows its own thread name
            req["notified"] = True
            from . import util as _util
            _util.write_json_atomic(f, req)
            _notify(realm_root, "approval_needed",
                    *_cap_request_note(disp, agent_id, req), href="/skills")   # the Capabilities page
    except Exception:  # noqa — telemetry, never break a turn
        swallowed(log, '_sync_cap_requests: failed; ignored')


def _sync_proposals(realm_root, agent_id: str) -> None:
    """Best-effort: record 'proposed' ledger events for any job the agent just wrote to _pending."""
    try:
        from . import jobs as _jobs
        before = len(_jobs.status_for_agent(realm_root, agent_id).get("pending") or [])
        _jobs.sync_proposals(realm_root, agent_id)
        after = _jobs.status_for_agent(realm_root, agent_id).get("pending") or []
        if len(after) > before:                  # the agent just proposed something new
            newest = after[-1]
            # status_for_agent() summarises to {id, name}; the notification needs the proposal
            # itself — what it would run, and when — so read the pending file.
            adir = Path(realm_root) / "agents" / agent_id
            full = _load_json(adir / "jobs" / _jobs.PENDING / f'{newest.get("id")}.json') or newest
            disp = _load_json(adir / "agent.json").get("display") or agent_id
            _notify(realm_root, "approval_needed",
                    *_approval_note(disp, agent_id, full), href="/approvals")
    except Exception:  # noqa — telemetry, never break a turn
        swallowed(log, '_sync_proposals: failed; ignored')


def _jobs_status_text(realm_root: Path, agent_dir: Path) -> str:
    """A live, authoritative snapshot of this agent's own proposals (pending/approved/rejected),
    so it can answer accurately instead of guessing from the thread history."""
    try:
        from . import jobs as _jobs
        st = _jobs.status_for_agent(realm_root, Path(agent_dir).name)
    except Exception:  # noqa — never let a status read break a turn
        swallowed(log, '_jobs_status_text: failed; returning a fallback')
        return ""
    timing = ("(This snapshot reflects the state at the START of this turn. A proposal you write "
              "during this turn will not appear until your next turn — so if you just created one, "
              "do NOT conclude the pipeline is broken; trust that your Write succeeded.)")
    def fmt(items):
        return ", ".join(f'"{i["name"]}" ({i["id"]})' for i in items) if items else "none"
    if not (st["pending"] or st["approved"] or st["rejected"] or st.get("history")):
        return ("[Your scheduled jobs — current status] No proposals of yours are on record yet. "
                + timing + "\n")
    lines = ["[Your scheduled jobs — current status, authoritative]",
             f"- Awaiting the owner's approval now: {fmt(st['pending'])}.",
             f"- Approved and now live: {fmt(st['approved'])}.",
             f"- Rejected by the owner: {fmt(st['rejected'])}."]
    hist = st.get("history") or []
    if hist:
        lines.append("- Recent event trail (newest first): "
                     + "; ".join(f'"{h["name"]}" ({h["id"]}) {h["event"]}' + (f' {h["ts"]}' if h.get("ts") else "")
                                 for h in hist) + ".")
    lines.append("Use ONLY this record when talking about your proposals; it is ground truth. " + timing)
    return "\n".join(lines) + "\n"


_CAP_LABELS = [("connectors", "Connectors (remote services)"),
               ("extensions", "Extensions (local tools)"),
               ("skills", "Skills"), ("plugins", "Plugins")]


def _cap_lines(inv: dict) -> list:
    out = []
    for key, label in _CAP_LABELS:
        names, seen = [], set()
        for it in inv.get(key) or []:
            n = (it.get("name") or it.get("id") or "").strip()
            if n and n.lower() not in seen:
                if (it.get("permission") or "").lower() == "ask":
                    n += " (propose to the owner and get approval before using)"
                names.append(n)
                seen.add(n.lower())
        if names:
            out.append(f"- {label}: {', '.join(names)}")
    return out


def _capabilities_context(realm_root: Path, agent_dir: Path, engine: str | None = None) -> str:
    """What this agent has, what else the realm has, and how to ask for the difference.

    Two lists, never one. An agent shown a single merged inventory will reach for anything on it,
    and then a denial arrives as a tool error it can't interpret — so it retries, or invents a
    workaround, or reports a failure that reads like a bug. Naming the second list as *not yours,
    ask for it* turns the same situation into a decision the owner gets to make, which is the whole
    point of granting capabilities one at a time.
    """
    from . import capabilities
    agent = _load_json(Path(agent_dir) / "agent.json")
    try:
        mine = capabilities.usable(realm_root, agent)
        others = capabilities.requestable(realm_root, agent)
    except Exception:  # noqa
        swallowed(log, '_capabilities_context: failed; returning a fallback')
        return ""

    # Granted but not reachable on the engine this turn runs on (capreach). Listed separately and
    # with the reason, so a job that needs one says exactly why instead of reporting a vague
    # connection failure — and the agent doesn't waste the run reaching for a withheld tool.
    blocked, eng = [], engine or ""
    if eng:                               # a real provider turn; test engines have no reach
        try:
            from . import capreach
            blocked = capreach.impact(realm_root, agent, eng)
        except Exception:  # noqa — the context must never be the thing that fails a run
            swallowed(log, '_capabilities_context: reach check failed; listing grants as usable')
            blocked = []
    if blocked:
        gone = {(b["kind"], b["id"].lower()) for b in blocked}
        mine = {k: [c for c in (v or []) if (k, str(c.get("id") or c.get("name") or "").lower()) not in gone]
                for k, v in mine.items()}

    mine_lines, other_lines = _cap_lines(mine), _cap_lines(others)
    if not mine_lines and not other_lines and not blocked:
        return ""

    out = []
    if mine_lines:
        out.append("[Your capabilities — review these against the request and use any that are relevant]")
        out += mine_lines
        out.append("If the request calls for one of these, use it (or say which one you'd use and why).")
    elif blocked:
        out.append("[Your capabilities]\n- None that work on the engine this run uses.")
    if blocked:
        from .capreach import LABEL
        out.append("")
        out.append(f"[Granted to you, but NOT available on {LABEL.get(eng, eng)}, the engine this run uses]")
        out += [f"- {b['name']}: {b['why']}" for b in blocked]
        out.append("Their tools are withheld on this engine. If the task needs one, do not improvise a "
                   "substitute: say which capability is unavailable and why, so the owner can switch "
                   "your model or move the connection.")
    elif not mine_lines:
        out.append("[Your capabilities]\n- None yet. You have not been granted any capability in "
                   "this realm.")

    if other_lines:
        me = Path(agent_dir).name
        req = Path(agent_dir) / capabilities.REQUESTS_DIR
        out.append("")
        out.append("[Also in this realm — you may NOT use these yet]")
        out += other_lines
        out.append(
            "These exist in the realm but are not yours. Do NOT attempt to use one: the tools are "
            "withheld, so trying wastes the run and tells you nothing.\n"
            "If one of them would genuinely help with the CURRENT task, ask for it: write "
            f"{req}\\<capability>.json containing "
            '{"capability": "<id or name exactly as listed>", "reason": "<one sentence on what '
            'you need it for, in this task>"}'
            f" (create the folder if needed), and say in your reply that you have asked the owner "
            f"to grant it. The owner approves or declines; if approved you will have it on your "
            f"next run. Ask only when the task actually needs it — a request the owner has to "
            f"read is a cost, and asking for things speculatively is how people stop reading them."
        )
    return "\n".join(out) + "\n"


def _norm_cap(s) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _capability_index(realm_root: Path, agent_dir: Path) -> list:
    """(kind, cap, keys) for each capability this agent may USE — for recognising which one a tool
    call exercised. `keys` are normalised id/name tokens.

    Indexed on what the agent is allowed, not on the whole catalogue, so the thread's "capabilities
    used" list reports the agent's own reach. A call to something ungranted shouldn't reach the
    engine at all (see _disallowed_tools); if one somehow does, it is better that it fails to match
    here and shows up as unaccounted for than that it is quietly filed as normal use.
    """
    from . import capabilities
    try:
        use = capabilities.usable(realm_root, _load_json(Path(agent_dir) / "agent.json"))
    except Exception:  # noqa
        swallowed(log, '_capability_index: failed; returning a fallback')
        return []
    idx = []
    for kind in capabilities.KINDS:
        for it in use.get(kind) or []:
            keys = {k for k in (_norm_cap(it.get("id")), _norm_cap(it.get("name"))) if len(k) >= 4}
            if keys:
                idx.append((kind, {"id": it.get("id", ""), "name": it.get("name") or it.get("id", ""),
                                   "description": it.get("description", "")}, keys))
    return idx


_WEB_TOOLS = {"websearch", "webfetch"}   # Claude's built-in web research (not an MCP/plugin)


def _match_capabilities(tool_name: str, tool_input, index: list) -> list:
    """Which capabilities a single tool call exercised. Real capability tools count: MCP tools
    (`mcp__<server>__…`), skill invocations, and Claude's built-in web research (WebSearch/WebFetch,
    surfaced as a 'built-in' capability) — NOT plumbing like Bash/Read/Write. Returns a list of
    (kind, cap). Empty for the common case where the agent used no capability at all."""
    name = tool_name or ""
    if name.lower() in _WEB_TOOLS:
        return [("builtin", {"id": "web-research", "name": "Web research",
                             "description": "Claude's built-in web search & fetch."})]
    probes = set()
    if name.startswith("mcp__"):
        parts = name.split("__")
        if len(parts) >= 2:
            probes.add(_norm_cap(parts[1]))                 # the MCP server slug
    elif name.lower() in ("skill", "skills") and isinstance(tool_input, dict):
        for v in (tool_input.get("skill"), tool_input.get("name"), tool_input.get("command")):
            if v:
                probes.add(_norm_cap(str(v)))
    probes = {p for p in probes if len(p) >= 4}
    hits = []
    for kind, cap, keys in index:
        if any(p == k or p in k or k in p for p in probes for k in keys):
            hits.append((kind, cap))
    return hits


# Default time limit for agent jobs and one-off tasks. Pass it explicitly so the limit
# stays the same regardless of the provider or whether its adapter streams the reply.
_DEFAULT_RUN_TIMEOUT = None


class _TurnCapture:
    """Records what a single agent turn produced: the files it wrote, and which of its declared
    capabilities it actually exercised.

    Both the chat path and the job path need this. Artefacts were previously captured only for
    chat, which is backwards: when the owner is sitting there they can see the file appear, and
    when a job runs at 03:00 the thread entry is the only account of what it left behind.

    Two sources, because neither alone is enough. The tool-event stream names the capabilities
    (the only place tool names exist) and catches Write/Edit. The before/after scan of the agent's
    folder catches everything else — a file written by Bash, or by a script the agent ran.
    """

    def __init__(self, realm_root, agent_dir, use_tools: bool, *, thread=None, provider="unknown"):
        self.realm_root = realm_root
        self.agent_dir = Path(agent_dir)
        self.use_tools = bool(use_tools)
        self.outputs: list[dict] = []
        self.caps: list[dict] = []
        self.tools: list = []
        self.stray: list = []          # files written outside the app root, for the run report
        self._seen: set = set()
        self._index = _capability_index(realm_root, agent_dir) if self.use_tools else []
        self._before = _fs_snapshot(self.agent_dir) if self.use_tools else {}
        self._thread = thread
        self._memory = MemoryAudit(realm_root, agent_dir, provider) if self.use_tools else None
        self.memory_report = None

    def _add_output(self, path: str) -> None:
        p = str(path)
        if not p or _is_internal_artifact(p, self.agent_dir) or (self._memory and self._memory.protects(p)):
            return
        if any(o["path"] == p for o in self.outputs):
            return
        rec = {"kind": "output", "name": os.path.basename(p), "path": p}
        # Mark, don't block. The boundary is a working agreement — the agent's own capabilities can
        # reach the whole machine — so the useful thing ARMADA can do is notice and say so, rather
        # than pretend to a veto it hasn't got. A stray file you know about is a filing problem; one
        # you don't is how a realm quietly stops being self-contained.
        try:
            from . import approot
            if approot.configured() and not approot.contains(p):
                rec["outside_root"] = True
                self.stray.append(p)
        except Exception:  # noqa — a failed check must not lose the artefact record
            swallowed(log, '_add_output: failed; ignored')
        self.outputs.append(rec)

    def on_event(self, ev) -> None:
        """Sniff one streamed engine event. Never raises — it sits directly in the event path, so
        a capture bug must not be able to kill the run it is only observing."""
        try:
            if self._memory:
                self._memory.observe(ev)
            if (ev or {}).get("kind") != "tool":
                return
            inp = ev.get("input") or {}
            name = ev.get("name")
            if name and not name.startswith("mcp__armada_managed__"):
                self.tools.append(name)
            if name in _OUT_TOOLS and not ev.get('is_error'):
                fp = inp.get("file_path") or inp.get("notebook_path") or inp.get("path")
                if fp:
                    self._add_output(str(fp))
            for kind, capd in _match_capabilities(name, inp, self._index):
                key = (kind, capd["id"] or capd["name"])
                if key not in self._seen:
                    self._seen.add(key)
                    self.caps.append({"type": kind, "id": capd["id"], "name": capd["name"],
                                      "description": capd.get("description", "")})
        except Exception:  # noqa — capture must never break the stream
            log.debug('on_event: failed; ignored', exc_info=True)

    def finish(self) -> "_TurnCapture":
        """Fold in files the event stream couldn't see, and register tools used as capabilities.

        Called in finally on every execution path. Memory observations never undo another writer.
        """
        if not self.use_tools:
            return self
        try:
            for p, mt in _fs_snapshot(self.agent_dir).items():
                if p not in self._before or self._before[p] < mt:
                    self._add_output(p)
        except Exception:  # noqa
            swallowed(log, 'finish: failed; ignored')
        try:
            _record_used_capabilities(self.realm_root, self.tools)   # used ⇒ listed (auto-discover)
        except Exception:  # noqa — telemetry must never break the turn
            swallowed(log, 'finish: failed; ignored')
        try:
            self.memory_report = self._memory.record(self._thread)
        except Exception:  # noqa — observation must preserve the engine's result/exception
            swallowed(log, 'Could not finish memory observation')
        return self


def _publish_boundary(realm_root: Path, agent_dir: Path) -> str:
    """Tell the agent where its own output belongs.

    A convention, not a cage, and the wording says so rather than bluffing: the capabilities an
    agent has can reach the whole machine, and a rule an agent could step over is better stated as
    the working agreement it is. What it buys is that everything a realm produces is in one place —
    findable, backed up together, and gone when the realm is deleted. Reading outside is normal
    work; writing outside is the thing that scatters a realm across a disk.
    """
    from . import approot
    root = approot.root()
    if not root:
        return ""
    return (
        "[Where your output goes]\n"
        f"- ARMADA's root folder on this machine is {root}. Everything this realm produces lives "
        f"inside it.\n"
        f"- Your own working folder is {agent_dir}. Write files you create — reports, data, logs, "
        f"scratch — there, or elsewhere under {root} if the owner names a specific place.\n"
        f"- Do NOT write outside {root}. Reading outside is fine when the task calls for it; "
        "writing outside scatters the realm across the disk, so it ends up un-findable, missing "
        "from a backup, and left behind when the realm is deleted.\n"
        "- If a task seems to require writing outside, say so and ask rather than doing it "
        "quietly. ARMADA records when a run writes outside the root, so it will be noticed.\n")


def _memory_boundary(agent_dir: Path) -> str:
    """State the write agreement without claiming an isolation guarantee the providers lack."""
    own = str(Path(agent_dir) / "memory")
    return (
        "[Memory boundaries — respect these]\n"
        f"- Your OWN memory folder is {own} (`./memory/` in your working dir). When the owner asks you "
        "to remember something, you MAY add a short Markdown note there — put `updated_by: "
        f"{Path(agent_dir).name}` and `updated: <YYYY-MM-DD>` in its frontmatter. Write ONLY inside this "
        "folder.\n"
        "- Do NOT edit the realm's System memory (memory/core-context.md), any realm-level memory, or "
        "another agent's memory. The System memory is auto-generated from the realm's real data and is "
        "rewritten on a schedule. ARMADA requests file-tool restrictions where supported and records "
        "memory change observations; this does not isolate shell or MCP writes. Respect the boundary "
        "with every tool.\n"
        "- To change realm-level facts (owner details, goals, the agent roster, the environment), don't "
        "edit memory — tell the owner so they change it at the source (Settings, Goals, Appoint). "
        "Propose; the owner disposes.\n")


def _tool_preamble(realm_root: Path, agent_dir: Path, engine: str | None = None) -> str:
    """Everything a tool-using turn should see before ARMADA's assembled core: host/path parity,
    the self-service job-proposal contract, a live status snapshot of this agent's proposals, the
    agent's capability inventory, and the write boundaries — memory, and where output belongs."""
    return (_host_preamble(realm_root) + "\n" + _jobs_capability(agent_dir)
            + _jobs_status_text(realm_root, agent_dir)
            + _inbox_capability(realm_root, agent_dir)
            + _capabilities_context(realm_root, agent_dir, engine)
            + _skill_registry_contract(agent_dir)
            + _publish_boundary(realm_root, agent_dir)
            + _memory_boundary(agent_dir))


def _skill_registry_contract(agent_dir: Path) -> str:
    """Every agent records where a skill it wrote or fetched came from.

    Injected rather than granted. A grantable skill would be the natural home for this, and it is
    the wrong one: a register only works if everybody keeps it, and one ungranted agent silently
    not filing anything leaves the owner with a list that looks complete and isn't.

    The text is read from the bundled system skill rather than written out here, so what the agent
    is told and what the owner reads on Capabilities > System are the same words, and both update
    when ARMADA does. If the bundle is missing this degrades to nothing at all — an agent that
    doesn't know to register is no worse than today, and a broken turn would be.
    """
    try:
        from . import sysskills
        it = sysskills.get_system_skill("skill-registry")
        if not it or not it.get("body"):
            return ""
        me = Path(agent_dir).name
        return ("\n[Recording a skill you write or fetch \u2014 this applies to every agent, always]\n"
                + str(it["body"]).replace("<your-agent-id>", me).strip() + "\n")
    except Exception:  # noqa — the preamble must never be the thing that fails a run
        swallowed(log, '_skill_registry_contract: failed; returning a fallback')
        return ""


def _inbox_capability(realm_root: Path, agent_dir: Path) -> str:
    """How this agent hands a task to a teammate — the delegation contract, addressed to THIS
    agent. Same shape as the job-proposal contract: write one file, no exploration needed."""
    try:
        from . import inbox
        if not inbox.enabled(realm_root):
            return ""
        me = Path(agent_dir).name
        mates = []
        adir = Path(realm_root) / "agents"
        if adir.is_dir():
            for d in sorted(p for p in adir.iterdir() if p.is_dir()):
                if d.name == me or inbox.accepts_from(realm_root, d.name) == "nobody":
                    continue
                nm = (_load_json(d / "agent.json") or {}).get("display") or d.name
                role = (_load_json(d / "agent.json") or {}).get("theme_role") or ""
                mates.append(f"{d.name} ({nm}{', ' + role if role else ''})")
        if not mates:
            return ""
        box = str(Path(realm_root) / "agents" / "<teammate>" / "inbox" / "pending")
        return (
            "\n[Asking a teammate to do something — you can do this yourself]\n"
            "- When a task belongs to another agent's expertise (they own the job, the data or the "
            "relationship), hand it to them instead of doing it yourself or explaining how.\n"
            f"- Teammates who accept tasks: {'; '.join(mates)}.\n"
            f"- Write ONE file with your Write tool to: {box}\\<slug>.json  (create the folder if "
            "it isn't there). Do not use Bash/PowerShell for this.\n"
            "- File contents (JSON):\n"
            "    {\n"
            "      \"id\": \"<lowercase-kebab-slug>\",      // also the file name\n"
            f"      \"from\": \"{me}\",\n"
            "      \"to\": \"<teammate-id>\",\n"
            "      \"ask\": \"what you want them to do, in full — they cannot see this conversation\",\n"
            "      \"context\": \"anything they need that they wouldn't already know\",\n"
            "      \"state\": \"pending\",\n"
            "      \"hops\": 1\n"
            "    }\n"
            "- Write the ask so it stands alone. They have their own context and history; they do "
            "NOT have yours.\n"
            "- They act on their own schedule (minutes to a day), not immediately. Tell the owner "
            "you've asked <teammate> to do it — don't wait for it or claim it's done.\n"
            "- Their answer comes back to your own inbox, and the owner sees the exchange.\n"
            "- Optional process_after / process_before JSON timestamps restrict when the recipient may start. "
            "Use ISO timestamps with an explicit UTC offset. See ARMADA system memory for timing rules.\n"
            "- Only delegate real work. Don't send acknowledgements, thanks, or 'just checking' "
            "messages: every one of them wakes an agent and spends the owner's subscription.\n")
    except Exception:  # noqa — the preamble must never break a run
        swallowed(log, '_inbox_capability: failed; returning a fallback')
        return ""


def run_job_prompt(realm_root, agent_id: str, prompt: str, thread: str = "main",
                   engine="auto", allow_tools: bool = True, label: str = "adhoc", inbox_message=None,
                   inbox_timing_override=False) -> dict:
    """Run a one-off prompt as this agent, through exactly the same path a scheduled job takes.

    Deliberately not a shortcut: reusing _run_job_inner means an inbox task gets the same context
    assembly, the same capability gating, the same guardrails and the same proposal handling as any
    other run. Delegated work must not be more privileged than work the agent does for its owner.
    """
    realm_root = Path(realm_root)
    job = {"id": label, "name": "Inbox task", "kind": "agent", "prompt": prompt}
    return _run_job_inner(realm_root, agent_id, label, engine, thread, allow_tools,
                          None, realm_root / "agents" / agent_id, None, job,
                          inbox_message=inbox_message, inbox_timing_override=inbox_timing_override)


def run_inbox(realm_root, agent_id: str, engine="auto") -> dict:
    """Act on whatever is waiting in one agent's inbox.

    Only ever called once a cheap file check has found mail, so no tokens are spent discovering an
    empty inbox. Each message is claimed (atomic rename) before the engine runs, so a restart
    mid-task can't replay it, and every outcome is reported back to the sender.
    """
    from . import inbox
    realm_root = Path(realm_root)
    from . import records
    try:
        agent = records.admit_agent(realm_root, agent_id)
    except (OSError, ValueError) as exc:
        return {"ok": False, "reason": "record-hold", "detail": str(exc), "handled": 0, "failed": 0}
    batch = inbox.next_batch(realm_root, agent_id)
    if not batch:
        return {"ok": True, "handled": 0}
    agent_dir = realm_root / "agents" / agent_id
    who = agent.get("display") or agent_id
    handled, failed = 0, 0
    access = None
    for msg in batch:
        ok_to_run, why = inbox.screen(realm_root, agent_id, msg)
        if not ok_to_run:
            # Rejected before any engine call — file it with the reason and tell the sender.
            claimed = inbox.claim(realm_root, agent_id, msg, for_execution=False)
            if claimed:
                inbox.complete(realm_root, agent_id, claimed, False, f"Not actioned: {why}.")
            continue
        if access is None:
            access = recipient_access(realm_root, agent_id, engine)
        if not access["ok"]:
            # Leave pending mail and cadence intact so a restored sign-in can run it next tick.
            return {**access, "handled": handled, "failed": failed}
        claimed = inbox.claim(realm_root, agent_id, msg)
        if not claimed:                     # someone else took it
            continue
        sender = claimed.get("from", "")
        _notify(realm_root, "inbox_task", f"{who} picked up a task from {sender}",
                str(claimed.get("ask", ""))[:200], _thread_href(agent_id, inbox.INBOX_THREAD))
        try:
            report = run_job_prompt(realm_root, agent_id, inbox.prompt_for(claimed),
                                    thread=inbox.INBOX_THREAD,
                                    engine=access["provider"] if isinstance(engine, (str, type(None))) else engine,
                                    allow_tools=True, label=f"inbox:{claimed.get('id')}", inbox_message=claimed)
            ok = (report or {}).get("status") == "ok"
            detail = (report or {}).get("summary") or ""
        except Exception as e:  # noqa — one bad task must not stop the rest of the batch
            swallowed(log, 'run_inbox: failed; recorded as an error')
            ok, detail = False, f"{type(e).__name__}: {e}"[:300]
        inbox.complete(realm_root, agent_id, claimed, ok, detail)
        handled += 1
        if not ok:
            failed += 1
            _notify(realm_root, "inbox_failed", f"{who} couldn't complete {sender}'s task",
                    detail[:200], _thread_href(agent_id, inbox.INBOX_THREAD))
    inbox.mark_checked(realm_root, agent_id)
    return {"ok": failed == 0, "handled": handled, "failed": failed}


def process_message_now(realm_root, agent_id: str, msg_id: str, engine="auto", *, timing_confirmation=None) -> dict:
    """Run one waiting message immediately, ignoring the agent's cadence.

    Cadence is a "how soon at the latest" promise; asking for it now is the owner overriding that,
    so it skips the wait but keeps every other rule — the message is still screened and still
    claimed before running, so this can't be used to bypass the hop limit or double-run a task.
    """
    from . import inbox
    realm_root = Path(realm_root)
    if not inbox.enabled(realm_root):
        return {"ok": False, "error": "Agent-to-agent tasks are switched off for this realm."}
    from . import records
    try:
        records.admit_agent(realm_root, agent_id)
    except (OSError, ValueError) as exc:
        return {"ok": False, "reason": "record-hold", "error": str(exc)}
    target = None
    for m in inbox._list(realm_root, agent_id, inbox.PENDING):
        if m.get("id") == msg_id:
            target = m
            break
    if not target:
        return {"ok": False, "error": "That message isn't waiting any more."}
    from . import inbox_timing
    try:
        constraints = inbox_timing.description(realm_root, target)
    except (OSError, ValueError) as exc:
        return {'ok': False, 'error': 'Invalid inbox timing: ' + str(exc)}
    override = bool(constraints and timing_confirmation == inbox_timing.confirmation(target))
    if constraints and not override:
        return {'ok': False, 'requires_timing_confirmation': True,
                'timing_confirmation': inbox_timing.confirmation(target),
                'warning': constraints + '\n\nProcess this task now, overriding these timing constraints?'}
    ok_to_run, why = inbox.screen(realm_root, agent_id, target, timing_override=override)
    if not ok_to_run:
        claimed = inbox.claim(realm_root, agent_id, target, for_execution=False)
        if claimed:
            inbox.complete(realm_root, agent_id, claimed, False, f"Not actioned: {why}.")
        return {"ok": False, "error": why}
    access = recipient_access(realm_root, agent_id, engine)
    if not access["ok"]:
        return {**access, "error": access["detail"]}  # existing Process now UI reads error
    claimed = inbox.claim(realm_root, agent_id, target, timing_confirmation=timing_confirmation if override else None)
    if not claimed:
        return {"ok": False, "error": "That message changed or was picked up. Reload it and try again."}

    def _go():
        agent = _load_json(realm_root / "agents" / agent_id / "agent.json") or {}
        who = agent.get("display") or agent_id
        try:
            report = run_job_prompt(realm_root, agent_id, inbox.prompt_for(claimed),
                                    thread=inbox.INBOX_THREAD,
                                    engine=access["provider"] if isinstance(engine, (str, type(None))) else engine,
                                    allow_tools=True,
                                    label=f"inbox:{claimed.get('id')}", inbox_message=claimed,
                                    inbox_timing_override=override)
            ok = (report or {}).get("status") == "ok"
            detail = (report or {}).get("summary") or ""
        except Exception as e:  # noqa
            swallowed(log, '_go: failed; recorded as an error')
            ok, detail = False, f"{type(e).__name__}: {e}"[:300]
        inbox.complete(realm_root, agent_id, claimed, ok, detail)
        if not ok:
            _notify(realm_root, "inbox_failed", f"{who} couldn't complete that task",
                    detail[:200], _thread_href(agent_id, inbox.INBOX_THREAD))
    # Off the request thread: an agent turn takes far longer than a click should wait.
    threading.Thread(target=_go, daemon=True).start()
    return {"ok": True, "started": True}


def dispatch_inboxes(realm_root, engine="auto") -> dict:
    """One pass across every agent. The expensive part happens only where mail is actually
    waiting — everything else is a directory listing."""
    from . import inbox
    realm_root = Path(realm_root)
    if not inbox.enabled(realm_root):
        return {"ok": True, "checked": 0, "handled": 0, "skipped": "disabled"}
    adir = realm_root / "agents"
    checked = handled = failed = 0
    blocked = []
    if not adir.is_dir():
        return {"ok": True, "checked": 0, "handled": 0, "failed": 0}
    for d in sorted(p for p in adir.iterdir() if p.is_dir()):
        aid = d.name
        checked += 1
        if not inbox.has_mail(realm_root, aid):      # free
            continue
        from . import records
        try:
            records.admit_agent(realm_root, aid)
        except (OSError, ValueError) as exc:
            blocked.append({"agent": aid, "reason": "record-hold", "detail": str(exc)})
            continue
        if not inbox.due(realm_root, aid):           # its cadence hasn't elapsed yet
            continue
        r = run_inbox(realm_root, aid, engine=engine)
        handled += int(r.get("handled") or 0)
        failed += int(r.get("failed") or 0)
        if r.get("reason"):
            blocked.append({"agent": aid, **r})
    # Keep delivery counts separate from task outcomes. System upkeep reports failed tasks and
    # blocked recipients explicitly; a missing sign-in never consumes pending mail.
    return {"ok": not blocked, "checked": checked, "handled": handled, "failed": failed,
            "blocked": blocked}


def _write_report(agent_dir: Path, agent_id: str, report: dict) -> Path:
    runs = agent_dir / "runs"
    runs.mkdir(exist_ok=True)
    f = runs / f"{agent_id}.jsonl"
    from . import util
    # Concurrent jobs/chats share an agent's ledger. Large UTF-8 records may span
    # multiple writes; serialize the whole append, including flush, across processes.
    with util.file_lock(f, validate_state=False):
        with f.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(report, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    return f


def _run_command(realm_root: Path, agent_id: str, job_id: str, job: dict, agent_dir: Path) -> dict:
    """Deterministic job: run a shell command / script, capture status+output. No engine, no tokens.
    This is what runs deterministic scripts, data collection and report delivery."""
    from . import util
    util.assert_realm_writable(agent_dir / "agent.json")
    from . import records
    records.admit_agent(realm_root, agent_id)
    records.validate(job, "job", job_id)
    from . import run_policy
    try:
        run_policy.verify_job(realm_root, agent_id, {**job, 'id': job_id})
    except ValueError as exc:
        raise CapabilityPolicyError(str(exc)) from exc
    from .job_access import identity, fingerprint
    seal=run_policy._read().get('jobs',{}).get(identity(realm_root,agent_id,job_id))
    if seal and seal != fingerprint(job):
        raise CapabilityPolicyError('Job instructions or run controls changed after approval. Review the job before running commands.')
    cmd = job.get("run") or job.get("command", "")
    if not cmd:
        raise SystemExit(f"ARMADA: command job '{job_id}' has no 'run' field")
    # cwd defaults to the realm root (the cabinet scripts assume D:\Work\Hand-relative paths).
    cwd = job.get("cwd")
    cwd = str((realm_root / cwd) if cwd and not Path(cwd).is_absolute() else (cwd or realm_root))
    timeout = int(job.get("timeout", 300))
    argv = cmd if isinstance(cmd, list) else shlex.split(cmd, posix=(os.name != "nt"))
    # Force UTF-8 in the child: captured stdout is a pipe, so Windows defaults it to cp1252 and
    # any script that prints Unicode (─, ⚡, €, …) dies with UnicodeEncodeError. The cabinet's
    # scripts all print Unicode, so this makes them survive capture. Job env overrides last.
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    # Make `python -m armada ...` work from a command job. Python only puts the CURRENT directory on
    # sys.path, and a command job runs in the realm (or a job-specified cwd), not in ARMADA's source
    # tree — so a job invoking ARMADA's own CLI died with "No module named armada" unless the
    # package happened to be pip-installed into the interpreter it named. ARMADA knows where it
    # lives; saying so costs nothing and removes a class of failure that looks like a broken venv.
    _pkg_root = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join(
        [p for p in (_pkg_root, os.environ.get("PYTHONPATH", "")) if p])
    env.update({str(k): str(v) for k, v in (job.get("env") or {}).items()})
    from . import command_secrets
    secret_env = command_secrets.environment(realm_root, agent_id, job)
    env.update(secret_env)
    import uuid
    from . import job_results, job_access
    run_id = uuid.uuid4().hex
    env["ARMADA_RUN_ID"] = run_id
    grant = job_access.grant_for(realm_root, agent_id, job)
    checks = job_access.expanded_checks(realm_root, grant.checks)
    result_job = job_results.requirements(job, checks)
    t0 = time.time()
    from .engine.process import supervise_command
    from .execution import RunSession
    from .job_history import thread_name
    context = RunContext.capture(realm_root, agent_id, thread_name(job_id), run_id=run_id)
    with RunSession(context) as session:
        from .access_policy import load as load_access_policy
        from .policy_tools import PolicyAudit
        from .engine.process import ProcessResult
        audit = PolicyAudit(realm_root, agent_id)
        try:
            policy = load_access_policy(realm_root, agent_id)
            if policy.scoped:
                audit.refuse(tool='shell', reason='Shell commands cannot be confined to this agent’s write scope.')
                result = ProcessResult(error='Shell is disabled for agents with a write scope or realm read-only paths.')
            else:
                from . import execution_admission
                try:
                    with execution_admission.scope(context, 'command',
                            background=True,
                            cancelled=lambda: session.active.cancelled,
                            on_cancel=lambda: RunSession.cancel(context.key)):
                        policy = load_access_policy(realm_root, agent_id)
                        if policy.scoped:
                            audit.refuse(tool='shell', reason='Shell cannot be confined to this write scope.')
                            result = ProcessResult(error='Shell is disabled for this write scope.')
                        else:
                            audit.offer(['shell'])
                            result = supervise_command(argv, cwd=cwd, timeout=timeout, env=env, on_proc=session.bind)
                except execution_admission.Cancelled as exc:
                    result = ProcessResult(error=str(exc), cancelled=True)
        except CapabilityPolicyError as exc:
            result = ProcessResult(error=str(exc))
    out = command_secrets.redact(result.stdout.strip(), secret_env.values())
    err = command_secrets.redact(result.stderr.strip(), secret_env.values())
    if result.error:
        err = (err + "\n" + command_secrets.redact(result.error, secret_env.values())).strip()
    ok = result.returncode == 0 and not result.error
    rc = result.returncode if result.returncode is not None else -1
    timed_out = result.timed_out
    cancelled = result.cancelled
    dur = round(time.time() - t0, 2)
    ts = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    # On failure the useful line is in stderr, even when the script also printed to stdout — taking
    # stdout's last line first meant a crashed job reported its last bit of progress as its summary.
    def _tail(s, n=2):
        lines = [ln for ln in (s or "").splitlines() if ln.strip()]
        return " · ".join(lines[-n:])[:300]
    tail = (_tail(err) or _tail(out)) if not ok else (_tail(out, 1) or _tail(err, 1))
    if not ok and rc not in (0, -1) and "exit code" not in tail.lower():
        tail = f"{tail} (exit code {rc})" if tail else f"exited with code {rc}"
    report = {"ts": ts, "agent": agent_id, "task": job_id, "kind": "command",
              "cmd": cmd if isinstance(cmd, str) else " ".join(cmd),
              "status": "ok" if ok else "error", "returncode": rc, "duration_s": dur,
              "summary": tail}
    from .job_history import save_transcript
    report["run_id"] = run_id
    from .job_triggers import report_fields
    report.update(report_fields(job))
    report['access_audit'] = audit.report()
    report['operational_warnings'] = report['access_audit']['warnings']
    if job.get("_retry_series"):
        report["retry"] = job["_retry_series"]
    report["result"] = job_results.evaluate(out, run_id=run_id, job=result_job,
        root=realm_root, started=t0, runtime_execution="cancelled" if cancelled else "timed_out" if timed_out else "completed" if ok else "failed",
        runtime_error=err if not ok else "", roots=grant.roots, checks=checks)
    if job.get("capture_tools"):
        from .tool_capture import ToolCapture
        capture = ToolCapture(realm_root, job, job_id, run_id, "command", False, agent_id)
        capture.finish()
        capture.audit(report["result"])
        report["capture"] = capture.report()
    report["status"] = job_results.status(report["result"])
    report["app_errors"] = report["result"]["app_errors"]
    report["summary"] = job_results.label(report["result"]) + (": " + tail if tail else "")
    text = job_results.original_answer(out)
    try:
        report["output_file"] = save_transcript(agent_dir, report["run_id"], {
            "content": text, "raw_final_answer": out, "stderr": err,
            "app_errors": report["app_errors"]})
    except OSError:
        log.exception("Could not save command output; retaining it in the report")
        report["output"] = text
    f = _write_report(agent_dir, agent_id, report)
    _say(f"ARMADA run · {agent_id}/{job_id} · kind=command · {'OK' if ok else 'ERROR'} "
          f"(rc={rc}) · {dur}s")
    _say("─" * 60)
    _say(out or err or "(no output)")
    _say("─" * 60)
    _say(f"run-report → {f}")
    return report


def _result_status(result):
    return "ok" if result.ok else ("stopped" if getattr(result, "cancelled", False) else "error")


def _failed_output(result, partial=""):
    text = result.output or partial
    why = (result.error or "").strip() or "The run ended without producing a reply."
    # Providers can return the same refusal as both reply text and the terminal error.
    if text.strip() == why:
        return text
    return (text + "\n\n" if text else "") + why


def chat(realm_root, agent_id: str, thread: str, message: str,
         engine: EngineAdapter | str = "mock", allow_tools: bool = False) -> dict:
    """Compatibility entry point for one coordinator-owned plain chat turn (including Telegram)."""
    from .execution import TurnCoordinator, TurnRequest
    return TurnCoordinator(TurnRequest(RunContext.capture(realm_root, agent_id, thread),
                           message, engine, allow_tools)).run()


def _save_images(agent_dir: Path, thread: str, images: list) -> list[dict]:
    """Decode data-URL images from the composer to files under the thread.
    Returns [{"path": abs, "file": basename, "name": original}] for saved images."""
    import base64
    out = []
    if not images:
        return out
    d = agent_dir / "threads" / thread / "attachments"
    d.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    for i, im in enumerate(images):
        data = str(im.get("data", ""))
        if "," in data and data.startswith("data:"):
            head, b64 = data.split(",", 1)
            ext = "png"
            if "image/" in head:
                ext = head.split("image/", 1)[1].split(";", 1)[0][:5] or "png"
            try:
                raw = base64.b64decode(b64)
            except Exception:  # noqa
                swallowed(log, '_save_images: failed; skipping this one')
                continue
            name = im.get("name") or f"image-{i}.{ext}"
            safe = "".join(c for c in name if c.isalnum() or c in "-_.") or f"image-{i}.{ext}"
            p = d / f"{stamp}-{i}-{safe}"
            if not p.suffix:
                p = p.with_suffix("." + ext)
            try:
                p.write_bytes(raw)
                out.append({"path": str(p), "file": p.name, "name": name})
            except Exception:  # noqa
                swallowed(log, '_save_images: failed; ignored')
    return out


def chat_stream(realm_root, agent_id: str, thread: str, message: str, on_event,
                engine: EngineAdapter | str = "auto", allow_tools: bool = False, on_proc=None,
                images: list | None = None, files: list | None = None, context: RunContext | None = None,
                session=None, *, development=None) -> dict:
    """Compatibility streaming entry point; the coordinator owns persistence and cleanup."""
    from .execution import TurnCoordinator, TurnRequest
    expected = RunContext.capture(realm_root, agent_id, thread)
    if context is not None and (context.realm != expected.realm or context.agent != agent_id or context.thread != thread):
        raise ValueError("Run context does not match the requested realm, agent and thread.")
    return TurnCoordinator(TurnRequest(context or expected, message, engine, allow_tools,
        images=tuple(images or ()), files=tuple(files or ()), development=development),
        on_event=on_event, on_proc=on_proc, session=session).run()


def run_job(realm_root, agent_id: str, job_id: str, engine: EngineAdapter | str = "mock",
            thread: str = "main", allow_tools: bool = False, *, trigger=None, override_reason='') -> dict:
    from . import util
    lock = Path(realm_root) / 'agents' / agent_id / 'runs' / '.invocations' / f'{job_id}.json'
    from . import records, execution_admission
    from .job_history import thread_name
    job = records.read(Path(realm_root) / 'agents' / agent_id / 'jobs' / f'{job_id}.json', 'job')
    command = job.get('kind') == 'command' or job.get('run') or job.get('command')
    if command:
        resource = 'command'
    elif isinstance(engine, (str, type(None))):
        resource = engine_for(realm_root, agent_id, job, override=engine)
    else:
        resource = getattr(engine, 'name', 'unknown')
    context = RunContext.capture(realm_root, agent_id, thread_name(job_id))
    # Never hold an invocation lock while queued behind its already-admitted scheduler
    # ticket: that worker needs this same lock to complete and release conversation capacity.
    with execution_admission.scope(context, resource, background=True):
        with util.file_lock(lock, timeout=.05):
            extras = {}
            if trigger:
                extras['trigger'] = trigger
            if override_reason:
                extras['override_reason'] = override_reason
            report = _run_job_series(realm_root, agent_id, job_id, engine, thread, allow_tools,
                                     **extras)
    # Release provider and invocation capacity before requesting the alternate job.
    if job.get('fallback_job'):
        from . import job_triggers
        try:
            job_triggers.fallback(realm_root, agent_id, job, report)
        except (ValueError, OSError) as exc:
            _notify(realm_root, 'job_failed', 'Fallback could not start', str(exc))
    return report


def _run_job_series(realm_root, agent_id, job_id, engine, thread, allow_tools, *, trigger=None, override_reason=''):
    realm_root = Path(realm_root)
    agent_dir = realm_root / "agents" / agent_id
    job_path = agent_dir / "jobs" / f"{job_id}.json"
    from . import realmops, util, updater
    with updater.admission_lock(), realmops.lifecycle_lock(realm_root):
        if updater.installed() and updater.apply_requested():
            raise util.StateError("ARMADA is restarting to update. New jobs can start after it reopens.")
        realmops.assert_active(realm_root)
        from . import records
        job = records.read(job_path, "job") if job_path.exists() else {}
        if not job:
            raise SystemExit(f"ARMADA: no job '{job_id}' for agent '{agent_id}'")
        job.setdefault('id',job_id)  # Legacy files may use the filename as their identity.
        if override_reason:
            job['_prerequisite_override'] = override_reason
            from . import job_waits
            if not (trigger or {}).get('fallback_for'):
                job_waits.transition(realm_root, agent_id, job_id, 'started')
        if trigger:
            from . import job_access, run_policy, job_triggers
            if not job.get('enabled', True) or job_access.fingerprint(job) != trigger['fingerprint']:
                raise ValueError('The approved job changed while its requested run was queued.')
            run_policy.verify_job(realm_root, agent_id, job)
            if trigger.get('coordinator'):
                job_triggers.validate_coordinator(realm_root, agent_id, job, trigger['coordinator'])
            if trigger.get('fallback_for'):
                ready = job_triggers.prerequisites(realm_root, job, trigger)
                if ready['state'] != 'ready':
                    raise ValueError('Fallback prerequisites changed while queued: ' + ready.get('reason', 'not ready'))
                from . import job_waits
                job_waits.transition(realm_root, agent_id, job_id, 'started', request_id=trigger['id'])
            job['_trigger'] = trigger
            job_triggers._update(realm_root, trigger['id'], state='running')
        util.write_json_atomic(agent_dir / "runs" / ".running" / f"{job_id}.json",
                               {"owner_pid": os.getpid(), "invocation_owned": True,
                                "ts": datetime.datetime.now().astimezone().isoformat()})
    # Metadata here only labels notifications. Execution admission is owned by the coordinator.
    try:
        agent = _load_json(agent_dir / "agent.json") or {}
    except (OSError, ValueError):
        agent = {}
    if not isinstance(agent, dict):
        agent = {}  # Notification label only; admission still reads the original strictly.
    eng = None

    who = agent.get("display") or agent.get("name") or agent_id
    what = job.get("title") or job.get("name") or job_id
    from .job_history import thread_name
    thread = thread_name(job_id)
    import urllib.parse
    link = f"/agent/{urllib.parse.quote(agent_id, safe='')}/jobs?job={urllib.parse.quote(job_id, safe='')}"
    _t0 = time.time()
    _notify(realm_root, "job_started", *_job_note("started", who, what, thread=thread), href=link)
    try:
        from . import job_retries
        report = job_retries.execute(realm_root, agent_id, job_id, job,
            lambda attempt_job: _run_job_inner(realm_root, agent_id, job_id, engine,
                thread, allow_tools, eng, agent_dir, agent, attempt_job))
    except BaseException as e:  # noqa — tell the owner the job died, then let it propagate
        _notify(realm_root, "job_failed",
                *_job_note("failed", who, what, why=f"{type(e).__name__}: {e}"[:400],
                           took=time.time() - _t0, thread=thread), href=link)
        raise
    finally:
        _running_marker(agent_dir, job_id, False)
    _dur = (report or {}).get("duration_s") or (time.time() - _t0)
    if ((report or {}).get("status") == "ok"
            or (report or {}).get("result", {}).get("execution") == "completed"):
        _notify(realm_root, "job_finished",
                *_job_note("finished", who, what, why=(report.get("summary") or "")[:300],
                           took=_dur, thread=thread), href=link)
    else:
        # The summary IS the error for a failed run — the engine's message, or the script's last
        # line of stderr. Passing the job name instead (the old fallback) said nothing at all.
        _notify(realm_root, "job_failed",
                *_job_note("failed", who, what, why=(report or {}).get("summary") or "",
                           took=_dur, thread=thread), href=link)
    return report


def _run_job_inner(realm_root, agent_id, job_id, engine, thread, allow_tools,
                   eng, agent_dir, agent, job, *, inbox_message=None, inbox_timing_override=False) -> dict:
    """Keep the old job entry point; all model turns go through the shared coordinator."""
    if job.get("kind") == "command" or job.get("run") or job.get("command"):
        return _run_command(Path(realm_root), agent_id, job_id, job, agent_dir)
    from .execution import TurnCoordinator, TurnRequest
    context = RunContext.capture(realm_root, agent_id, thread)
    return TurnCoordinator(TurnRequest(context, job.get("prompt", ""),
                           engine, allow_tools or job.get("allow_tools") is True,
                           task=job_id, job=job, inbox_message=inbox_message,
                           inbox_timing_override=inbox_timing_override)).run()
