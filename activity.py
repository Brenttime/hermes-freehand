"""Best-effort, in-process projection of a durable job onto Hermes' live activity UI."""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import weakref
from collections import deque
from pathlib import Path

from .changes import Worktree
from .progress import Events, Progress, check_label, read_end, terminal

# Worktree observations cannot distinguish two writers. Suppress ambiguous
# samples for BOTH jobs from the time a second launch overlaps the first.
_active = weakref.WeakSet()
_active_lock = threading.Lock()


class _Detached(Exception):
    """Fixed, non-sensitive reason for ending the live view only."""


class Activity:
    """Read-only roster entry, not a child AIAgent. Only interrupt is supported."""
    def __init__(self, job, callback, registry, owner, attached, stop, tree, live):
        self.job = job
        self.sid = 'freehand-' + job.name
        self.goal = 'Freehand · ' + job.name
        self.callback = callback
        self.registry = registry
        self.owner = owner
        self.attached = attached
        self.live = live
        self.stop = stop
        self.tree = tree
        self.feed = None
        if tree is not None:
            self.root = tree.root
            with _active_lock:
                for other in _active:
                    if self.root.is_relative_to(other.root) or other.root.is_relative_to(self.root):
                        self.tree = other.tree = None
                        if other.feed:
                            other.feed.worktree = 'overlap'
                _active.add(self)
        self.count = 0
        self.progress = Progress()
        self.last_group = None
        self.files = deque(maxlen=24)
        self.lines = deque(maxlen=32)
        self.started = time.time()
        self.events = Events(job / 'events.jsonl')

    def interrupt(self):
        threading.Thread(target=self.stop, daemon=True).start()

    def emit(self, kind, text, *, status='running'):
        self.lines.append(text)
        # The Desktop row folds whitespace and clips progress at 220 chars.
        # subagent.tail renders the same safe, bounded snippets as plain text.
        path = Path(self._live_transcript_path)
        try:
            tmp = path.with_suffix('.tmp')
            tmp.write_text('\n'.join(self.lines)[-12000:] + '\n')
            os.replace(tmp, path)
        except OSError:
            self.live.update(tail_write_failed=True)
        extra = {}
        if kind == 'complete':
            extra.update(summary=text, duration_seconds=max(0, time.time() - self.started))
        if not self.attached():
            raise _Detached('session_detached')
        try:
            self.callback('subagent.' + kind, None, text[:660], subagent_id=self.sid, goal=self.goal,
                          depth=0, tool_count=self.count, status=status, files_written=list(self.files), **extra)
        except _Detached:
            raise
        except Exception:
            raise _Detached('callback_failed') from None
        self.live.update(attached=True, reason=None, last_event=kind, tool_calls=self.count,
                         worktree=self.tree is not None)

    def drain(self):
        calls = False
        updates = {}
        for event in self.events.drain():
            calls = True
            check = self.progress.record(event, self.tree)
            # Coalesce a burst of reads/writes. A check finishing in the same
            # pass replaces its start line; waits don't bury the last finding.
            if check:
                updates[self.progress.focus] = check
            elif event['type'] == 'tool_start':
                _, label, _, _ = self.progress.current
                if label and (label != self.last_group or label in updates):
                    updates[label] = self.progress.headline
                    self.last_group = label
        if calls:
            self.count = self.progress.calls
            with self.registry._active_subagents_lock:
                self.record.update(tool_count=self.count, last_tool=self.progress.headline)
            if updates:
                self.emit('progress', ' · '.join(list(updates.values())[-3:]))
            if self.feed:
                self.feed.update(self.progress)
        return calls

    def changes(self):
        tree = self.tree
        if tree is None:
            return
        try:
            changes = tree.observe()
        except Exception:
            self.live.update(scan_failed=True)
            if self.feed:
                self.feed.worktree = 'partial'
            return
        with _active_lock:
            if self.tree is not tree or not changes:
                return
            if self.feed:
                self.feed.update(self.progress, tree.root, changes)
        for change in changes:
            if change.path not in self.files:
                self.files.append(change.path)
        label = ' · '.join(change.label() for change in changes[:3])
        if len(changes) > 3:
            label += f' · {len(changes) - 3} more'
        self.emit('progress', label)

    def watch(self, state):
        next_scan = 0
        missing = False
        next_health = time.monotonic() + 10  # systemd-run may not have registered the unit yet
        while self.attached():
            # Check completion BEFORE draining: end.json is published after
            # the CLI closes stdout, so the final pass cannot miss a fast job.
            end = read_end(self.job)
            now = time.monotonic()
            if end is None and now >= next_health:
                # Recheck after a missing unit: stop/completion may be just
                # about to publish end.json, or systemctl may be transiently down.
                died = state(self.job.name) == 'died'
                if missing and died:
                    end = {'status': 'died'}
                missing = died
                next_health = now + (1 if missing else 5)
                self.live.update(worktree=self.tree is not None)
            if self.drain() or end is not None or now >= next_scan:
                self.changes()
                next_scan = now + 1.5
            if end is not None:
                return terminal(end)
            time.sleep(.3)
        raise _Detached('session_detached')

    def project(self, state):
        self.emit('start', self.goal)
        try:
            status, summary = self.watch(state)
        except _Detached:
            raise
        except Exception:
            self.emit('complete', 'Freehand live updates unavailable; check freehand_status', status='failed')
            raise _Detached('watch_failed') from None
        text = f'{self.goal} · {summary} · {self.count} calls'
        if self.progress.checks:
            text += ' · ' + check_label(self.progress.checks[-1])
        self.emit('complete', text, status=status)
        return status

    def discard(self):
        with _active_lock:
            _active.discard(self)

    def run(self, state):
        reason = 'interrupted'
        try:
            if not self.attached():
                raise _Detached('session_detached')
            with tempfile.TemporaryDirectory(prefix='freehand-activity-') as tmp:
                self._live_transcript_path = str(Path(tmp) / 'activity.txt')
                # Desktop reconciles with subagent.list every 5s. An event-only
                # row would be pruned, and later progress cannot recreate it.
                record = dict(self.owner, subagent_id=self.sid, goal=self.goal, goal_preview=self.goal,
                              status='running', started_at=self.started, tool_count=0, depth=0,
                              accepting_steer=False, agent=self)
                try:
                    self.registry._register_subagent(record)
                except Exception:
                    raise _Detached('registration_failed') from None
                try:
                    self.record = record
                    reason = self.project(state)
                finally:
                    self.record = None  # do not retain the owner or baseline in a reference cycle
                    self.registry._unregister_subagent(self.sid, agent=self)
        except _Detached as exc:
            reason = str(exc)
        except Exception:
            reason = 'watcher_failed'
        finally:
            self.live.update(attached=False, reason=reason)
            self.discard()
            if self.feed:
                self.feed.finish(reason)


def _gateway_binding(turn, callback, parent):
    """Default gateway: prove the executing claim once, then pin its live owner.

    The agent's callback can be rebound next turn. Keep this TurnRunner's
    callback: after settlement it and subagent.list/tail require registry
    ancestry, not the legacy TUI transport fields.
    """
    from gateway.config import Platform
    from gateway.session_contract import SessionRef
    from gateway.run_turn_runner import TurnRunner

    if (not isinstance(turn, TurnRunner) or callback.__func__ is not TurnRunner.progress_callback
            or turn._ctx.progress_callback is not callback):
        raise _Detached('callback_mismatch')
    owner = turn._approval_owner
    if not owner or turn._ctx.source.platform != Platform.LOCAL:
        raise _Detached('not_local_viewer')
    authority, sid, generation = owner
    session = authority.sessions.get(sid)
    if session is None or turn._ctx.source.chat_id != sid or session.source.platform != Platform.LOCAL:
        raise _Detached('session_mismatch')
    stream = session.event_stream
    with stream.lock:
        adopted, agent = authority.adopted.get(sid, (None, None))
        if generation is None or adopted != generation or authority.executing.get(sid) != generation:
            raise _Detached('stale_turn')
        if agent is not parent or turn._ctx.agent_holder[0] is not parent:
            raise _Detached('parent_mismatch')

    ref = SessionRef(authority.profile_id, sid)

    def attached():
        return (turn._approval_owner is owner and authority.sessions.get(sid) is session
                and turn._ctx.agent_holder[0] is parent and authority.agent(ref) is parent)

    def publish(*args, **kwargs):
        # TurnRunner swallows viewer errors. A successful native publish always
        # advances this stream synchronously, even when no socket is listening.
        with stream.lock:
            if authority.sessions.get(sid) is not session:
                raise _Detached('session_detached')
            before = stream.sequence
            callback(*args, **kwargs)
            if stream.sequence == before:
                raise _Detached('event_not_published')

    return publish, attached


def _tui_binding(parent):
    server = sys.modules.get('tui_gateway.server')
    if server is None:
        raise _Detached('no_ui_gateway')
    from gateway.session_context import get_session_env
    sid = get_session_env('HERMES_UI_SESSION_ID', '')
    transport, session = server._current_session_steer_authority(sid)
    if not session or session.get('agent') is not parent or transport is None:
        raise _Detached('no_tui_owner')

    def attached():
        return (server._sessions.get(sid) is session and session.get('agent') is parent
                and not session.get('_finalized') and session.get('transport') is not None)

    owner = dict(owner_session_id=sid, owner_transport=transport, owner_session_record=session)
    return owner, attached


def prepare(job: Path, parent, workdir, head, stop, live):
    """Capture authority on the dispatch thread. Never route by durable ID or focus."""
    callback = getattr(parent, 'tool_progress_callback', None)
    if not callable(callback):
        return live.update(reason='no_parent' if parent is None else 'no_progress_callback')
    from agent.subagents import registry
    turn = getattr(callback, '__self__', None)
    gateway = hasattr(turn, '_approval_owner')
    try:
        if gateway:
            callback, attached = _gateway_binding(turn, callback, parent)
            owner = {}
        else:
            owner, attached = _tui_binding(parent)
        if not attached():
            raise _Detached('session_detached')
    except _Detached as exc:
        return live.update(reason=str(exc))
    try:
        tree = Worktree(workdir, head, job)
    except Exception:
        tree = None
    activity = Activity(job, callback, registry, owner, attached, stop, tree, live)
    if gateway:
        activity._delegate_parent_ref = weakref.ref(parent)
    live.update(route='gateway' if gateway else 'tui', worktree=activity.tree is not None)
    return activity
