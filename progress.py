"""Reduce serial Freehand JSON events to facts, never shell transcripts."""
from __future__ import annotations

import json
import re
import shlex
from collections import Counter, deque
from pathlib import Path

from .changes import sensitive

_EXIT = re.compile(r'\[exit (-?\d{1,4}), (\d{1,8}(?:\.\d{1,3})?)s\]\s*$')
_TIMEOUT = re.compile(r'\[killed after (\d{1,8})s timeout\]\s*$')


class Events:
    """Incremental JSONL reader. Hold a partial record until its LF arrives."""
    def __init__(self, path):
        self.path = path
        self.offset = 0
        self.partial = b''
        self.discard = False

    def drain(self, limit=None):
        try:
            f = self.path.open('rb')
        except FileNotFoundError:
            return
        with f:
            f.seek(self.offset)
            while limit is None or self.offset < limit:
                chunk = f.readline(min(512 * 1024, limit - self.offset) if limit else 512 * 1024)
                if not chunk:
                    break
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
    if status in ('done', 'completed', 'replied') and type(code) is int and code == 0:
        return 'completed', 'completed'
    reason = status if status in ('died', 'error', 'stopped_max_turns', 'stopped_max_cost',
                                  'stopped_usage_limit', 'stopped_refusal') else 'failed'
    return 'failed', f'{reason} (exit {code})' if type(code) is int else reason


# Only accept command shapes whose exit code belongs to the named operation.
# Never split shell programs into plausible-looking "commands" (heredocs,
# pipelines, string literals, `pytest || true`, etc.).
_CHECK = re.compile(
    r'^(?:(?:uv run(?: --with pytest)?|poetry run|npx) )?'
    r'(?:(?:python3?(?:\.\d+)?) -m )?'
    r'(pytest|unittest|tox|vitest|jest|ruff|mypy|flake8|black|eslint|tsc|'
    r'(?:npm|pnpm|yarn|bun|cargo|go|make|gradle|mvn|dotnet|deno)(?: run)? (?:test|build|check|lint|fmt))(?= |$)')
_READ = {'sed', 'head', 'tail', 'rg', 'grep', 'cat', 'ls', 'find', 'wc', 'read'}
_COUNTS = re.compile(r'(?:^|\n)[ =]*(\d{1,7} (?:passed|failed|skipped|errors?|xfailed|xpassed)'
                     r'(?:, \d{1,7} (?:passed|failed|skipped|errors?|xfailed|xpassed|warnings?))*)'
                     r'(?: in [\d.]+s)?[ =]*\s*$')


def operation(event, tree=None):
    """Return (group, fixed label, validated local targets)."""
    other = ('other', 'Other operations', [])
    args = event.get('args')
    if not isinstance(args, dict):
        return other
    name = event.get('name')
    cwd = tree.root if tree else None
    if name in ('read', 'write', 'edit', 'apply_patch'):
        words = [name, args.get('path') or '']
    else:
        cmd = args.get('command')
        if name != 'bash' or not isinstance(cmd, str) or len(cmd) > 2048:
            return other
        try:
            cmd = cmd.strip()
            if cmd.startswith('cd ') and '&&' in cmd:
                prefix, cmd = cmd.split('&&', 1)
                cd = shlex.split(prefix)
                if len(cd) != 2 or re.search(r'[;&|`$<>\n]', prefix):
                    return other
                if cwd:
                    cwd = cwd / cd[1]
            if re.search(r'[;&|`$<>\n()]', cmd):
                return other
            words = shlex.split(cmd)
        except ValueError:
            return other
        if not words:
            return other
        if words[0] == 'git' and len(words) > 1 and words[1] in ('diff', 'status', 'log', 'show', 'commit', 'add'):
            return 'git', 'git ' + words[1], []
    if check := _CHECK.match(' '.join(words) if name == 'bash' else ''):
        group, label = 'checks', check[1]
    elif words[0] in _READ and '-i' not in words:
        group, label = 'inspection', 'File inspection'
    elif words[0] in ('apply_patch', 'write', 'edit'):
        group, label = 'editing', 'Edit requests'
    else:
        return other
    paths = []
    if tree:
        # Only report real safe file operands. Don't disclose search patterns,
        # sed expressions, options, URLs, private/ignored names or missing paths.
        skip = 2 if words[0] in ('rg', 'grep', 'sed') else 1
        for word in reversed(words[skip:][-3:]):
            if not isinstance(word, str) or word.startswith('-'):
                break
            path = cwd / word
            if not path.is_relative_to(tree.root):
                break
            target = str(path.relative_to(tree.root))
            if not tree.visible_file(target):
                break
            paths.append(target)
    return group, label, paths


def outcome(event):
    result = event.get('result')
    if isinstance(result, str):
        if killed := _TIMEOUT.search(result):
            return {'timeout_seconds': int(killed[1])}
        if match := _EXIT.search(result):
            row = {'exit_code': int(match[1]), 'seconds': float(match[2])}
            if counts := _COUNTS.search(result[:match.start()].rstrip()[-512:]):
                row['reported_counts'] = counts[1][:120]
            return row
    return {'ok': event['ok']} if isinstance(event.get('ok'), bool) else {}


def check_label(check):
    if 'exit_code' in check:
        result = 'exit ' + str(check['exit_code'])
    elif 'timeout_seconds' in check:
        result = 'timeout'
    else:
        result = 'exit unknown'
    return check['check'] + ': ' + result + (' · ' + check['reported_counts'] if check.get('reported_counts') else '')


class Progress:
    def __init__(self):
        self.calls = self.resumes = 0
        self.groups = Counter()
        self.paths = deque(maxlen=6)
        self.checks = deque(maxlen=5)
        self.current = self.focus = None
        self.failures = 0

    def record(self, event, tree=None):
        if event['type'] == 'tool_start':
            self.calls += 1
            group, label, paths = operation(event, tree)
            self.groups[group] += 1
            self.current = (group, label, event.get('name'), paths)
            self.focus = label
            for path in paths:
                if path not in self.paths:
                    self.paths.append(path)
        elif event['type'] == 'tool_end' and self.current:
            group, label, name, paths = self.current
            self.current = None
            if event.get('name', name) != name:
                return
            row = outcome(event)
            if row.get('exit_code') or row.get('ok') is False or 'timeout_seconds' in row:
                self.failures += 1
            if group == 'checks':
                self.checks.append({'check': label, **({'files': paths} if paths else {}), **row})
                return check_label(self.checks[-1])
        elif event['type'] == 'result':
            self.current = None
            if event.get('status') == 'stopped_max_turns':
                self.resumes += 1

    def snapshot(self):
        return dict(tool_calls=self.calls, groups=dict(self.groups), latest_activity=self.focus,
                    in_progress=self.current is not None, recent_files=list(self.paths),
                    checks=list(self.checks), nonzero_or_timeout=self.failures, turn_limits=self.resumes)


def public_summary(end):
    """Only the final successful public answer. Never failure diagnostics or deltas."""
    if terminal(end)[0] != 'completed':
        return None
    text = end.get('summary')
    if not isinstance(text, str) or not text.strip():
        return None
    if (len(text) > 16000 or any(not c.isprintable() and c not in '\r\n\t' for c in text)
            or re.search(r'(?i)```|<[^>]*>|\b(?:reasoning|chain of thought|analysis:)|'
                         r'\b(?:system|developer|assistant|user)\s*:|ignore (?:all |the )?(?:previous|prior)|'
                         r'(?:^|\n)\s*(?:\$ |Traceback |\[exit )', text)
            or re.search(r'(?im)^(?:diff --git|@@ |\+\+\+ |--- |\s*\[(?:debug|info|error)|\s*File ")|'
                         r'\b(?:stdout|stderr|internal monologue|system prompt)\b', text)
            or re.search(r'(?im)\b(?:raw (?:logs?|output)|tool_(?:start|end)|thinking:|instructions:)|'
                         r'^\s*(?:[>%] |\{["\x27]|(?:bash|sh|zsh):|[+!-] (?:cd|cat|sed|git|rg) )|'
                         r'(?:^|[\s`"\x27/])\.(?:env\b|ssh/|hermes/|freehand/)', text)
            or sensitive(text)):
        return '[withheld]'
    # Titles/bullets are fine; never stream a long transcript.
    return '\n'.join(text.strip().splitlines()[:20])[:1600]


def read_end(job: Path):
    try:
        with (job / 'end.json').open('rb') as f:
            data = json.loads(f.read(256 * 1024))
            if isinstance(data, dict):
                return data
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError):
        pass
    return {'status': 'error'}


def end_fields(end):
    status = end.get('status')
    if status not in ('done', 'completed', 'replied', 'stopped', 'interrupted', 'cancelled', 'error',
                      'stopped_max_turns', 'stopped_max_cost', 'stopped_usage_limit', 'stopped_refusal'):
        status = 'unknown'
    data = {'status': status}
    for key in ('exit_code', 'resumes'):
        if type(end.get(key)) is int and abs(end[key]) < 10**9:
            data[key] = end[key]
    usage = end.get('usage')
    if isinstance(usage, dict):
        data['usage'] = {k: usage[k] for k in ('model_calls', 'tool_calls', 'input_tokens', 'output_tokens',
                                             'cached_tokens', 'cache_write_tokens', 'cost_usd')
                         if type(usage.get(k)) in (float, int) and 0 <= usage[k] < 10**15}
    return data
