"""Opt-in installed-Hermes test. Run as a separate process (see README)."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace


def setup(root):
    home = root / 'hermes-test-home'
    plugin = home / 'plugins/freehand'
    plugin.mkdir(parents=True)
    for name in ('__init__.py', 'activity.py', 'changes.py', 'plugin.yaml', 'runner.sh'):
        shutil.copyfile(Path(__file__).resolve().parents[1] / name, plugin / name)
    # Even the fallback launcher must never reach a service or run Freehand.
    tools = root / '.local/bin'
    tools.mkdir(parents=True)
    for name in ('freehand', 'systemd-run', 'systemctl'):
        stub = tools / name
        stub.write_text('#!/bin/sh\n' + ('echo active' if name == 'systemctl' else 'touch "$HOME/unexpected-launch"; exit 1'))
        stub.chmod(0o700)

    def offline(event, args):
        if event == 'socket.connect':
            raise OSError('No network in gateway smoke test')

    sys.addaudithook(offline)
    os.environ.clear()
    os.environ.update(HOME=str(root), HERMES_HOME=str(home), TMPDIR=str(root), PATH=f'{tools}:/usr/bin:/bin',
                      HERMES_DISABLE_LAZY_INSTALLS='1', FREEHAND_JOBS_DIR=str(root / 'jobs'),
                      OPENAI_API_KEY='dummy', OPENAI_BASE_URL='http://127.0.0.1:1/v1')
    tempfile.tempdir = str(root)
    (home / 'config.yaml').write_text('''model:
  default: local-fixture
  context_length: 64000
  provider: custom
  base_url: http://127.0.0.1:1/v1
plugins:
  enabled: [freehand]
tools:
  tool_search:
    enabled: true
    defer: [freehand_run]
''')
    repo = root / 'repo'
    repo.mkdir()
    os.chdir(repo)
    subprocess.run(['git', 'init', '-q'], check=True)
    subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.org',
                    'commit', '-q', '--allow-empty', '-m', 'start'], check=True)


def model_transport(results):
    """Only replace HTTP. The real model client parses the SSE and drives both completions."""
    import httpx

    def respond(_, request):
        if not request.url.path.endswith('/chat/completions'):
            return httpx.Response(404, json={})
        data = json.loads(request.read())
        tools = [t['function']['name'] for t in data.get('tools', [])]
        reply = {'role': 'assistant', 'content': 'fixture finished'}
        last = data['messages'][-1]
        if last['role'] == 'tool':
            results.append(json.loads(last['content']))
        elif tools:
            assert 'tool_call' in tools and 'freehand_run' not in tools, tools
            args = {'name': 'freehand_run', 'arguments': {'task': 'hidden task', 'workdir': os.getcwd()}}
            call = {'name': 'tool_call', 'arguments': json.dumps(args)}
            reply.update(content=None, tool_calls=[{'index': 0, 'id': 'fixture', 'type': 'function', 'function': call}])
        finish = 'tool_calls' if 'tool_calls' in reply else 'stop'
        response = {'id': 'x', 'object': 'chat.completion.chunk', 'created': 1, 'model': 'local-fixture',
                    'choices': [{'index': 0, 'delta': reply, 'finish_reason': finish}]}
        return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                              content=f'data: {json.dumps(response)}\n\ndata: [DONE]\n\n')

    httpx.HTTPTransport.handle_request = respond


async def wait(predicate):
    async with asyncio.timeout(25):
        while not predicate():
            await asyncio.sleep(.05)


async def probe(root):
    results, launches, frames = [], [], []
    model_transport(results)
    from agent.subagent_lifecycle import get_active_subagent_parent
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionRef
    from hermes_cli.plugin_isolation import isolation_mode
    from hermes_cli.plugins import discover_plugins
    from run_agent import AIAgent
    from tools.registry import registry
    from tui_gateway import ws

    authority = await initialize_session_authority(GatewayRunner(), profile_id='default', instance_id='fixture')
    discover_plugins()
    assert isolation_mode() == 'in_process'
    assert registry.get_entry('freehand_run').handler.__module__ == 'hermes_plugins.freehand'

    def launch(args, **kw):
        launches.append((args, get_active_subagent_parent()))
        return '{"session_id":"fixture"}'

    registry.get_entry('terminal').handler = launch  # leave ctx.dispatch_tool and nested dispatch intact

    def write(frame):
        if frame.get('method') == 'event':
            frames.append(frame['params'])
        return True

    transport = SimpleNamespace(write=write, close=lambda: None, desktop_local=True, has_session_authority=True)
    socket = SimpleNamespace(scope={'hermes.session_authority': authority})
    conn = ws._authority_connection(socket, transport, {'user_id': 'fixture', 'provider': 'local'}, True)

    async def rpc(method, **params):
        request = {'jsonrpc': '2.0', 'id': method, 'method': method, 'params': params}
        response = await ws._dispatch_request(conn, request, method, transport)
        assert 'result' in response, response
        return response['result']

    async def create(key):
        session = await rpc('session.create', request_id=key, source='gui', cwd=os.getcwd(),
                            toolsets=['terminal', 'freehand'])
        await rpc('session.resume', session_id=session['session_id'])
        return session['session_id']

    try:
        sid = await create('owner')
        await rpc('prompt.submit', session_id=sid, input_id='input', text='run the fixture')
        await wait(lambda: any(f['type'] == 'message.complete' for f in frames) and sid not in authority.executing)
        (args, parent), = launches
        assert args['background'] and args['notify'] and args['command'].startswith('systemd-run ')
        assert not (root / 'unexpected-launch').exists()
        assert isinstance(parent, AIAgent) and authority.agent(SessionRef('default', sid)) is parent
        assert sid not in authority.adopted
        assert any(f['type'] == 'tool.start' and f['payload']['name'] == 'freehand_run' for f in frames)
        assert 'hermes_plugins.freehand.activity' in sys.modules
        result, = results
        job = root / 'jobs' / result['job_id']
        child = 'freehand-' + job.name
        rows = (await rpc('subagent.list', session_id=sid))['subagents']
        tails = list(root.rglob('activity.txt'))
        print(f'Python {sys.version.split()[0]}: deferred tool_call → freehand_run → terminal; '
              f'live_activity={result.get("live_activity")}, rows={len(rows)}, tails={len(tails)}')
        assert result['live_activity']['attached'] and result['live_activity']['route'] == 'gateway'
        assert len(rows) == len(tails) == 1 and rows[0]['subagent_id'] == child
        assert any(f['type'] == 'subagent.start' for f in frames)

        # Another chat is now open on the same Desktop connection. The launching
        # turn has settled. No polling tools or subsequent prompts drive progress.
        other = await create('other')
        assert other != sid
        start = len(frames)
        with (job / 'events.jsonl').open('w') as f:
            f.write('{"type":"tool_start","name":"bash","args":{"command":"pytest -q --token=hidden"}}\n')
            f.flush()
            await wait(lambda: any(e['type'] == 'subagent.tool' for e in frames[start:]))
            Path('post_turn.py').write_text('x = 1\n')
            await wait(lambda: 'post_turn.py +1 -0' in str(frames[start:]))
            f.write('{"type":"tool_end","result":"hidden 2 passed [exit 0, 0.4s]"}\n')
        await wait(lambda: '2 passed' in str(frames[start:]))
        await asyncio.sleep(5.1)  # beyond Desktop's reconciliation interval
        row, = (await rpc('subagent.list', session_id=sid))['subagents']
        assert row['subagent_id'] == child and row['tool_count'] == 1 and not row['accepting_steer']
        tail = await rpc('subagent.tail', session_id=sid, subagent_id=child)
        assert tail['available'] and 'post_turn.py +1 -0' in tail['text'] and 'pytest -q' in tail['text']
        assert not (await rpc('subagent.list', session_id=other))['subagents']
        assert not (await rpc('subagent.tail', session_id=other, subagent_id=child))['available']
        diagnostic = job / 'live_activity.json'
        active = json.loads(diagnostic.read_text())
        assert active['attached'] and active['tool_calls'] == 1 and active['last_event'] == 'progress'
        (job / 'end.json').write_text('{"status":"done","exit_code":0}')
        await wait(lambda: not json.loads(diagnostic.read_text())['attached'])
        events = [e for e in frames if e['type'].startswith('subagent.')]
        assert events[-1]['type'] == 'subagent.complete' and events[-1]['payload']['status'] == 'completed'
        assert all(e['session_id'] == sid and e['payload']['subagent_id'] == child for e in events)
        assert all('execution_generation' not in e for e in events if e['type'] != 'subagent.start')
        assert 'hidden' not in str(events) + tail['text'] + diagnostic.read_text()
        assert all(x not in diagnostic.read_text() for x in (sid, job.name, 'post_turn.py', 'pytest', str(root)))
        assert not (await rpc('subagent.list', session_id=sid))['subagents'] and not tails[0].exists()
        assert json.loads(diagnostic.read_text())['reason'] == 'completed'
        print('OK: post-turn command, file delta, result, roster, private tail, second-chat isolation and cleanup')
    finally:
        await conn.close()


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        setup(root)
        asyncio.run(probe(root))
