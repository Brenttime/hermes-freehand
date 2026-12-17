"""Observe a Git worktree, not the commands that might have changed it."""
from __future__ import annotations

import difflib
import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

# Only a small working set is retained, in the watcher, never in job state.
_MAX_FILE = 128 * 1024
_MAX_PATHS = 512
_MAX_BYTES = 16 * 1024 * 1024
_MAX_PATCH = 24 * 1024

_PRIVATE = re.compile(
    r"(?i)secret|password|passwd|passphrase|credential|authorization|bearer|cookie|"
    r"api[_. -]?key|token|private[_. -]?key|access[_. -]?key|auth[_. -]?key|"
    r"(?<![a-z0-9])(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-|AKIA|ASIA|eyJ)|"
    r"[^\s/]{1,100}:[^\s/]{1,100}@|://|<\s*/?\s*(?:think|reasoning)|"
    r"(?:^|[^a-z])(?:pwd|key|auth|pin|login|pass|jwt|dsn)\b[\s\x22\x27]*[:=]|-----BEGIN "
)
_OPAQUE = re.compile(r'[\w+/=-]{32,}')
# Only the identifier span of a plain Python test declaration can be exempt
# from the length heuristic. No values, defaults, comments or opaque suffixes.
_TEST_DEF = re.compile(r'(?m)^[ \t]*def (test_(?:[a-z]{1,16}_){2,10}[a-z]{1,16})\((?:self)?\):[ \t]*\r?$')
_PRIVATE_PATH = re.compile(
    r"(?i)(?:^|/)(?:\.git|\.ssh|\.aws|\.gnupg|\.freehand|\.hermes|\.netrc|\.npmrc|\.pypirc|"
    r"\.docker|auth\.json|\.htpasswd|\.git-credentials|\.kube|\.env[^/]*|id_(?:rsa|dsa|ecdsa|ed25519)[^/]*)(?:/|$)|"
    r"(?:^|/)(?:events\.jsonl|run\.err|transcript\.json|prompt\.txt|end\.json|env)$|"
    r"\.(?:pem|key|p12|pfx|jks|kdbx|env|crt|der|sqlite|db|log|jsonl)$"
)


def safe_path(path: str) -> bool:
    return (0 < len(path) <= 240 and path.isprintable() and path.strip() == path and not path.startswith(('/', ':', '-'))
            and not re.search(r'[\\<>`$|;{}\[\]?!#]', path)
            and not set(path.split('/')).intersection(('', '.', '..'))
            and not _PRIVATE_PATH.search(path)
            and not any(_PRIVATE.search(p) or _OPAQUE.search(p) for p in path.split('/'))
            and not _host_sensitive(path))


def sensitive(text: str, *, python_source=False) -> bool:
    if _PRIVATE.search(text):
        return True
    if _OPAQUE.search(text):
        if not python_source:
            return True
        declarations = {match.span(1) for match in _TEST_DEF.finditer(text)}
        if any(match.span() not in declarations for match in _OPAQUE.finditer(text)):
            return True
    return _host_sensitive(text)


def _host_sensitive(text):
    # Hermes always sees the original, complete text, including declarations.
    try:
        from agent.redact import redact_sensitive_text
    except ImportError:
        return False
    try:
        return redact_sensitive_text(text, force=True) != text
    except Exception:
        return True


@dataclass(frozen=True)
class Change:
    path: str
    kind: str
    added: int | None = None
    removed: int | None = None
    diff: str | None = None
    omitted: str | None = None

    def label(self):
        title = f'{self.kind} {self.path}'
        if self.added is not None:
            title += f' +{self.added} -{self.removed}'
        return title + (f' ({self.omitted})' if self.omitted else '')

    def stats(self):
        return {k: v for k, v in vars(self).items() if k != 'diff' and v is not None}


def _describe(path: str, old: bytes | None, new: bytes | None) -> Change:
    kind = 'created' if old is None else 'deleted' if new is None else 'edited'
    try:
        before, after = [(data or b'').decode() for data in (old, new)]
    except UnicodeDecodeError:
        return Change(path, kind, omitted='binary')
    if re.search(r'\r(?!\n)', before) or re.search(r'\r(?!\n)', after):
        return Change(path, kind, omitted='unsupported')
    if any(not c.isprintable() and c not in '\r\n\t' for c in before + after):
        return Change(path, kind, omitted='binary')
    a, b = before.splitlines(keepends=True), after.splitlines(keepends=True)
    if max(len(a), len(b)) > 5000:
        return Change(path, kind, omitted='large')
    # Never send a truncated diff: Desktop counts actual +/- lines. It
    # mistakes content beginning with ++ or -- for a header. Fall back to
    # accurate structured stats for these too. Check BOTH complete files.
    lines = list(difflib.unified_diff(a, b, 'a/' + path, 'b/' + path, n=0))
    added = sum(line.startswith('+') for line in lines[2:])
    removed = sum(line.startswith('-') for line in lines[2:])
    patch = ''.join(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n'
                    for line in lines)
    if not lines or any(line.startswith(('+++', '---')) for line in lines[2:]):
        reason = 'unsupported'
    elif len(patch.encode()) > _MAX_PATCH:
        reason = 'large'
    elif sensitive(before + '\n' + after, python_source=path.endswith('.py')):
        reason = 'redacted'
    else:
        return Change(path, kind, added, removed, patch)
    return Change(path, kind, added, removed, omitted=reason)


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
        if not safe_path(path):
            return False
        # Git refuses the *whole* check-ignore batch if one path is beyond a
        # symlink. Filter it first; _read still verifies every open atomically.
        current = Path()
        for part in path.split('/'):
            current /= part
            if str(current) in self.ignored or (self.root / current).is_symlink():
                return False
        return True

    def visible_file(self, path):
        try:
            return (self._candidate(path) and path not in self.skip and _read(self.root, path) is not None
                    and not self._git('check-ignore', '--no-index', '--', path))
        except (OSError, ValueError, subprocess.SubprocessError):
            return False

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

    def observe(self, initial=False) -> list[Change]:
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
                changes.append(_describe(path, old, new))
        return changes
