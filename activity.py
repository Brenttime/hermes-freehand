"""Best-effort, in-process projection of a durable job onto Hermes' live activity UI."""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
import weakref
from collections import deque
from pathlib import Path

from .changes import Worktree

log = logging.getLogger(__name__)

# Worktree observations cannot distinguish two writers. Suppress ambiguous
# samples for BOTH jobs from the time a second launch overlaps the first.
_active = weakref.WeakSet()
_active_lock = threading.Lock()

# The installed Freehand -p --json emits serial bash calls. Don't send the
# command (heredocs, assignments, URLs, file names...) or arbitrary stdout.
# Project only recognized operations, safe switches and numeric outcomes.
_COMMAND = re.compile(
    r'^(?:(?:uv run(?: --with pytest)?|poetry run|npx|sudo|env) +)?'
    r'(?:(?:python3?|python3\.\d+) +-m +)?'
    r'(?:pytest|unittest|tox|vitest|jest|ruff|mypy|flake8|black|eslint|tsc|'
    r'(?:npm|pnpm|yarn|bun|cargo|go|make|gradle|mvn|dotnet|deno)(?: +run)? +(?:test|build|check|lint|fmt)|'
    r'git +(?:status|diff|add|commit|log|show|restore|mv|rm|switch|checkout|rev-parse|ls-files)|'
    r'apply_patch|python3?|node|bash|sh|make|ls|rg|grep|cat|head|tail|sed|awk|wc|find|mkdir|mv|rm|cp|touch|echo|printf|cd)'
    r'(?: +(?:--with pytest|-q|-v|-x|--quiet|--short|--stat|--check|--oneline|tests/?))*'
    r'(?=\s|$|[;|&<>])'
)
_EXIT = re.compile(r'\[exit (-?\d{1,4}), (\d{1,8}(?:\.\d{1,3})?)s\]\s*$')
_TIMEOUT = re.compile(r'\[killed after (\d{1,8})s timeout\]\s*$')
_TESTS = re.compile(r'\b\d{1,7} (?:passed|failed|skipped|errors?|xfailed|xpassed)\b')


def operation(event: dict) -> str:
    name = event.get('name')
    if name != 'bash':
        return name if name in ('read', 'write', 'edit', 'apply_patch') else 'tool'
    args = event.get('args')
    cmd = args.get('command') if isinstance(args, dict) else None
    if not isinstance(cmd, str):
        return 'bash'
    labels = []
    for part in re.split(r'&&|\|\||;|\n', cmd[:2048]):
        match = _COMMAND.match(part.strip())
        if match:
            labels.append(match.group())
        if '<<' in part or len(labels) == 3:
            break
    return ' → '.join(labels)[:80] or 'bash'


def outcome(event: dict) -> str:
    result = event.get('result')
    if isinstance(result, str):
        if killed := _TIMEOUT.search(result):
            return f'timeout after {killed[1]}s'
        if exit_match := _EXIT.search(result):
            code, seconds = exit_match.groups()
            counts = ', '.join(_TESTS.findall(result[-512:])[-5:])
            return f'{"OK" if code == "0" else "failed"} (exit {code}, {seconds}s)' + (f' · {counts}' if counts else '')
    if isinstance(event.get('ok'), bool):
        return 'OK' if event['ok'] else 'failed'
    return 'finished (exit unknown)'


class Events:
    """Incremental JSONL reader. Hold a partial record until its LF arrives."""
    def __init__(self, path):
        self.path = path
        self.offset = 0
        self.partial = b''
        self.discard = False

    def drain(self):
        try:
            f = self.path.open('rb')
        except FileNotFoundError:
            return
        with f:
            f.seek(self.offset)
            while chunk := f.readline(512 * 1024):
                self.offset += len(chunk)
                line = self.partial + chunk
                self.partial = b''
                if not chunk.endswith(b'\n'):
                    if len(line) >= 512 * 1024:
                        self.discard = True
                    elif not self.discard:
                        self.partial = line
                    continue
                if self.discard:
                    self.discard = False
                    continue
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(event, dict) and event.get('type') in ('tool_start', 'tool_end', 'result'):
                    yield event


def terminal(end):
    code, status = end.get('exit_code'), end.get('status')
    if status in ('stopped', 'interrupted', 'cancelled') or code == 130:
        return 'interrupted', 'stopped'
    if status in ('done', 'completed', 'replied') and code == 0:
        return 'completed', 'completed'
    reason = status if status in ('died', 'error', 'stopped_max_turns', 'stopped_max_cost',
                                  'stopped_usage_limit', 'stopped_refusal') else 'failed'
    return 'failed', f'{reason} (exit {code})' if type(code) is int else reason


class Activity:
    """Read-only roster entry, not a child AIAgent. Only interrupt is supported."""
    def __init__(self, job, callback, registry, owner, stop, tree):
        self.job = job
        self.sid = 'freehand-' + job.name
        self.goal = 'Freehand · ' + job.name
        self.callback = callback
        self.registry = registry
        self.owner = owner
        self.stop = stop
        self.tree = tree
        if tree is not None:
            self.root = tree.root
            with _active_lock:
                for other in _active:
                    if self.root.is_relative_to(other.root) or other.root.is_relative_to(self.root):
                        self.tree = other.tree = None
                _active.add(self)
        self.count = 0
        self.current = 'bash'
        self.files = deque(maxlen=24)
        self.lines = deque(maxlen=32)
        self.started = time.time()
        self.events = Events(job / 'events.jsonl')

    def interrupt(self):
        threading.Thread(target=self.stop, daemon=True).start()

    def attached(self):
        session = self.owner['owner_session_record']
        server = sys.modules.get('tui_gateway.server')
        return (server is not None and server._sessions.get(self.owner['owner_session_id']) is session
                and not session.get('_finalized') and session.get('transport') is not None)

    def emit(self, kind, text, *, tool=None, status='running'):
        if not self.attached():
            return
        self.lines.append(text)
        # The Desktop row folds whitespace and clips progress at 220 chars.
        # subagent.tail renders the same safe, bounded snippets as plain text.
        path = Path(self._live_transcript_path)
        try:
            tmp = path.with_suffix('.tmp')
            tmp.write_text('\n'.join(self.lines)[-12000:] + '\n')
            os.replace(tmp, path)
        except OSError:
            pass
        extra = {}
        if kind == 'complete':
            extra.update(summary=text, duration_seconds=max(0, time.time() - self.started))
        if not self.attached():
            return
        try:
            self.callback('subagent.' + kind, tool, text[:660], subagent_id=self.sid, goal=self.goal,
                          depth=0, tool_count=self.count, status=status, files_written=list(self.files), **extra)
        except Exception:
            log.debug('Freehand progress callback unavailable')

    def drain(self):
        calls = False
        for event in self.events.drain():
            if event['type'] == 'tool_start':
                self.count += 1
                self.current = operation(event)
                with self.registry._active_subagents_lock:
                    self.record.update(tool_count=self.count, last_tool='Freehand ' + self.current)
                self.emit('tool', f'#{self.count} {self.current}', tool='Freehand')
                calls = True
            elif event['type'] == 'tool_end':
                self.emit('progress', f'Freehand #{self.count} {self.current}: {outcome(event)}')
                calls = True
            elif event.get('status') == 'stopped_max_turns':
                self.emit('progress', 'Freehand · turn limit reached')
        return calls

    def changes(self):
        tree = self.tree
        if tree is None:
            return
        try:
            changes = tree.observe()
        except Exception:
            return  # transient Git errors must not terminate command progress
        if self.tree is not tree:  # another job started during the scan
            return
        for path, message in changes[:12]:
            if path not in self.files:
                self.files.append(path)
            self.emit('progress', 'Freehand · ' + message)
        if len(changes) > 12:
            self.emit('progress', f'Freehand · {len(changes) - 12} additional changes omitted')

    def watch(self, state):
        next_scan = 0
        missing = False
        next_health = time.monotonic() + 10  # systemd-run may not have registered the unit yet
        while self.attached():
            # Check completion BEFORE draining: end.json is published after
            # the CLI closes stdout, so the final pass cannot miss a fast job.
            end = None
            try:
                end = json.loads((self.job / 'end.json').read_text())
            except FileNotFoundError:
                pass
            except ValueError:
                end = {'status': 'error'}
            now = time.monotonic()
            if end is None and now >= next_health:
                # Recheck after a missing unit: stop/completion may be just
                # about to publish end.json, or systemctl may be transiently down.
                died = state(self.job.name) == 'died'
                if missing and died:
                    end = {'status': 'died'}
                missing = died
                next_health = now + (1 if missing else 5)
            if self.drain() or end is not None or now >= next_scan:
                self.changes()
                next_scan = now + 1.5
            if end is not None:
                return terminal(end)
            time.sleep(.3)

    def run(self, state):
        try:
            with tempfile.TemporaryDirectory(prefix='freehand-activity-') as tmp:
                self._live_transcript_path = str(Path(tmp) / 'activity.txt')
                # Desktop reconciles with subagent.list every 5s. An event-only
                # row would be pruned, and later progress cannot recreate it.
                record = dict(self.owner, subagent_id=self.sid, goal=self.goal, goal_preview=self.goal,
                              status='running', started_at=self.started, tool_count=0, depth=0,
                              accepting_steer=False, agent=self)
                self.registry._register_subagent(record)
                try:
                    self.record = record
                    self.emit('start', self.goal)
                    try:
                        result = self.watch(state)
                    except Exception:
                        result = ('failed', 'live updates unavailable; check freehand_status')
                    if result:
                        status, reason = result
                        self.emit('complete', f'{self.goal} · {reason} · {self.count} calls', status=status)
                finally:
                    self.record = None  # do not retain the owner or baseline in a reference cycle
                    self.registry._unregister_subagent(self.sid, agent=self)
        except Exception:
            log.debug('Freehand live activity unavailable')
        finally:
            with _active_lock:
                _active.discard(self)


def prepare(job: Path, parent, workdir, head, stop):
    """Capture authority on the dispatch thread, not in the detached watcher.
    A durable agent session_id or a focused chat is NOT a UI routing key.
    """
    server = sys.modules.get('tui_gateway.server')
    callback = getattr(parent, 'tool_progress_callback', None)
    if server is None or not callable(callback):
        return None
    from gateway.session_context import get_session_env
    from agent.subagents import registry
    sid = get_session_env('HERMES_UI_SESSION_ID', '')
    transport, session = server._current_session_steer_authority(sid)
    if not session or session.get('agent') is not parent or transport is None:
        return None
    owner = dict(owner_session_id=sid, owner_transport=transport, owner_session_record=session)
    try:
        tree = Worktree(workdir, head, job)
    except Exception:
        tree = None
    return Activity(job, callback, registry, owner, stop, tree)
