"""Observe a Git worktree, not the commands that might have changed it."""
from __future__ import annotations

import difflib
import os
import re
import stat
import subprocess
from pathlib import Path

# Only a small working set is retained, in the watcher, never in job state.
_MAX_FILE = 128 * 1024
_MAX_PATHS = 512
_MAX_BYTES = 16 * 1024 * 1024
_MAX_PREVIEW = 640

_PRIVATE = re.compile(
    r"(?i)secret|password|passwd|passphrase|credential|authorization|bearer|cookie|"
    r"api[_. -]?key|token|private[_. -]?key|access[_. -]?key|auth[_. -]?key|"
    r"\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-|AKIA|ASIA|eyJ)|"
    r"[^\s/]{1,100}:[^\s/]{1,100}@|://|[\w+/=-]{32,}|<\s*/?\s*(?:think|reasoning)|"
    r"(?:^|[^a-z])(?:pwd|key|auth|pin|login|pass|jwt|dsn)\b[\s\x22\x27]*[:=]|-----BEGIN "
)
_PRIVATE_PATH = re.compile(
    r"(?i)(?:^|/)(?:\.git|\.ssh|\.aws|\.gnupg|\.freehand|\.hermes|\.netrc|\.npmrc|\.pypirc|"
    r"\.docker|auth\.json|\.htpasswd|\.git-credentials|\.kube|\.env[^/]*|id_(?:rsa|dsa|ecdsa|ed25519)[^/]*)(?:/|$)|"
    r"\.(?:pem|key|p12|pfx|jks|kdbx|env|crt|der|sqlite|db)$"
)


def _safe_path(path: str) -> bool:
    return (0 < len(path) <= 240 and path.isprintable() and not path.startswith(('/', ':'))
            and not set(path.split('/')).intersection(('', '.', '..'))
            and not _PRIVATE_PATH.search(path) and not any(_PRIVATE.search(p) for p in path.split('/')))


def _preview(diff: list[str], before: str, after: str) -> str:
    # Suppress the entire patch, not just a matching line: the secret could be
    # on the next line of a multi-line block. Check BEFORE truncating.
    if _PRIVATE.search(before) or _PRIVATE.search(after):
        return '[diff redacted]'
    patch = '\n'.join(diff[:10])
    try:
        from agent.redact import redact_sensitive_text
    except ImportError:
        pass  # conservative built-in checks above on standalone / older hosts
    else:
        try:
            if redact_sensitive_text(patch, force=True) != patch:
                return '[diff redacted]'
        except Exception:
            return '[diff redacted]'
    if len(diff) > 10 or len(patch) > _MAX_PREVIEW:
        patch = patch[:_MAX_PREVIEW - 2] + '\n…'
    return patch


def _describe(path: str, old: bytes | None, new: bytes | None) -> str:
    kind = 'created' if old is None else 'deleted' if new is None else 'edited'
    title = f'{kind} {path}'
    try:
        before, after = [(data or b'').decode() for data in (old, new)]
    except UnicodeDecodeError:
        return title + ' (binary)'
    if any(not c.isprintable() and c not in '\r\n\t' for c in before + after):
        return title + ' (binary)'
    a, b = before.splitlines(keepends=True), after.splitlines(keepends=True)
    if max(len(a), len(b)) > 5000:
        return title + ' (large)'
    # Zero context: never include adjacent, pre-existing changes. Count full
    # hunks, not the shortened preview, and exclude the two diff headers.
    diff = [line.rstrip('\r\n') for line in difflib.unified_diff(a, b, n=0)][2:]
    added = sum(line.startswith('+') for line in diff)
    removed = sum(line.startswith('-') for line in diff)
    return f'{title} +{added} -{removed}\n{_preview(diff, before, after)}'.rstrip()


def _read(root: Path, path: str) -> bytes | None:
    """None means absent. Reject links, devices and oversized files, never follow even a parent link."""
    directory = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open('/', directory)
    try:
        for part in (*root.parts[1:], *path.split('/')[:-1]):
            child = os.open(part, directory, dir_fd=fd)
            os.close(fd)
            fd = child
        with os.fdopen(os.open(path.split('/')[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                               dir_fd=fd), 'rb') as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_FILE:
                raise ValueError('not a small regular file')
            data = f.read(_MAX_FILE + 1)
            if len(data) != info.st_size or os.fstat(f.fileno()).st_ctime_ns != info.st_ctime_ns:
                raise ValueError('unstable read')
            return data
    except FileNotFoundError:
        return None
    finally:
        os.close(fd)


class Worktree:
    """Capture dirty/untracked bytes *before* launch. Use the fixed starting
    tree lazily for clean paths, so even a write + commit between polls is seen.
    Never stage, stash, or create Git objects in the user's repo.
    """
    def __init__(self, root: str, head: str | None, job: Path | None = None):
        self.root = Path(root).absolute()
        if self.root.resolve() != self.root or self._git('rev-parse', '--is-inside-work-tree').strip() != b'true':
            raise ValueError('not a local worktree')
        self.base = head
        # A later change to .gitignore should not expose previously ignored
        # files. Collapse ignored directories rather than walking their trees.
        ignored = self._git('ls-files', '-z', '--others', '--ignored', '--directory', '--exclude-standard', '--', '.')
        self.ignored = {os.fsdecode(p).rstrip('/') for p in ignored.split(b'\0') if p}
        # FREEHAND_JOBS_DIR can point inside the checkout. Never project
        # prompts, env, raw JSONL (including reasoning) or other jobs' state.
        if job is not None:
            jobs = job.parent.resolve()
            if jobs == self.root:
                raise ValueError('job storage is the worktree')
            if jobs.is_relative_to(self.root):
                self.ignored.add(str(jobs.relative_to(self.root)))
        self.last: dict[str, bytes | None] = {}
        self.skip: set[str] = set()
        self.size = 0
        self.observe(initial=True)

    def _git(self, *args, stdin=None) -> bytes:
        p = subprocess.run(['git', '--no-optional-locks', *args], cwd=self.root,
                           input=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=4)
        if p.returncode != 0 and not (args[0] == 'check-ignore' and p.returncode == 1):
            raise ValueError('git unavailable')
        return p.stdout

    def _original(self, path: str) -> bytes | None:
        if not self.base:
            return None
        row = self._git('--literal-pathspecs', 'ls-tree', '-zl', self.base, '--', path)
        if not row:
            return None
        mode, kind, oid, size = row.split(b'\t', 1)[0].split()
        if mode not in (b'100644', b'100755') or kind != b'blob' or int(size) > _MAX_FILE:
            raise ValueError('unsafe original')
        return self._git('cat-file', 'blob', oid.decode('ascii'))

    def _candidate(self, path: str) -> bool:
        if not _safe_path(path):
            return False
        # Git refuses the *whole* check-ignore batch if one path is beyond a
        # symlink. Filter it first; _read still verifies every open atomically.
        current = Path()
        for part in path.split('/'):
            current /= part
            if str(current) in self.ignored or (self.root / current).is_symlink():
                return False
        return True

    def _paths(self) -> set[str]:
        names = self._git('ls-files', '-z', '--others', '--exclude-standard', '--', '.')
        if self.base:
            names += self._git('diff', '-z', '--name-only', '--relative', '--no-renames', '--no-ext-diff',
                               '--no-textconv', '--ignore-submodules=all', self.base, '--', '.')
        else:  # unborn HEAD
            names += self._git('ls-files', '-z', '--cached', '--', '.')
        # Include previously observed paths to see reverts and deletions.
        paths = set(self.last) | {os.fsdecode(p) for p in names.split(b'\0') if p}
        if len(paths) > _MAX_PATHS:
            raise ValueError('worktree too large')
        paths = {p for p in paths - self.skip if self._candidate(p)}
        if paths:
            # --exclude-standard only covers untracked names; a forced add /
            # commit must not turn a gitignored file into a visible diff.
            ignored = self._git('check-ignore', '--no-index', '-z', '--stdin',
                                stdin=b''.join(os.fsencode(p) + b'\0' for p in paths))
            self.skip.update(os.fsdecode(p) for p in ignored.split(b'\0') if p)
        return paths - self.skip

    def observe(self, initial=False) -> list[tuple[str, str]]:
        changes = []
        for path in sorted(self._paths()):
            try:
                new = _read(self.root, path)
                old = self.last.get(path) if initial or path in self.last else self._original(path)
                size = self.size + len(new or b'') - len(self.last.get(path) or b'')
                if size > _MAX_BYTES:
                    raise ValueError('budget exceeded')
            except (OSError, ValueError, subprocess.SubprocessError):
                self.skip.add(path)
                continue
            self.last[path] = new
            self.size = size
            if not initial and old != new:
                changes.append((path, _describe(path, old, new)))
        return changes
