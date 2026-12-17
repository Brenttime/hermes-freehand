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


# Synthetic reproduction of the four-call Desktop smoke, not captured logs.
GROVE = """def grove(n):
    if n < 0:
        raise ValueError(n)
    return n * 2
"""
TEST_GROVE = """import unittest
from grove import grove


class GroveTests(unittest.TestCase):
    def test_zero(self):
        self.assertEqual(grove(0), 0)

    def test_positive(self):
        self.assertEqual(grove(2), 4)

    def test_negative_raises_value_error(self):
        with self.assertRaises(ValueError):
            grove(-1)

"""


def shell_events(job, command, output=''):
    start = dict(type='tool_start', name='bash', args=dict(command=command, timeout_s=10, description='hidden'))
    end = dict(type='tool_end', name='bash', result=output + '[exit 0, 0.1s]')
    with (job / 'events.jsonl').open('a') as log:
        log.write(json.dumps(start) + '\n' + json.dumps(end) + '\n')


def setup(root):
    home = root / 'hermes-test-home'
    plugin = home / 'plugins/freehand'
    plugin.mkdir(parents=True)
    for name in ('__init__.py', 'activity.py', 'changes.py', 'progress.py', 'follow.py', 'plugin.yaml', 'runner.sh'):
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
    defer: [freehand_run, freehand_follow]
''')
    repo = root / 'repo'
    repo.mkdir()
    os.chdir(repo)
    subprocess.run(['git', 'init', '-q'], check=True)
    subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.org',
                    'commit', '-q', '--allow-empty', '-m', 'start'], check=True)


def model_transport(results, plan):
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
            result = json.loads(last['content'])
            results.append(result)
            # A deterministic caller following the plugin instructions. Derive
            # the actual Markdown ONLY from the foreground response it received.
            checks = result.get('progress', {}).get('checks')
            if result.get('file_summary') and checks:
                files = result['file_summary']['files']
                lines = [f"- `{f['path']}` +{f['added']}/-{f['removed']}" for f in files]
                check = checks[-1]
                reply['content'] = '\n'.join(['**Files**', *lines, '',
                    f"**Checks** {check['check']}: exit {check['exit_code']} · {check['reported_counts']}"])

        if tools and plan:
            assert 'tool_call' in tools and 'freehand_run' not in tools and 'freehand_follow' not in tools, tools
            name, params = plan.pop(0)
            if callable(params):
                params = params()
            call = {'name': 'tool_call', 'arguments': json.dumps({'name': name, 'arguments': params})}
            # Exercise actual intermediate narration between run and follow.
            reply['content'] = '**Status:** Checking the fix.' if last['role'] == 'tool' else None
            reply['tool_calls'] = [{'index': 0, 'id': f'fixture{len(results)}', 'type': 'function', 'function': call}]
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
    plan = []
    model_transport(results, plan)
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
        if len(launches) == 2:
            # Fast job: everything happens inside terminal dispatch.
            job = Path(args['command'].split()[-1])
            Path('quick.py').write_text('x = 2\ny = 3\n')
            (job / 'end.json').write_text('{"status":"done","exit_code":0,"summary":"Updated quick.py."}')
        elif len(launches) == 3:
            Path('quick.py').write_text('x = 3\ny = 3\n')
        elif len(launches) == 4:
            job = Path(args['command'].split()[-1])
            Path('grove.py').write_text(GROVE)
            shell_events(job, f"cat > grove.py <<'PY'\n{GROVE}PY")
            shell_events(job, 'sleep 5')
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
        params = {'task': 'hidden task', 'workdir': os.getcwd(), 'wait_seconds': 1}
        plan.append(('freehand_run', params))
        await rpc('prompt.submit', session_id=sid, input_id='input', text='run the fixture')
        await wait(lambda: any(f['type'] == 'message.complete' for f in frames) and sid not in authority.executing)
        (args, parent), = launches
        assert args['background'] and not args['notify'] and args['command'].startswith('systemd-run ')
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
            await wait(lambda: any(e['type'] == 'subagent.progress' for e in frames[start:]))
            Path('post_turn.py').write_text('x = 1\n')
            await wait(lambda: 'post_turn.py +1 -0' in str(frames[start:]))
            f.write('{"type":"tool_end","result":"hidden\\n2 passed\\n[exit 0, 0.4s]"}\n')
        await wait(lambda: '2 passed' in str(frames[start:]))
        await asyncio.sleep(5.1)  # beyond Desktop's reconciliation interval
        row, = (await rpc('subagent.list', session_id=sid))['subagents']
        assert row['subagent_id'] == child and row['tool_count'] == 1 and not row['accepting_steer']
        tail = await rpc('subagent.tail', session_id=sid, subagent_id=child)
        assert tail['available'] and 'post_turn.py +1 -0' in tail['text'] and 'pytest' in tail['text']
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
        assert result['continue_follow'] and result['mode'] == 'foreground'
        assert not any(e['type'] == 'tool.complete' and e['payload'].get('inline_diff') for e in frames)
        print('OK: post-turn grouped check, file delta, roster, private tail, second-chat isolation and cleanup')

        async def prompt(owner, text, *calls):
            start = len(frames)
            count = len(results)
            plan.extend(calls)
            await rpc('prompt.submit', session_id=owner, input_id=text, text=text)
            await wait(lambda: any(f['type'] == 'message.complete' for f in frames[start:])
                       and owner not in authority.executing)
            assert not plan and len(results) == count + len(calls), (plan, results[count:])
            return [e for e in frames[start:] if e.get('session_id') == owner]

        def edits(events):
            return [f for f in events if f['type'] == 'tool.complete' and f['payload'].get('inline_diff')]

        follow = ('freehand_follow', {'job_id': job.name, 'wait_seconds': 1})
        assert not edits(await prompt(other, 'other', follow)) and not results[-1]['success']
        backlog = await prompt(sid, 'follow', follow)
        assert len(edits(backlog)) == 1, (results[-1], [e['type'] for e in backlog])
        assert results[-1]['progress']['checks'][0]['reported_counts'] == '2 passed'
        assert not edits(await prompt(sid, 'again', follow))
        assert results[-1]['projected'] == 1 and results[-1]['state'] == 'completed'
        print('OK: owner-only deferred follow in a new generation, completed backlog delivered once')
        Path('quick.py').write_text('x = 1\n')
        fast = await prompt(sid, 'fast', ('freehand_run', params))
        assert len(edits(fast)) == 1 and results[-1]['agent_public_summary'] == 'Updated quick.py.', results[-1]
        assert results[-1]['state'] == 'completed' and not results[-1]['continue_follow']

        def finish():
            assert results[-1]['continue_follow'] and results[-1]['pending'] == 1 and not results[-1]['projected'], results[-1]
            current = root / 'jobs' / results[-1]['job_id']
            Path('quick.py').write_text('x = 4\ny = 3\nz = 1\n')
            (current / 'end.json').write_text('{"status":"done","exit_code":0,"summary":"Ready for review."}')
            return {'job_id': current.name}

        multi = await prompt(sid, 'windows', ('freehand_run', params), ('freehand_follow', finish))
        assert results[-1]['state'] == 'completed' and results[-1]['projected'] == 2, results[-1]
        assert len(edits(multi)) == 2

        def finish_grove():
            first = results[-1]
            assert first['continue_follow'] and first['pending'] == 1 and not first['projected']
            assert first['progress']['recent_files'] == ['grove.py']
            current = root / 'jobs' / first['job_id']
            Path('test_grove.py').write_text(TEST_GROVE)
            shell_events(current, f"cat > test_grove.py <<'PY'\n{TEST_GROVE}PY")
            # Run only the synthetic fixture tests, not any Freehand commands.
            run = subprocess.run([sys.executable, '-B', '-m', 'unittest', '-v'], text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=True, timeout=10)
            shell_events(current, 'python3 -B -m unittest -v', run.stdout)
            (current / 'end.json').write_text('{"status":"done","exit_code":0}')
            return {'job_id': current.name}

        grove = await prompt(sid, 'grove', ('freehand_run', params), ('freehand_follow', finish_grove))
        final = results[-1]
        assert final['state'] == 'completed' and final['projected'] == 2 and not final['omitted']
        assert final['file_summary'] == dict(truncated=False, files=[dict(path='grove.py', added=4, removed=0),
                                                                     dict(path='test_grove.py', added=15, removed=0)])
        assert final['progress']['groups'] == dict(editing=2, waiting=1, checks=1)
        assert final['progress']['recent_files'] == ['grove.py', 'test_grove.py']
        assert len(edits(grove)) == 2 and 'test_negative_raises_value_error' in str(edits(grove))
        activity = [e for e in grove if e['type'] == 'subagent.progress']
        assert 'Edit requests: grove.py' in str(activity) and 'Other' not in str(activity)
        assert 'unittest: exit 0 · Ran 3 tests · OK' in str(activity)
        assert not any(x in str(activity) for x in ('hidden', 'sleep', 'cat >', 'GroveTests', str(root)))
        history = await rpc('session.history', session_id=sid)
        assert not any(x in str(history) for x in ('freehand-observed:', 'test_negative_raises', 'GroveTests', 'cat >'))
        # session.history is the display projection (omits tool bodies).
        # Verify the real tool result separately in the gateway's stored rows.
        from gateway.session_local_recovery import transcript_target
        from gateway.session_persistence import authority_persistence
        from persistence.conversation.messages import ConversationRequest
        target = transcript_target(authority, SessionRef('default', sid))
        store = authority_persistence(authority).messages
        rows = await asyncio.to_thread(store.read_conversation, target, ConversationRequest(include_lineage=True))
        stored = [row.as_openai_message() for row in rows]
        last_tool = next(m for m in reversed(stored) if m['role'] == 'tool')
        assert json.loads(last_tool['content'])['file_summary'] == final['file_summary']
        assert not any(x in str(stored) for x in ('freehand-observed:', 'test_negative_raises', 'GroveTests', 'cat >'))
        assert '`test_grove.py` +15/-0' in history['messages'][-1]['text']
        assert 'grove.py' not in str(await rpc('session.history', session_id=other))
        print('OK: grove across two windows, +4/+15, live unittest exit 0 (3 tests), summary and Markdown in history')
        for turn in (backlog, fast, multi, grove):
            assert turn.index(edits(turn)[-1]) < next(i for i, e in enumerate(turn) if e['type'] == 'message.complete')
            assert not any(e['type'] == 'tool.start' and e['payload']['name'] == 'edit_file' for e in turn)
            for e in edits(turn):
                p = e['payload']
                assert e.get('execution_generation') and p['name'] == 'edit_file' and p['args']['observation_only']
                assert p['tool_id'].startswith('freehand-observed:') and 'Freehand' in p['inline_diff']
        assert len(launches) == 4 and all(not a['notify'] for a, _ in launches)
        print('OK: fast completion and same-turn deferred follow, generation-stamped edit projections, no relaunch')
        if len(sys.argv) > 1:
            Path(sys.argv[1]).write_text(json.dumps(dict(fast=fast, multi=multi, backlog=backlog, grove=grove,
                                                        history=history)))
        await prompt(sid, 'background', ('freehand_run', dict(params, mode='async')))
        assert len(launches) == 5 and launches[-1][0]['notify'] and results[-1]['mode'] == 'async'
        bg = root / 'jobs' / results[-1]['job_id']
        (bg / 'end.json').write_text('{"status":"done","exit_code":0}')
        await wait(lambda: json.loads((bg / 'live_activity.json').read_text())['reason'] == 'completed')
        assert not (root / 'unexpected-launch').exists()
        print('OK: async opt-out with notice')

        # The installed, forced redactor must still see the entire original
        # declaration. Register a synthetic pattern in this isolated process.
        from agent.redact import register_redaction_patterns, redact_sensitive_text
        from hermes_plugins.freehand.changes import _describe
        assert redact_sensitive_text(TEST_GROVE, force=True) == TEST_GROVE
        assert register_redaction_patterns(['test_negative_raises_value_error']) == 1
        assert redact_sensitive_text(TEST_GROVE, force=True) != TEST_GROVE
        assert _describe('test_grove.py', None, TEST_GROVE.encode()).omitted == 'redacted'
        print('OK: installed Hermes redactor can still veto the exempt declaration')
    finally:
        await conn.close()


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        setup(root)
        asyncio.run(probe(root))
