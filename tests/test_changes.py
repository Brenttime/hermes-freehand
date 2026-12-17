import os
import subprocess

import pytest

from fhplugin.changes import Worktree, _describe, safe_path, sensitive


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / 'project with spaces'
    root.mkdir()

    def git(*args):
        return subprocess.check_output(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                                        '-c', 'commit.gpgsign=false', *args], cwd=root, text=True).strip()

    git('init', '-q')
    (root / 'a file.py').write_text('first\nsecond\n')
    (root / '.gitignore').write_text('ignored*\n')
    git('add', '.')
    git('commit', '-qm', 'original')
    return root, git


def test_dirty_baseline_commit_repeated_changes_and_revert(repo):
    root, git = repo
    file = root / 'a file.py'
    file.write_text('staged unrelated\nsecond\n')
    git('add', '.')
    file.write_text('unstaged unrelated\nsecond\n')
    (root / 'previous.txt').write_text('preexisting\n')
    tree = Worktree(root, git('rev-parse', 'HEAD'))
    assert not tree.observe()
    file.write_text('unstaged unrelated\nthird\n')
    (root / 'new.txt').write_text('one\ntwo\n')
    git('add', '.')
    git('commit', '-qm', 'all before first sample')
    changes = {c.path: c for c in tree.observe()}
    assert changes.keys() == {'a file.py', 'new.txt'}
    assert 'edited a file.py +1 -1' in changes['a file.py'].label()
    assert '-second\n+third' in changes['a file.py'].diff
    assert 'unrelated' not in repr(changes)
    assert 'created new.txt +2 -0' in changes['new.txt'].label()
    assert not tree.observe()
    file.write_text('unstaged unrelated\nfourth\n')
    assert '-third\n+fourth' in tree.observe()[0].diff
    (root / 'new.txt').unlink()
    assert 'deleted new.txt +0 -2' in tree.observe()[0].label()
    assert not tree.observe()


def test_fixed_head_subdirectory_and_new_untracked_file(repo):
    root, git = repo
    sub = root / 'subdir'
    sub.mkdir()
    file = sub / 'nested.txt'
    file.write_text('old\n')
    git('add', '.')
    git('commit', '-qm', 'nested')
    tree = Worktree(sub, git('rev-parse', 'HEAD'))
    file.write_text('new\n')
    (root / 'outside.txt').write_text('elsewhere')
    git('commit', '-qam', 'fast')
    (sub / 'brand new').write_text('data')
    changes = {c.path: c for c in tree.observe()}
    assert set(changes) == {'nested.txt', 'brand new'}
    assert '-old\n+new' in changes['nested.txt'].diff
    assert 'created brand new +1 -0' in changes['brand new'].label()
    file.write_text('old\n')
    assert '-new\n+old' in tree.observe()[0].diff


def test_ignored_forced_add_secret_binary_and_links(repo, tmp_path):
    root, git = repo
    tree = Worktree(root, git('rev-parse', 'HEAD'))
    outside = tmp_path / 'elsewhere'
    outside.write_text('private material')
    (root / 'link').symlink_to(outside)
    (root / 'linked_dir').symlink_to(tmp_path, target_is_directory=True)
    (root / 'ignored.txt').write_text('private material')
    (root / '.env.local').write_text('private material')
    (root / 'id_rsa').write_text('private material')
    (root / 'normal.txt').write_text('API_KEY = "private material"\n')
    (root / 'normal2.txt').write_text('-----BEGIN PRIVATE KEY-----\nprivate material\n')
    (root / 'normal3.txt').write_text('sk-private-material\n')
    (root / 'binary.txt').write_bytes(b'private material\0')
    git('add', '-f', '.')
    git('commit', '-qm', 'even ignored now committed')
    changes = {c.path: c for c in tree.observe()}
    assert set(changes) == {'normal.txt', 'normal2.txt', 'normal3.txt', 'binary.txt'}
    assert 'private material' not in str(changes) and 'sk-private' not in str(changes)
    assert changes['normal.txt'].omitted == 'redacted' and changes['binary.txt'].omitted == 'binary'
    assert not tree.observe()


def test_swapped_directory_does_not_follow_link(repo, tmp_path):
    root, git = repo
    nested = root / 'nested'
    nested.mkdir()
    (nested / 'data').write_text('before')
    git('add', '.')
    git('commit', '-qm', 'directory')
    tree = Worktree(root, git('rev-parse', 'HEAD'))
    nested.rename(tmp_path / 'moved')
    (tmp_path / 'data').write_text('must not be read')
    nested.symlink_to(tmp_path, target_is_directory=True)
    (root / 'safe').write_text('expected')
    assert set({c.path: c for c in tree.observe()}) == {'safe'}
    with pytest.raises(ValueError):
        Worktree(nested, None)


def test_bounded_preview_with_full_counts_and_no_follow(repo):
    root, git = repo
    tree = Worktree(root, git('rev-parse', 'HEAD'))
    (root / 'many').write_text('safe text ' * 20 + '\n' + 'new\n' * 200)
    (root / 'huge').write_bytes(b'X' * 150000)
    os.mkfifo(root / 'fifo')
    changes = {c.path: c for c in tree.observe()}
    assert changes.keys() == {'many'}
    assert changes['many'].added == 201 and changes['many'].diff.count('\n+new') == 200


def test_empty_repository(tmp_path):
    subprocess.check_call(['git', 'init', '-q'], cwd=tmp_path)
    tree = Worktree(tmp_path, None)
    (tmp_path / 'first').write_text('hello\n')
    assert 'created first +1 -0' in tree.observe()[0].label()


def test_ignore_rule_removed_does_not_expose_original_and_long_safe_path(repo):
    root, git = repo
    ignored = root / 'ignored-dir'
    ignored.mkdir()
    (ignored / 'local.txt').write_text('not ours')
    tree = Worktree(root, git('rev-parse', 'HEAD'))
    (root / '.gitignore').unlink()
    file = root / 'components' / 'assistant-ui' / 'tool' / 'progress' / 'safe.ts'
    file.parent.mkdir(parents=True)
    file.write_text('let n = 1;\n')
    changes = {c.path: c for c in tree.observe()}
    assert 'not ours' not in str(changes)
    assert 'components/assistant-ui/tool/progress/safe.ts' in changes


def test_private_job_state_inside_project_is_never_projected(repo):
    root, git = repo
    job = root / 'custom-storage' / 'job'
    job.mkdir(parents=True)
    tree = Worktree(root, git('rev-parse', 'HEAD'), job)
    (job / 'events.jsonl').write_text('{"type":"reasoning","delta":"private material"}\n')
    (job / 'env').write_text('private material')
    (root / 'public').write_text('changed')
    assert set({c.path: c for c in tree.observe()}) == {'public'}


def test_forced_hermes_redactor_can_veto_preview(repo, monkeypatch):
    import sys
    from types import SimpleNamespace

    calls = []

    def redact(patch, *, force):
        assert force is True
        calls.append(patch)
        return 'withheld' if 'test_negative' in patch or patch == 'blocked.py' else patch

    monkeypatch.setitem(sys.modules, 'agent.redact', SimpleNamespace(redact_sensitive_text=redact))
    root, git = repo
    tree = Worktree(root, git('rev-parse', 'HEAD'))
    source = '    def test_negative_raises_value_error(self):\n        pass\n'
    (root / 'safe.py').write_text(source)
    (root / 'blocked.py').write_text('pass\n')
    change, = tree.observe()
    assert change.label() == 'created safe.py +2 -0 (redacted)' and change.diff is None
    assert 'blocked.py' in calls and '\n' + source in calls


def test_no_partial_or_ambiguous_inline_stats(repo):
    root, git = repo
    tree = Worktree(root, git('rev-parse', 'HEAD'))
    (root / 'many.txt').write_text('an ordinary line\n' * 1900)
    (root / 'header.txt').write_text('++abc\n')
    (root / 'data.log').write_text('hidden\n')
    changes = {c.path: c for c in tree.observe()}
    assert changes['many.txt'].added == 1900 and changes['many.txt'].omitted == 'large'
    assert changes['header.txt'].added == 1 and changes['header.txt'].omitted == 'unsupported'
    assert not any(c.diff for c in changes.values()) and 'hidden' not in str(changes)


def test_only_plain_python_test_declarations_exempt_from_length():
    name = 'test_negative_raises_value_error'
    declaration = f'    def {name}(self):\n'
    source = declaration + '        pass\n'
    assert declaration in _describe('test_grove.py', None, source.encode()).diff
    assert declaration in _describe('test_grove.py', source.encode(), None).diff
    assert sensitive(source) and not safe_path(name + '.py')
    assert _describe('example.txt', None, source.encode()).omitted == 'redacted'
    for unsafe in [f'x = "{name}"', f'# {declaration}', declaration.rstrip() + ' # comment',
                   f'def {name}(x="value"):', 'def test_github_pat_raises_value_error(self):',
                   'def test_missing_api_key_raises_value_error(self):',
                   'def test_raises_password_format_error(self):',
                   'def test_opaque_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa(self):',
                   source + 'x = "' + 'a' * 32 + '"', source + 'token = "abc"',
                   source + 'x = "https://example.org"', source + 'x = "ghp_abcdef"']:
        for old, new in [(source, unsafe), (unsafe, source)]:
            change = _describe('test_grove.py', old.encode(), new.encode())
            assert change.diff is None and change.omitted == 'redacted'
