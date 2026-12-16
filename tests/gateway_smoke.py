"""Opt-in integration probe, run with installed Hermes' Python (see README).

No gateway process, services or agents launched. Replace only the terminal
launcher/unit and author fixture JSONL in a temporary Git worktree.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock


def wait(predicate):
    until = time.monotonic() + 8
    while not predicate():
        assert time.monotonic() < until, 'missing gateway event'
        time.sleep(.05)


def probe(root):
    from agent.subagent_lifecycle import bind_subagent_parent
    from gateway.session_context import set_session_vars, clear_session_vars
    from tui_gateway import server
    from tui_gateway.transport import bind_transport, reset_transport

    spec = importlib.util.spec_from_file_location('probe_plugin', Path(__file__).resolve().parents[1] / '__init__.py')
    plugin = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = plugin
    spec.loader.exec_module(plugin)
    plugin.JOBS = root / 'jobs'
    plugin._state = lambda _: 'running'
    plugin._CTX = Mock()
    plugin._CTX.dispatch_tool.return_value = '{"session_id":"fixture-only"}'
    plugin.shutil = SimpleNamespace(which=lambda *a, **kw: 'fixture-only')
    plugin.subprocess = SimpleNamespace(run=subprocess.run)  # forbid fallback launches
    repo = root / 'repo'
    repo.mkdir()

    def git(*args):
        subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.org', *args],
                       cwd=repo, check=True, capture_output=True)

    git('init')
    git('commit', '--allow-empty', '-m', 'start')
    sid = 'runtime-probe'
    frames = []
    transport = SimpleNamespace(write=lambda f: frames.append(f['params']) or True, close=lambda: None)
    agent = SimpleNamespace(session_id='durable-id', **server._agent_cbs(sid))
    session = {'session_key': agent.session_id, 'transport': transport, 'agent': agent}
    server._sessions[sid] = session

    def rpc(method, **kw):
        response = server.dispatch({'jsonrpc': '2.0', 'id': 1, 'method': 'subagent.' + method,
                                    'params': {'session_id': sid, **kw}}, transport)
        assert 'result' in response, response
        return response['result']

    token = bind_transport(transport)
    record = server._current_runtime_session_record.set(session)
    tokens = set_session_vars(ui_session_id=sid)
    try:
        server._emit('message.start', sid)
        with bind_subagent_parent(agent):
            job = json.loads(plugin.handle_run({'task': 'do not display', 'workdir': str(repo),
                                                'provider': 'freehand-default'}, session_id=agent.session_id))
        assert plugin._CTX.dispatch_tool.call_args.args[1]['notify']
        server._emit('message.complete', sid, {'text': 'parent returned'})
    finally:
        clear_session_vars(tokens)
        reset_transport(token)
        server._current_runtime_session_record.reset(record)
    path = plugin.JOBS / job['job_id']
    log = path / 'events.jsonl'
    log.write_text('{"type":"reasoning","delta":"hidden"}\n'
                   '{"type":"tool_start","name":"bash","args":{"command":"pytest -q tests"}}\n')
    wait(lambda: frames[-1]['type'] == 'subagent.tool')
    (repo / 'sample.py').write_text('value = 42\n')
    git('add', '.')
    git('commit', '-m', 'quick edit')
    with log.open('a') as f:
        f.write('{"type":"tool_end","name":"bash","result":"hidden\\n2 passed\\n[exit 0, 0.1s]"}\n')
    wait(lambda: 'sample.py +1 -0' in str(frames))
    time.sleep(5.1)  # cross the Desktop subagent.list refresh interval
    rows = rpc('list')['subagents']
    assert len(rows) == 1 and rows[0]['tool_count'] == 1, rows
    tail = rpc('tail', subagent_id=rows[0]['subagent_id'])['text']
    assert '+value = 42' in tail and '2 passed' in tail, tail
    (path / 'end.json').write_text('{"status":"done","exit_code":0}')
    wait(lambda: frames[-1]['type'] == 'subagent.complete')
    wait(lambda: not rpc('list')['subagents'])
    assert frames[-1]['payload']['status'] == 'completed'
    assert all(f['session_id'] == sid for f in frames)
    assert not any(s in str(frames) + tail for s in ('hidden', 'do not display'))
    assert [f['type'] for f in frames].index('message.complete') < [f['type'] for f in frames].index('subagent.tool')
    print(' → '.join(f['type'] for f in frames), file=sys.stderr)
    print('Roster after 5s:', len(rows), '→ 0; subagent.tail:', tail, file=sys.stderr)
    server._sessions.pop(sid)
    return frames, rows


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as directory:
        os.environ.update(HOME=directory, HERMES_HOME=directory + '/.hermes', HERMES_DISABLE_LAZY_INSTALLS='1')
        probe(Path(directory))
