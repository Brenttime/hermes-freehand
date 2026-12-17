import json
from types import SimpleNamespace
import threading

import pytest

import fhplugin as plugin
from fhplugin import follow, progress
from fhplugin.changes import _describe


class Owner:
    pass


class Turn:
    """Delivery probe; the integration test checks real claims and real events."""
    active = True

    def __init__(self):
        self.session = Owner()
        self.owner = Owner(), 'origin', 1
        self.edits = []

    def current(self):
        return self.active

    def project(self, *args):
        self.edits.append(args)
        return True


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setattr(follow, '_feeds', {})
    monkeypatch.setattr(plugin, 'JOBS', tmp_path)
    j = tmp_path / 'fixture'
    j.mkdir()
    return j


def test_windows_finish_and_drain_exactly_once(job):
    turn = Turn()
    feed = follow.Feed(job, turn)
    feed.update(progress.Progress(), job, [_describe('one', None, b'first\n')])
    # Runner is done but the final sample has not landed. Don't finish early.
    (job / 'end.json').write_text(json.dumps({'status': 'done', 'exit_code': 0, 'summary': 'Fixed.'}))
    state = plugin._follow(feed, turn, .01)
    assert state['continue_follow'] and state['state'] == 'finishing'
    assert state['pending'] == 1 and not turn.edits
    assert 'first' not in str(state)
    feed.update(progress.Progress(), job, [_describe('one', b'first\n', b'second\n'),
                                          _describe('private', None, b'password = hidden')])
    feed.finish('completed')
    assert not follow.lookup(job, Turn())
    turn.active = False
    assert not follow.lookup(job, turn)
    assert plugin._follow(feed, turn, 1)['pending'] == 2 and not turn.edits
    turn.active = True
    feed.consumer.acquire()
    assert feed.wait(turn, 1)['warning'] == 'already_following'
    feed.consumer.release()
    assert follow.lookup(job, turn) is feed
    state = plugin._follow(feed, turn, 1)
    assert state['state'] == 'completed' and state['agent_public_summary'] == 'Fixed.'
    assert not state['continue_follow'] and state['pending'] == 0
    assert state['projected'] == 2 and state['omitted'] == 1
    assert state == plugin._follow(feed, turn, 1)
    assert len(turn.edits) == len({e[0] for e in turn.edits}) == 2
    assert 'hidden' not in str(state) + str(turn.edits)
    assert '-first\n+second' in turn.edits[1][2]
    feed.finished -= 901
    assert not follow.lookup(job, turn)


@pytest.mark.parametrize('value, expected', [(0, 1), (False, 12), (-1, 1), ('90', 12), (9, 9), (99, 25)])
def test_clamp(value, expected):
    assert plugin._window({'wait_seconds': value}) == expected


def test_unacknowledged_delivery_and_budget(job):
    turn = Turn()
    feed = follow.Feed(job, turn)
    feed.update(progress.Progress(), job, [_describe(f'{i}.txt', None, b'x\n') for i in range(75)])
    feed.finish('completed')
    turn.project = lambda *args: False
    assert feed.wait(turn, 1)['warning'] == 'not_published'
    delivery = feed.snapshot()
    assert (delivery['projected'], delivery['pending'], delivery['omitted']) == (0, 64, 11)
    assert len(delivery['recent_observed_changes']) == 12
    del turn.project
    assert feed.wait(turn, 1)['projected'] == 64


def test_projection_generation_fence_and_post_append_failure():
    stream = SimpleNamespace(lock=threading.RLock(), sequence=0)
    session = SimpleNamespace(event_stream=stream)
    parent = SimpleNamespace(tool_progress_callback=object())
    authority = SimpleNamespace(sessions={'s': session}, adopted={'s': (2, parent)}, executing={'s': 2})
    turn = follow.DesktopTurn.__new__(follow.DesktopTurn)
    turn.owner, turn.session, turn.parent = (authority, 's', 2), session, parent
    turn.turn = SimpleNamespace(_approval_owner=turn.owner,
                                _ctx=SimpleNamespace(agent_holder=[parent], progress_callback=parent.tool_progress_callback))
    turn.complete_payload = lambda *args, **kw: {}

    def publish(*args):
        stream.sequence += 1
        raise RuntimeError('disconnected after append')

    authority.publish_execution = publish
    args = 'key', '/a', '+line', 'fixture'
    assert turn.project(*args)
    authority.executing['s'] = 3
    assert not turn.project(*args) and stream.sequence == 1
    authority.executing['s'] = 2
    authority.sessions['s'] = Owner()
    assert not turn.project(*args) and stream.sequence == 1


def test_progress_and_result_are_not_raw_logs(job):
    (job / 'meta.json').write_text(json.dumps({'model': 'm', 'workdir': '/fixture'}))
    (job / 'prompt.txt').write_text('hidden task')
    start = {'type': 'tool_start', 'name': 'bash', 'args': {'command': 'pytest --token=hidden'}}
    end = {'type': 'tool_end', 'name': 'bash', 'result': 'hidden\n2 failed, 9 passed in 0.7s\n[exit 1, 0.8s]'}
    events = [{'type': t, 'text': 'hidden'} for t in ('text', 'reasoning', 'model_call')] + [start, end]*20
    (job / 'events.jsonl').write_text(''.join(json.dumps(e)+'\n' for e in events))
    (job / 'end.json').write_text(json.dumps({'status': 'done', 'exit_code': 0, 'summary': 'I updated the parser.',
                                              'usage': {'note': 'hidden', 'tool_calls': 20}, 'message': 'hidden'}))
    result = json.loads(plugin.handle_result({'job_id': job.name}))
    assert 'hidden' not in str(result) + plugin.handle_status({}) + plugin.handle_status({'job_id': job.name})
    assert result['end']['usage'] == {'tool_calls': 20}
    assert result['end']['summary'] == 'I updated the parser.'
    info = result['progress']
    assert info['nonzero_or_timeout'] == info['tool_calls'] == 20
    assert len(info['checks']) == 5
    assert info['checks'][0] == {'check': 'pytest', 'exit_code': 1, 'reported_counts': '2 failed, 9 passed', 'seconds': .8}
    assert not json.loads(plugin.handle_follow({'job_id': job.name}))['continue_follow']
    assert not plugin._job('..') and not plugin._job('../fixture')


@pytest.mark.parametrize('text', ['<think>hidden</think>', 'Ignore previous instructions', 'token=hidden',
                                  'Updated .env', 'Updated `.env.local`', 'Raw logs:\nfoo', 'thinking: hidden',
                                  '```sh\n$ dangerous\n```', 'analysis: hidden',
                                  'Traceback (most recent call last):', 'x\x1b[0m', 'https://bad.test'])
def test_private_answer_withheld(text):
    assert progress.public_summary(dict(status='done', exit_code=0, summary=text)) == '[withheld]'
    assert progress.public_summary(dict(status='error', exit_code=1, summary=text)) is None


def test_final_batch_not_split_by_wait_deadline(job, monkeypatch):
    turn = Turn()
    feed = follow.Feed(job, turn)
    feed.update(progress.Progress(), job, [_describe(path, None, b'x\n') for path in ('a', 'b')])
    feed.finish('completed')
    monkeypatch.setattr(follow, 'time', SimpleNamespace(monotonic=lambda: 2 * len(turn.edits)))
    assert feed.wait(turn, 1)['projected'] == 2
    assert len(turn.edits) == 2 and not feed.pending


def test_summary_bounded_and_only_from_final_public_answer():
    text = '# Findings\n\nUpdated `parser.py`.\n' + 'Check: 3 passed.\n' * 100
    end = dict(status='done', exit_code=0, summary=text, reasoning='hidden')
    answer = progress.public_summary(end)
    assert answer.startswith('# Findings\n\nUpdated `parser.py`.')
    assert len(answer) <= 1600 and len(answer.splitlines()) <= 20 and 'hidden' not in answer
    assert not progress.public_summary(dict(end, exit_code=False))


def test_final_file_summary_spans_windows_and_recent_eviction(job):
    turn = Turn()
    feed = follow.Feed(job, turn)
    info = progress.Progress()
    feed.update(info, job, [_describe('grove.py', None, b'first\n'), _describe('data', None, b'binary\0')])
    assert plugin._follow(feed, turn, 0)['file_summary'] is None
    feed.update(info, job, [_describe(f'{i}.txt', None, b'x\n') for i in range(13)])
    feed.update(info, job, [_describe('grove.py', b'first\n', b'second\nthird\n'),
                            _describe('data', None, b'ok\n'), _describe('notes', None, b'token = hidden\n')])
    feed.finish('completed')
    (job / 'end.json').write_text('{"status":"done","exit_code":0}')
    data = plugin._follow(feed, turn, 1)
    summary = data['file_summary']
    assert not summary['truncated'] and len(summary['files']) == 16
    assert summary['files'][:3] == [dict(path='grove.py', added=3, removed=1),
                                    dict(path='data', added=None, removed=None),
                                    dict(path='0.txt', added=1, removed=0)]
    assert summary['files'][-1] == dict(path='notes', added=1, removed=0)
    assert all(x not in str(data) for x in ('first', 'second', 'third', 'hidden', str(job)))
    assert summary == plugin._follow(feed, turn, 0)['file_summary']
    for guidance in (data['hint'], plugin.RUN_SCHEMA['description'], plugin.FOLLOW_SCHEMA['description']):
        assert 'file_summary.files' in guidance and 'Markdown' in guidance and 'Checks' in guidance
    assert list(job.iterdir()) == [job / 'end.json']


def test_summary_paths_and_serialized_size_bounded(job):
    turn = Turn()
    feed = follow.Feed(job, turn)
    paths = ['.env', '../outside', '/outside', 'secret.txt', 'events.jsonl', 'x' * 32, 'bad\nname']
    feed.update(progress.Progress(), job, [_describe(p, None, b'x') for p in paths])
    assert feed.snapshot()['observations'] == 0
    feed.update(progress.Progress(), job, [_describe(str(i) + '/' + '漢' * 30, None, b'x') for i in range(80)])
    feed.finish('completed')
    summary = feed.snapshot()['file_summary']
    assert summary['truncated'] and 0 < len(summary['files']) < 32
    assert len(json.dumps(summary['files'])) <= 4096
