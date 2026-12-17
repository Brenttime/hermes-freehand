"""Freehand coding-harness tools for Hermes.

freehand_run    start a durable Freehand job on the caller's own model (systemd user unit)
freehand_status list jobs, or show one job's live progress
freehand_result final summary, usage and git changes of a job
freehand_stop   stop a running job
"""
from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
JOBS = Path(os.environ.get("FREEHAND_JOBS_DIR", Path.home() / ".local/state/hermes-freehand/jobs"))
DEFAULT_EFFORT = "high"
EFFORTS = {"none", "low", "medium", "high", "xhigh", "max"}


def _ok(**kw) -> str:
    return json.dumps({"success": True, **kw})


def _err(msg: str, **kw) -> str:
    return json.dumps({"success": False, "error": msg, **kw})


def _sh(*cmd: str, cwd: str | None = None, timeout: int = 20) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except Exception as e:  # noqa: BLE001
        return 1, str(e)


# ---------------------------------------------------------------- model mapping
def _effort_of(agent) -> str:
    rc = getattr(agent, "reasoning_config", None) or {}
    if isinstance(rc, dict):
        if rc.get("enabled") is False:
            return "none"
        e = str(rc.get("effort") or "").lower()
        if e in EFFORTS:
            return e
        if e == "minimal":
            return "low"
    return DEFAULT_EFFORT


def model_args(agent, model: str | None, provider: str | None, effort: str | None) -> tuple[list[str], dict, str]:
    """Freehand CLI args + env for the job; mirrors the calling agent unless overridden.
    Returns (args, env, description)."""
    a_model = model or getattr(agent, "model", None)
    a_prov = (provider or getattr(agent, "provider", None) or "").lower()
    base = getattr(agent, "base_url", None) or ""
    eff = (effort or _effort_of(agent)).lower()
    if eff not in EFFORTS:
        eff = DEFAULT_EFFORT
    env: dict = {}
    if provider in ("freehand-default", "default") or (agent is None and not model):
        return ["--effort", eff], env, f"freehand default config, effort {eff}"
    if a_prov in ("copilot", "github-copilot"):
        return (["--provider", "github-copilot", "--model", a_model, "--effort", eff], env,
                f"github-copilot {a_model}, effort {eff}")
    if a_prov == "copilot-acp":
        raise ValueError("caller uses copilot-acp; pass provider='github-copilot' and a model explicitly")
    if base and a_model:
        args = ["--provider", "openai-chat", "--api-base", base, "--model", a_model, "--effort", eff]
        key = getattr(agent, "api_key", None) or ""
        if key and key.lower() not in ("none", "dummy", "x", "no-key", "sk-no-key-required"):
            env["FREEHAND_JOB_API_KEY"] = key
            args += ["--api-key-env", "FREEHAND_JOB_API_KEY"]
        return args, env, f"openai-chat {base} {a_model}, effort {eff}"
    raise ValueError(f"can't map provider {a_prov!r} (no base_url); pass model/provider explicitly")


# ---------------------------------------------------------------- job helpers
def _job(job_id: str) -> Path | None:
    p = JOBS / job_id
    return p if job_id and p.is_dir() and p.parent == JOBS else None


def _unit(job_id: str) -> str:
    return f"freehand-{job_id}"


class _LiveActivity:
    """One atomic snapshot, including when the optional watcher cannot load.

    Only fixed labels, flags, counts and time. Never exception text, session
    identifiers, tool data or the contents of the temporary transcript.
    """
    def __init__(self, job):
        self.path = job / 'live_activity.json'
        self.snapshot = {'attached': False, 'reason': 'starting'}

    def update(self, **fields):
        data = {**self.snapshot, **fields, 'updated': int(time.time())}
        try:
            tmp = self.path.with_suffix('.tmp')
            tmp.write_text(json.dumps(data))
            tmp.replace(self.path)
        except OSError:
            if not data.get('write_failed'):
                logging.getLogger(__name__).warning('Cannot write Freehand live activity diagnostic')
            data['write_failed'] = True
        self.snapshot = data


def _state(job_id: str) -> str:
    j = JOBS / job_id
    if (j / "end.json").exists():
        try:
            return json.loads((j / "end.json").read_text()).get("status", "finished")
        except Exception:  # noqa: BLE001
            return "finished"
    rc, out = _sh("systemctl", "--user", "is-active", _unit(job_id))
    return "running" if out == "active" else ("starting" if out == "activating" else "died")


def _events(j: Path) -> list[dict]:
    out = []
    f = j / "events.jsonl"
    if not f.exists():
        return out
    for line in f.read_text(errors="replace").splitlines():
        if '"type": "reasoning"' in line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:  # noqa: BLE001
            pass
    return out


def _progress(j: Path) -> dict:
    ev = _events(j)
    tools = [e for e in ev if e.get("type") == "tool_start"]
    text, last_text = "", ""
    for e in ev:
        if e.get("type") == "text":
            text += e.get("delta", "")
        elif e.get("type") in ("tool_start", "result"):
            if text.strip():
                last_text = text.strip()
            text = ""
    if text.strip():
        last_text = text.strip()
    last_cmd = ""
    if tools:
        t = tools[-1]
        last_cmd = json.dumps(t.get("args") or t.get("input") or t)[:300]
    started = (j / "started").read_text().strip() if (j / "started").exists() else None
    return {"tool_calls": len(tools), "last_command": last_cmd, "last_message": last_text[-800:],
            "started": started, "resumes": (j / "run.err").read_text(errors="replace").count("resume ")
            if (j / "run.err").exists() else 0}


# ---------------------------------------------------------------- tools
RUN_SCHEMA = {
    "name": "freehand_run",
    "description": (
        "Start a coding task in the Freehand harness as a durable background job (systemd unit; "
        "survives gateway restarts). Use this for coding work: builds, fixes, refactors, harness tests. "
        "Freehand runs on YOUR current model and reasoning effort unless the user named another. "
        "No turn/cost budget by default (auto-resumes on Freehand's per-run turn cap). "
        "Returns job_id and live_activity (attached to Desktop or a reason). A completion notice arrives in chat when it ends. "
        "Give a self-contained task: Freehand knows nothing of this conversation. "
        "Point it at a git repo or worktree; it has no sandbox."),
    "parameters": {
        "type": "object",
        "properties": {
            "task": {"type": "string", "description": "Full, self-contained task for the coding agent."},
            "workdir": {"type": "string", "description": "Absolute path of the project (git repo/worktree)."},
            "model": {"type": "string", "description": "Override model id (only if the user named one)."},
            "provider": {"type": "string", "description": "Override: 'github-copilot', 'openai-chat', or or 'freehand-default' (whatever ~/.freehand/config.json sets)."},
            "effort": {"type": "string", "enum": sorted(EFFORTS), "description": "Override reasoning effort."},
            "max_resumes": {"type": "integer", "description": "Auto-resumes after Freehand's 1000-turn cap (default 20)."},
        },
        "required": ["task", "workdir"],
    },
}


def handle_run(args: dict, task_id: str | None = None, session_id: str | None = None, parent_agent=None, **_) -> str:
    task = (args.get("task") or "").strip()
    wd = os.path.expanduser(args.get("workdir") or "")
    if not task:
        return _err("task is required")
    if not wd or not os.path.isdir(wd):
        return _err(f"workdir does not exist: {wd!r}")
    if not shutil.which("freehand", path=f"{Path.home()}/.local/bin:{os.environ.get('PATH','')}"):
        return _err("freehand is not installed (~/.local/bin/freehand)")
    if parent_agent is None:
        try:
            from agent.subagent_lifecycle import get_active_subagent_parent
            parent_agent = get_active_subagent_parent()
        except Exception:  # noqa: BLE001
            parent_agent = None
    if parent_agent is None and not (args.get("model") or args.get("provider")):
        return _err("can't see the calling agent's model; pass model/provider explicitly "
                    "(or provider='freehand-default' for Freehand's own config)")
    try:
        fargs, env, desc = model_args(parent_agent, args.get("model"), args.get("provider"), args.get("effort"))
    except ValueError as e:
        return _err(str(e))
    job_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    j = JOBS / job_id
    j.mkdir(parents=True, mode=0o700)
    (j / "prompt.txt").write_text(task + "\n")
    (j / "args").write_text("\n".join(fargs) + "\n")
    (j / "workdir").write_text(wd)
    (j / "max_resumes").write_text(str(int(args.get("max_resumes") or 20)))
    if env:
        fd = os.open(j / "env", os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as f:
            f.writelines(f"{k}={v}\n" for k, v in env.items())
    rc, head = _sh("git", "rev-parse", "HEAD", cwd=wd)
    (j / "meta.json").write_text(json.dumps({
        "job_id": job_id, "workdir": wd, "model": desc, "git_head": head if rc == 0 else None,
        "is_git": rc == 0, "session_id": session_id,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z")}, indent=1))
    # Sample before dispatch: terminal may finish a whole edit + commit before
    # it returns. Presentation failures must never affect durable execution.
    live = _LiveActivity(j)
    activity = None
    try:
        from .activity import prepare
        activity = prepare(j, parent_agent, wd, head if rc == 0 else None,
                           lambda: handle_stop({"job_id": job_id}), live)
    except ImportError:
        live.update(reason='import_failed')
    except Exception:
        live.update(reason='prepare_failed')
    cmd = (f"systemd-run --user --collect --wait --quiet --unit={_unit(job_id)} "
           f"--property=KillMode=mixed bash {shlex.quote(str(HERE / 'runner.sh'))} {shlex.quote(str(j))}")
    launched = False
    try:
        if _CTX is None:
            raise RuntimeError("plugin context not registered")
        r = json.loads(_CTX.dispatch_tool(
            "terminal", {"command": cmd, "background": True, "notify": True, "persist_on_release": True,
                         "workdir": wd, "timeout": 30},
            task_id=task_id, session_id=session_id))
        launched = bool(r.get("session_id")) and not r.get("error")
        launch_note = "completion notice will arrive in chat" if launched else f"terminal launch refused: {r.get('error') or r}"
    except Exception as e:  # noqa: BLE001
        launch_note = f"notify wiring failed ({e}); started without chat notice"
    if not launched:
        subprocess.Popen(["bash", "-c", cmd], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if activity:
        try:
            threading.Thread(target=activity.run, args=(_state,), name=_unit(job_id), daemon=True).start()
        except Exception:
            live.update(reason='thread_start_failed')
    time.sleep(1.5)
    return _ok(job_id=job_id, unit=_unit(job_id), model=desc, workdir=wd, state=_state(job_id),
               git=rc == 0, note=launch_note, live_activity=live.snapshot,
               hint="Check with freehand_status(job_id); end your turn instead of polling.")


STATUS_SCHEMA = {
    "name": "freehand_status",
    "description": "Live progress of a Freehand job (tool calls, last command/message), or list recent jobs when job_id is omitted.",
    "parameters": {"type": "object", "properties": {
        "job_id": {"type": "string"}, "limit": {"type": "integer", "description": "Jobs to list (default 10)."}}},
}


def handle_status(args: dict, **_) -> str:
    jid = args.get("job_id")
    if jid:
        j = _job(jid)
        if not j:
            return _err(f"no job {jid}")
        meta = json.loads((j / "meta.json").read_text())
        try:
            live = json.loads((j / "live_activity.json").read_text())
        except (OSError, ValueError):
            live = None  # jobs predating the watcher diagnostic
        return _ok(job_id=jid, state=_state(jid), model=meta["model"], workdir=meta["workdir"],
                   live_activity=live, **_progress(j))
    if not JOBS.is_dir():
        return _ok(jobs=[])
    rows = []
    for j in sorted(JOBS.iterdir(), reverse=True)[: int(args.get("limit") or 10)]:
        try:
            meta = json.loads((j / "meta.json").read_text())
            first = (j / "prompt.txt").read_text().strip().splitlines()[0][:100]
        except Exception:  # noqa: BLE001
            continue
        rows.append({"job_id": j.name, "state": _state(j.name), "workdir": meta["workdir"], "task": first})
    return _ok(jobs=rows)


RESULT_SCHEMA = {
    "name": "freehand_result",
    "description": "Final status, summary, usage and git changes (diff stat vs. the start commit) of a Freehand job.",
    "parameters": {"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]},
}


def handle_result(args: dict, **_) -> str:
    jid = args.get("job_id") or ""
    j = _job(jid)
    if not j:
        return _err(f"no job {jid}")
    meta = json.loads((j / "meta.json").read_text())
    end = json.loads((j / "end.json").read_text()) if (j / "end.json").exists() else None
    changes = None
    if meta.get("is_git"):
        wd = meta["workdir"]
        _, st = _sh("git", "status", "--short", cwd=wd)
        base = meta.get("git_head")
        _, diff = _sh("git", "diff", "--stat", base, cwd=wd) if base else _sh("git", "diff", "--stat", cwd=wd)
        _, log = _sh("git", "log", "--oneline", f"{base}..HEAD", cwd=wd) if base else (0, "")
        changes = {"status": st[-3000:], "diff_stat_vs_start": diff[-3000:], "new_commits": log[-2000:]}
    err_tail = (j / "run.err").read_text(errors="replace")[-1500:] if (j / "run.err").exists() else ""
    return _ok(job_id=jid, state=_state(jid), model=meta["model"], workdir=meta["workdir"], end=end,
               changes=changes, stderr_tail=err_tail if not end or end.get("exit_code") else "",
               job_dir=str(j))


STOP_SCHEMA = {
    "name": "freehand_stop",
    "description": "Stop a running Freehand job (its partial work stays in the workdir).",
    "parameters": {"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]},
}


def handle_stop(args: dict, **_) -> str:
    jid = args.get("job_id") or ""
    j = _job(jid)
    if not j:
        return _err(f"no job {jid}")
    rc, out = _sh("systemctl", "--user", "stop", _unit(jid), timeout=60)
    if rc == 0 and not (j / "end.json").exists():
        tmp = j / f"stop-{uuid.uuid4().hex}.tmp"
        tmp.write_text(json.dumps({"status": "stopped", "exit_code": 130,
                                   "ended": time.strftime("%Y-%m-%dT%H:%M:%S%z")}))
        tmp.replace(j / "end.json")
    return _ok(job_id=jid, stopped=rc == 0, detail=out)


def _available() -> bool:
    return bool(shutil.which("freehand", path=f"{Path.home()}/.local/bin:{os.environ.get('PATH','')}")
                and shutil.which("systemd-run"))


_CTX = None


def register(ctx) -> None:
    global _CTX
    _CTX = ctx
    for schema, fn in ((RUN_SCHEMA, handle_run), (STATUS_SCHEMA, handle_status),
                       (RESULT_SCHEMA, handle_result), (STOP_SCHEMA, handle_stop)):
        ctx.register_tool(name=schema["name"], toolset="freehand", schema=schema, handler=fn,
                          check_fn=_available, emoji="🖐")
