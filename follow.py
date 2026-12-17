"""Hand observations from one durable watcher to the originating foreground tools.

The watcher never holds a chat tool sink. Only a synchronous run/follow invocation
can consume the queue, under its *own* verified, currently executing claim.
"""
from __future__ import annotations

import json
import threading
import time
import weakref
from collections import deque

from .changes import safe_path
from .progress import Progress


class DesktopTurn:
    def __init__(self, parent):
        from .activity import _gateway_binding
        from gateway.run_turn_progress import _tool_complete_payload
        from gateway.session_policy import active_policy
        if getattr(active_policy(), 'source', None) != 'gui':
            raise ValueError('not a Desktop session')
        progress = parent.tool_progress_callback
        turn = progress.__self__
        _gateway_binding(turn, progress, parent)
        self.owner = turn._approval_owner
        authority, sid, _ = self.owner
        self.session = authority.sessions[sid]
        self.turn = turn
        self.parent = parent
        self.complete_payload = _tool_complete_payload

    def current(self):
        authority, sid, generation = self.owner
        adopted, agent = authority.adopted.get(sid, (None, None))
        return (self.turn._approval_owner is self.owner and authority.sessions.get(sid) is self.session
                and authority.executing.get(sid) == generation == adopted and agent is self.parent
                and self.turn._ctx.agent_holder[0] is agent
                and agent.tool_progress_callback is self.turn._ctx.progress_callback)

    def project(self, key, path, diff, job_id):
        # Desktop's edit_file is a presentation alias (not a Hermes write tool).
        # A completed observation, never tool.start, execution, API callback,
        # snapshot/re-read, or a new call in canonical conversation history.
        source = 'Freehand · observed worktree change · ' + job_id
        args = dict(path=path, source='freehand', job_id=job_id, observation_only=True)
        inline = source + '\n' + diff
        payload = self.complete_payload(key, 'edit_file', args, json.dumps({**args, 'summary': source}),
                                        is_error=False)
        payload.update(context=source, inline_diff=inline)
        authority, sid, generation = self.owner
        stream = self.session.event_stream
        with stream.lock:
            if not self.current():
                return False
            before = (getattr(stream, 'epoch', None), stream.sequence)
            try:
                authority.publish_execution(sid, generation, 'tool.complete', payload)
            except Exception:
                # A failed fanout after append must not double the edit on retry.
                pass
            return (getattr(stream, 'epoch', None), stream.sequence) != before


# No paths, diffs, parent, or claims written to job state. Retain a short,
# bounded completed backlog too: the unit can finish before dispatch returns,
# between two foreground calls, or after the originating turn settles.
_feeds = {}
_lock = threading.Lock()


def _prune():
    now = time.monotonic()
    done = sorted((feed.finished, job) for job, feed in _feeds.items() if feed.finished is not None)
    for index, (finished, job) in enumerate(done):
        if now - finished > 900 or index < len(done) - 32:
            _feeds.pop(job, None)


def lookup(job, turn):
    with _lock:
        _prune()
        feed = _feeds.get(job)
        if feed and feed.session() is turn.session and feed.authority() is turn.owner[0] and turn.current():
            return feed
    return None


class Feed:
    def __init__(self, job, turn):
        self.job = job
        self.session = weakref.ref(turn.session)
        self.authority = weakref.ref(turn.owner[0])
        self.condition = threading.Condition()
        self.consumer = threading.Lock()
        self.finished = None
        self.pending = deque()
        self.recent = deque(maxlen=12)
        self.files = {}
        self.truncated = False
        self.progress = Progress().snapshot()
        self.worktree = None
        self.total = self.projected = self.omitted = self.size = 0
        self.reason = None
        with _lock:
            _prune()
            _feeds[job] = self

    def _count(self, change):
        # Same semantics as Review: observed transitions, NOT a net Git diff.
        # Keep stats even for safe names with no displayable patch. Never
        # substitute zero if any transition had unknown counts.
        path = change.path
        if path not in self.files and len(self.files) >= 32:
            self.truncated = True
            return
        totals = self.files.setdefault(path, dict(path=path, added=0, removed=0))
        if totals['added'] is None or change.added is None:
            totals.update(added=None, removed=None)
        else:
            totals['added'] += change.added
            totals['removed'] += change.removed

    def _file_summary(self):
        # Persist through the genuine foreground tool reply in Hermes history,
        # not a profile-wide job sidecar. Bound escaped Unicode names as well.
        rows = []
        remaining = 4096
        for row in self.files.values():
            remaining -= len(json.dumps(row)) + 2
            if remaining < 0:
                break
            rows.append(row.copy())
        return dict(files=rows, truncated=self.truncated or len(rows) < len(self.files))

    def update(self, progress, root=None, changes=()):
        with self.condition:
            self.progress = progress.snapshot()
            for change in changes:
                if not safe_path(change.path):
                    continue
                self._count(change)
                self.total += 1
                self.recent.append(change.stats())
                diff = change.diff
                if (not diff or len(self.pending) >= 64 or self.size + len(diff.encode()) > 256 * 1024
                        or len(json.dumps(diff)) > 60000):
                    self.omitted += 1
                    continue
                key = f'freehand-observed:{self.job.name}:{self.total}'
                self.pending.append((key, str(root / change.path), diff))
                self.size += len(diff.encode())
            self.condition.notify_all()

    def finish(self, reason):
        with self.condition:
            self.reason = reason
            self.finished = time.monotonic()
            self.condition.notify_all()
        with _lock:
            _prune()

    def wait(self, turn, seconds):
        deadline = time.monotonic() + seconds
        if not self.consumer.acquire(blocking=False):
            return self.snapshot('already_following')
        try:
            while turn.current():
                with self.condition:
                    # Desktop splits at interim assistant narration and mounts
                    # the card ONLY on the last settled message. Don't scatter
                    # observations across earlier windows. Keep reporting stats
                    # live; drain all eligible patches in the finishing call.
                    if self.finished is None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            return self.snapshot()
                        self.condition.wait(min(.3, remaining))
                        continue
                    # The timeout bounds waiting, not flushing the now-frozen
                    # 64-item / 256 KiB batch. A split loses earlier rows when
                    # the caller narrates again. Still recheck each claim.
                    if not self.pending:
                        return self.snapshot()
                    item = self.pending[0]
                if not turn.project(*item, self.job.name):
                    return self.snapshot('not_published')
                with self.condition:
                    self.pending.popleft()
                    self.size -= len(item[2].encode())
                    self.projected += 1
            return self.snapshot('turn_ended')
        finally:
            self.consumer.release()

    def snapshot(self, warning=None):
        with self.condition:
            return dict(progress=self.progress, recent_observed_changes=list(self.recent),
                        file_summary=self._file_summary() if self.finished is not None else None,
                        worktree=self.worktree,
                        observations=self.total, projected=self.projected, omitted=self.omitted,
                        pending=len(self.pending), watcher_done=self.finished is not None,
                        watcher_reason=self.reason, warning=warning)
