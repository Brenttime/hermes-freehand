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
from fhplugin import activity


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
    cmd = 'uv run --with pytest python -m pytest -q tests --token=hidden && cat /private/file'
    assert activity.operation({'name': 'bash', 'args': {'command': cmd}}) == 'uv run --with pytest python -m pytest -q tests → cat'
    assert activity.operation({'name': 'bash', 'args': {'command': 'cat > .env <<EOF\nhidden\nEOF'}}) == 'cat'
    assert activity.operation({'name': 'hidden'}) == 'tool'
    assert 'hidden' not in activity.outcome({'result': 'hidden'})
    assert 'failed (exit 1' in activity.outcome({'result': 'hidden\n[exit 1, 0.1s]'})
    assert 'timeout' in activity.outcome({'result': '[killed after 30s timeout]'})
    assert 'failed' == activity.outcome({'ok': False})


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
    monkeypatch.setattr(plugin, 'time', SimpleNamespace(sleep=lambda _: None, strftime=time.strftime))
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
    wait(lambda: any(kind == 'subagent.tool' for kind, *_ in events))
    (work / 'active.py').write_text('active = True\n')
    wait(lambda: 'active.py +1 -0' in str(events))  # independent of tool_end/status/result
    write(job, {'type': 'tool_end', 'name': 'bash', 'result': 'hidden\n2 failed, 1 passed\n[exit 1, 0.8s]'})
    wait(lambda: 'failed (exit 1' in str(events))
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


def test_non_desktop_fallback_and_unowned_callback(gateway, tmp_path):
    _, records, _ = gateway
    parent = SimpleNamespace(tool_progress_callback=Mock())
    args = {'task': 'do something', 'workdir': str(tmp_path), 'provider': 'default'}
    for caller in (parent, SimpleNamespace()):
        response = json.loads(plugin.handle_run(args, parent_agent=caller))
        assert response['success'] and 'notice' in response['note']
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
