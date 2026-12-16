import os
import subprocess

import pytest

from fhplugin.changes import Worktree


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
    changes = dict(tree.observe())
    assert changes.keys() == {'a file.py', 'new.txt'}
    assert 'edited a file.py +1 -1' in changes['a file.py']
    assert '-second\n+third' in changes['a file.py']
    assert 'unrelated' not in repr(changes)
    assert 'created new.txt +2 -0' in changes['new.txt']
    assert not tree.observe()
    file.write_text('unstaged unrelated\nfourth\n')
    assert '-third\n+fourth' in tree.observe()[0][1]
    (root / 'new.txt').unlink()
    assert 'deleted new.txt +0 -2' in tree.observe()[0][1]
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
    changes = dict(tree.observe())
    assert set(changes) == {'nested.txt', 'brand new'}
    assert '-old\n+new' in changes['nested.txt']
    assert 'created brand new +1 -0' in changes['brand new']
    file.write_text('old\n')
    assert '-new\n+old' in tree.observe()[0][1]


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
    changes = dict(tree.observe())
    assert set(changes) == {'normal.txt', 'normal2.txt', 'normal3.txt', 'binary.txt'}
    assert 'private material' not in str(changes) and 'sk-private' not in str(changes)
    assert 'redacted' in changes['normal.txt'] and '(binary)' in changes['binary.txt']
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
    assert set(dict(tree.observe())) == {'safe'}
    with pytest.raises(ValueError):
        Worktree(nested, None)


def test_bounded_preview_with_full_counts_and_no_follow(repo):
    root, git = repo
    tree = Worktree(root, git('rev-parse', 'HEAD'))
    (root / 'many').write_text('safe text ' * 20 + '\n' + 'new\n' * 200)
    (root / 'huge').write_bytes(b'X' * 150000)
    os.mkfifo(root / 'fifo')
    changes = dict(tree.observe())
    assert changes.keys() == {'many'}
    assert '+201 -0' in changes['many'] and len(changes['many']) < 700 and changes['many'].endswith('…')


def test_empty_repository(tmp_path):
    subprocess.check_call(['git', 'init', '-q'], cwd=tmp_path)
    tree = Worktree(tmp_path, None)
    (tmp_path / 'first').write_text('hello\n')
    assert 'created first +1 -0' in tree.observe()[0][1]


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
    changes = dict(tree.observe())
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
    assert set(dict(tree.observe())) == {'public'}


def test_forced_hermes_redactor_can_veto_preview(repo, monkeypatch):
    import sys
    from types import SimpleNamespace

    calls = []

    def redact(patch, *, force):
        calls.append(force)
        return 'withheld'

    monkeypatch.setitem(sys.modules, 'agent.redact', SimpleNamespace(redact_sensitive_text=redact))
    root, git = repo
    tree = Worktree(root, git('rev-parse', 'HEAD'))
    (root / 'safe.py').write_text('sensitive per host policy\n')
    assert tree.observe() == [('safe.py', 'created safe.py +1 -0\n[diff redacted]')]
    assert calls == [True]
