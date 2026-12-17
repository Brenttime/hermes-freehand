import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import fhplugin as plugin
from fhplugin import activity, progress


def wait(predicate):
    until = time.monotonic() + 5
    while not predicate():
        assert time.monotonic() < until
        time.sleep(.02)


def write(path, *events):
    with (path / 'events.jsonl').open('a') as f:
        for event in events:
            f.write(json.dumps(event) + '\n')


def test_incremental_malformed_partial_large_and_resumed(tmp_path):
    log = tmp_path / 'events.jsonl'
    events = activity.Events(log)
    assert not list(events.drain())
    log.write_bytes(b'{oops}\nnull\n' + b'a' * 600000 + b'\n{"type":"tool_st')
    assert not list(events.drain())
    with log.open('ab') as f:
        f.write(b'art","name":"bash"}\n')
    assert list(events.drain()) == [{'type': 'tool_start', 'name': 'bash'}]
    write(tmp_path, {'type': 'reasoning'}, {'type': 'text'}, {'type': 'tool_end'},
          {'type': 'result', 'status': 'stopped_max_turns'}, {'type': 'tool_start'})
    assert [e['type'] for e in events.drain()] == ['tool_end', 'result', 'tool_start']
    assert not list(events.drain())


def test_command_allowlist_and_real_json_footers():
    def operation(cmd):
        return progress.operation({'name': 'bash', 'args': {'command': cmd}})[:2]

    assert operation('cd /tmp && uv run --with pytest python -m pytest -q tests') == ('checks', 'pytest')
    for cmd in ('pytest -q && cat /private/file', 'python3 -B -m unittest -v || true', 'pytest || true',
                "echo 'pytest'", 'cd /tmp; pytest', 'echo hi | pytest', 'pytest > output'):
        assert operation(cmd) == ('other', None)
    assert progress.outcome({'result': 'hidden'}) == {}
    assert progress.outcome({'result': 'hidden\n[exit 1, 0.1s]'}) == {'exit_code': 1, 'seconds': .1}
    assert progress.outcome({'result': '[killed after 30s timeout]'}) == {'timeout_seconds': 30}
    assert progress.outcome({'ok': False}) == {'ok': False}


@pytest.mark.parametrize('status,code,expected', [
    ('done', 0, 'completed'), ('done', 1, 'failed'), ('error', 0, 'failed'),
    ('stopped', 130, 'interrupted'), ('stopped_max_turns', 0, 'failed'), ('died', None, 'failed')])
def test_terminal_mapping(status, code, expected):
    assert activity.terminal({'status': status, 'exit_code': code})[0] == expected


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    records = {}
    sessions = {}
    sid = 'owner'
    registry = SimpleNamespace(_active_subagents_lock=threading.RLock(),
                               _register_subagent=lambda row: records.update({row['subagent_id']: row}),
                               _unregister_subagent=lambda key, agent: records.pop(key))
    server = SimpleNamespace(_sessions=sessions, _current_session_steer_authority=lambda key: (object(), sessions.get(key)))
    monkeypatch.setitem(sys.modules, 'tui_gateway.server', server)
    monkeypatch.setitem(sys.modules, 'gateway.session_context', SimpleNamespace(get_session_env=lambda *_: sid))
    monkeypatch.setitem(sys.modules, 'agent.subagents', SimpleNamespace(registry=registry))
    monkeypatch.setattr(plugin, 'JOBS', tmp_path / 'jobs')
    monkeypatch.setattr(plugin, 'shutil', SimpleNamespace(which=lambda *a, **kw: 'stub'))
    monkeypatch.setattr(plugin, 'time', SimpleNamespace(sleep=lambda _: None, strftime=time.strftime, time=time.time))
    monkeypatch.setattr(plugin, '_state', lambda _: 'running')
    monkeypatch.setattr(plugin, 'subprocess', SimpleNamespace(run=subprocess.run))
    monkeypatch.setattr(plugin, '_CTX', Mock())
    plugin._CTX.dispatch_tool.return_value = '{"session_id":"mock"}'
    monkeypatch.setattr(plugin, '_sh', lambda *a, **kwargs: (0, '') if a[0] == 'systemctl' else (1, ''))

    def launch(key, dispatch=None):
        nonlocal sid
        sid = key
        work = tmp_path / key
        work.mkdir()
        subprocess.run(['git', 'init', '-q'], cwd=work, check=True)
        events = []
        parent = SimpleNamespace(tool_progress_callback=lambda kind, name, text, **kw: events.append((kind, text, kw)))
        sessions[sid] = {'agent': parent, 'transport': object()}
        plugin._CTX.dispatch_tool.side_effect = dispatch
        response = json.loads(plugin.handle_run({'workdir': str(work), 'task': 'hidden', 'provider': 'default'},
                                                session_id='not-the-ui-session', parent_agent=parent))
        assert response['success']
        job = plugin.JOBS / response['job_id']
        wait(lambda: events)
        assert events[0][0] == 'subagent.start'
        return job, work, events

    yield launch, records, sessions
    sessions.clear()
    wait(lambda: not records)


def test_durable_launch_live_updates_after_return_and_stop(gateway):
    launch, records, sessions = gateway
    job, work, events = launch('first')
    args = plugin._CTX.dispatch_tool.call_args.args[1]
    assert args['notify'] and args['background'] and args['persist_on_release'] and 'systemd-run' in args['command']
    sid = 'freehand-' + job.name
    sessions['first']['agent'].tool_progress_callback = None  # original callback was captured
    tail = Path(records[sid]['agent']._live_transcript_path)
    write(job, {'type': 'reasoning', 'delta': 'hidden'}, {'type': 'text', 'delta': 'hidden'},
          {'type': 'tool_start', 'name': 'bash', 'args': {'command': 'pytest -q tests --key=hidden'}})
    wait(lambda: 'pytest' in str(events))
    (work / 'active.py').write_text('active = True\n')
    wait(lambda: 'active.py +1 -0' in str(events))  # independent of tool_end/status/result
    write(job, {'type': 'tool_end', 'name': 'bash', 'result': 'hidden\n2 failed, 1 passed\n[exit 1, 0.8s]'})
    wait(lambda: 'pytest: exit 1' in str(events))
    assert '2 failed, 1 passed' in tail.read_text()
    assert 'hidden' not in tail.read_text() + str(events)
    assert events[-1][2]['files_written'] == ['active.py']
    assert all(e[2]['subagent_id'] == sid for e in events)
    assert not (job / 'end.json').exists()
    records[sid]['agent'].interrupt()
    wait(lambda: sid not in records and not tail.exists())
    assert events[-1][2]['status'] == 'interrupted'
    assert json.loads((job / 'end.json').read_text())['status'] == 'stopped'


def test_baseline_before_dispatch_and_immediate_finish(gateway):
    launch, records, _ = gateway

    def dispatch(tool, args, **kw):
        job = next(plugin.JOBS.iterdir())
        Path(args['workdir'], 'fast').write_text('observed\n')
        write(job, {'type': 'tool_start', 'name': 'bash', 'args': {'command': 'git add .'}},
              {'type': 'result', 'status': 'stopped_max_turns'}, {'type': 'tool_start', 'name': 'bash'})
        (job / 'end.json').write_text('{"status":"done","exit_code":0,"summary":"hidden"}')
        return '{"session_id":"fixture"}'

    _, _, events = launch('fast', dispatch)
    wait(lambda: not records)
    assert 'fast +1 -0' in str(events) and 'hidden' not in str(events)
    assert events[-1][0] == 'subagent.complete' and events[-1][2]['status'] == 'completed'
    assert events[-1][2]['tool_count'] == 2


def test_concurrent_jobs_failures_and_session_reuse(gateway):
    launch, records, sessions = gateway
    one, first, a = launch('one')
    two, second, b = launch('two')
    assert len(records) == 2
    (first / 'only_first').write_text('hello\n')
    (second / 'only_second').write_text('hello\n')
    (one / 'end.json').write_text('{"status":"error","exit_code":1}')
    write(two, {'type': 'tool_start', 'name': 'bash', 'args': {'command': 'npm test'}})
    wait(lambda: a[-1][0] == 'subagent.complete' and 'npm test' in str(b) and 'only_second' in str(b))
    assert 'only_first' in str(a)
    assert 'only_first' not in str(b) and 'only_second' not in str(a)
    assert a[-1][2]['status'] == 'failed' and 'npm test' in str(b)
    sessions['two'] = dict(sessions['two'])  # new generation, same public id
    write(two, {'type': 'tool_start', 'name': 'bash', 'args': {'command': 'pytest'}})
    wait(lambda: not records)
    assert 'pytest' not in str(b)
    wait(lambda: json.loads((two / 'live_activity.json').read_text())['reason'] == 'session_detached')


def test_non_desktop_fallback_and_unowned_callback(gateway, tmp_path):
    _, records, _ = gateway
    parent = SimpleNamespace(tool_progress_callback=Mock())
    args = {'task': 'do something', 'workdir': str(tmp_path), 'provider': 'default'}
    for caller, reason in ((parent, 'no_tui_owner'), (SimpleNamespace(), 'no_progress_callback')):
        response = json.loads(plugin.handle_run(args, parent_agent=caller))
        assert response['success'] and response['mode'] == 'async' and 'notice' in response['note']
        assert plugin._CTX.dispatch_tool.call_args.args[1]['notify'] is True
        live = response['live_activity']
        assert not live['attached'] and live['reason'] == reason
        assert live == json.loads(plugin.handle_status({'job_id': response['job_id']}))['live_activity']
    assert not records and not parent.tool_progress_callback.called


def test_overlapping_workdirs_do_not_mix_changes(gateway):
    launch, records, _ = gateway
    one, root, a = launch('shared')
    two, _, b = launch('shared/sub')
    (root / 'sub' / 'note').write_text('ambiguous')
    (root / 'note').write_text('ambiguous')
    for job in (one, two):
        write(job, {'type': 'tool_start', 'name': 'bash', 'args': {'command': 'git diff'}})
        (job / 'end.json').write_text('{"status":"done","exit_code":0}')
    wait(lambda: not records)
    for events in (a, b):
        assert 'git diff' in str(events) and 'ambiguous' not in str(events)


def test_lost_unit_finalizes_without_end_file(gateway, monkeypatch):
    launch, records, _ = gateway
    clock = iter(range(0, 100, 6))
    monkeypatch.setattr(activity, 'time', SimpleNamespace(time=time.time, monotonic=lambda: next(clock), sleep=lambda _: None))
    monkeypatch.setattr(plugin, '_state', lambda _: 'died')
    _, _, events = launch('lost')
    wait(lambda: not records)
    assert events[-1][0] == 'subagent.complete' and events[-1][2]['status'] == 'failed'
    assert 'died' in events[-1][1]


@pytest.mark.parametrize('stage', ['import', 'prepare', 'thread_start', 'registration', 'callback'])
def test_activity_failure_does_not_break_job(gateway, tmp_path, monkeypatch, stage):
    _, records, sessions = gateway
    fail = Mock(side_effect=RuntimeError('hidden exception data'))
    parent = SimpleNamespace(tool_progress_callback=fail)
    sessions['owner'] = {'agent': parent, 'transport': object()}
    if stage == 'import':
        monkeypatch.setitem(sys.modules, 'fhplugin.activity', None)
    elif stage == 'prepare':
        monkeypatch.setattr(activity, 'prepare', fail)
    elif stage == 'thread_start':
        monkeypatch.setattr(plugin, 'threading', SimpleNamespace(Thread=fail))
    elif stage == 'registration':
        registry = sys.modules['agent.subagents'].registry
        monkeypatch.setattr(registry, '_register_subagent', fail)
    args = {'task': 'hidden task', 'workdir': str(tmp_path), 'provider': 'default'}
    result = json.loads(plugin.handle_run(args, parent_agent=parent))
    assert result['success'] and result['state'] == 'running'
    assert not result['live_activity']['attached'] and result['live_activity']['reason']
    path = plugin.JOBS / result['job_id'] / 'live_activity.json'
    wait(lambda: json.loads(path.read_text())['reason'] == stage + '_failed')
    assert not records and path.stat().st_size < 512
    assert 'hidden' not in path.read_text() and str(tmp_path) not in path.read_text()


def test_watcher_failure_after_start_is_persisted(gateway, monkeypatch):
    launch, records, _ = gateway
    job, work, _ = launch('active')
    path = job / 'live_activity.json'
    wait(lambda: json.loads(path.read_text())['attached'])
    monkeypatch.setattr(activity.Events, 'drain', Mock(side_effect=RuntimeError('hidden error')))
    wait(lambda: json.loads(path.read_text())['reason'] == 'watch_failed')
    assert not records and not (job / 'end.json').exists()
    assert not json.loads(path.read_text())['attached']
    assert path.stat().st_size < 512 and 'hidden' not in path.read_text() and str(work) not in path.read_text()


def test_gateway_requires_exact_turn_and_live_owner(monkeypatch):
    import threading

    class Turn:
        def progress_callback(self, *args):
            pass  # emulate TurnRunner swallowing a failed publish

    monkeypatch.setitem(sys.modules, 'gateway.run_turn_runner', SimpleNamespace(TurnRunner=Turn))
    monkeypatch.setitem(sys.modules, 'gateway.session_contract', SimpleNamespace(SessionRef=lambda p, s: (p, s)))
    monkeypatch.setitem(sys.modules, 'gateway.config', SimpleNamespace(Platform=SimpleNamespace(LOCAL='local')))
    parent = object()
    source = SimpleNamespace(platform='local', chat_id='owner')
    stream = SimpleNamespace(lock=threading.RLock(), sequence=0)
    session = SimpleNamespace(source=source, event_stream=stream)
    authority = SimpleNamespace(sessions={'owner': session}, profile_id='test', agent=lambda ref: parent,
                                executing={'owner': 2}, adopted={'owner': (2, parent)})
    turn = Turn()
    callback = turn.progress_callback
    turn._ctx = SimpleNamespace(progress_callback=callback, source=source, agent_holder=[parent])
    turn._approval_owner = (authority, 'owner', 2)
    with pytest.raises(activity._Detached, match='parent_mismatch'):
        activity._gateway_binding(turn, callback, object())
    with pytest.raises(activity._Detached, match='callback_mismatch'):
        activity._gateway_binding(turn, Turn().progress_callback, parent)
    publish, attached = activity._gateway_binding(turn, callback, parent)
    authority.executing.clear()
    with pytest.raises(activity._Detached, match='stale_turn'):
        activity._gateway_binding(turn, callback, parent)
    assert attached()  # original watcher can outlive the executing claim
    with pytest.raises(activity._Detached, match='event_not_published'):
        publish('subagent.progress')
    authority.sessions['owner'] = SimpleNamespace(**vars(session))  # equal, not identical
    assert not attached()
    with pytest.raises(activity._Detached, match='session_detached'):
        publish('subagent.progress')


def test_inspection_wall_collapses_to_one_group_and_real_paths(gateway):
    launch, records, _ = gateway
    job, repo, events = launch('grouped')
    (repo / 'parser.py').write_text('visible')
    (repo / '.env').write_text('private')
    for i in range(48):
        cmd = f"cd {repo} && sed -n '1,4p' " + ('parser.py' if i != 3 else '.env')
        write(job, {'type': 'tool_start', 'name': 'bash', 'args': {'command': cmd}})
        write(job, {'type': 'tool_end', 'name': 'bash', 'result': 'hidden\n[exit 0, 0.0s]'})
        if i == 4:
            wait(lambda: 'File inspection' in str(events))
    write(job, {'type': 'tool_start', 'name': 'bash', 'args': {'command': 'python -m pytest -q parser.py'}})
    write(job, {'type': 'tool_end', 'name': 'bash', 'result': 'hidden\n4 passed in 1.2s\n[exit 0, 1.3s]'})
    (job / 'end.json').write_text('{"status":"done","exit_code":0}')
    wait(lambda: not records)
    text = ' '.join(e[1] for e in events)
    assert 'File inspection: parser.py' in text and text.count('File inspection') == 1
    assert 'pytest: exit 0 · 4 passed' in text
    assert not any(s in text for s in (' sed ', 'cd ', '#48', '.env', 'hidden', 'OK (exit'))
    assert events[-1][2]['tool_count'] == 49


@pytest.mark.parametrize('suffix, code, expected', [
    ('OK', 0, 'Ran 3 tests · OK'), ('OK (skipped=1)', 0, 'Ran 3 tests · OK (skipped=1)'),
    ('FAILED (failures=1, errors=2)', 1, 'Ran 3 tests · FAILED (failures=1, errors=2)'),
    ('OK\nextra output', 1, None), ('FAILED (errors=hidden)', 1, None), ('OK (hidden)', 0, None),
])
def test_standalone_unittest_suffix(suffix, code, expected):
    p = progress.Progress()
    p.record({'type': 'tool_start', 'name': 'bash', 'args': {'command': 'python3 -B -m unittest -v'}})
    result = f'hidden\nRan 3 tests in 0.000s\n\n{suffix}\n[exit {code}, 0.1s]'
    label = p.record({'type': 'tool_end', 'name': 'bash', 'result': result})
    assert label.startswith(f'unittest: exit {code}') and p.checks[0].get('reported_counts') == expected
    assert 'hidden' not in str(p.snapshot()) + label
    assert progress.outcome({'result': 'hidden[exit 0, 0.2s]'}) == {}


def test_compound_and_opaque_calls_never_claim_test_exits(tmp_path):
    commands = ["git status --short ; ls . ; cat x.py", "cat x.py ; git status --short",
                "ssh example 'python3 -B -m unittest -v && false'",
                "cd sub && python3 - <<'PY'\nprint('pytest')\nPY\nscp x example:",
                "apply_patch <<'PATCH'\n" + 'hidden' * 500 + "\nPATCH\npytest",
                "cd sub && cat > x.py <<'PY'\npytest\nPY\nssh example 'pytest'", 'sleep 5', 'unknown']
    for command in commands:
        write(tmp_path, {'type': 'tool_start', 'name': 'bash', 'args': {'command': command, 'description': 'hidden'}},
              {'type': 'tool_end', 'name': 'bash', 'result': 'Ran 3 tests in 0.1s\n\nOK\n[exit 1, 1.2s]'})
    data = plugin._progress(tmp_path)
    assert data['groups'] == dict(git=1, inspection=1, remote=1, scripts=1, editing=2, waiting=1, other=1)
    assert data['latest_activity'] == 'Edit requests' and data['nonzero_or_timeout'] == len(commands)
    assert not data['checks'] and not data['recent_files']
    assert not any(s in str(data) for s in ('hidden', 'example', 'x.py', 'Other', 'pytest', 'OK'))


def test_live_heredoc_paths_are_local_and_verified(tmp_path):
    root = tmp_path / 'checkout'
    sub = root / 'source'
    sub.mkdir(parents=True)
    subprocess.run(['git', 'init', '-q'], cwd=root, check=True)
    (root / '.gitignore').write_text('ignored.py\n')
    for name in ('grove.py', 'ignored.py', '.env', 'token.py'):
        (sub / name).write_text('pass\n')
    (sub / 'link.py').symlink_to(sub / 'grove.py')
    tree = activity.Worktree(root, None)
    for name in ('grove.py', 'ignored.py', '.env', 'token.py', 'missing', 'link.py', '../.gitignore', '/etc/hosts'):
        cmd = f"cd {sub} && cat > {name} <<'PY'\nhidden\nPY"
        event = {'name': 'bash', 'args': {'command': cmd, 'description': 'hidden'}}
        paths = ['source/grove.py'] if name == 'grove.py' else []
        assert progress.operation(event, tree) == ('editing', 'Edit requests', paths)
    for cmd in ('pytest -k source/grove.py', 'rg -n source/grove.py', 'grep -e source/grove.py'):
        assert progress.operation({'name': 'bash', 'args': {'command': cmd}}, tree)[2] == []
