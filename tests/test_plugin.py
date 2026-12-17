"""Offline tests: python -m pytest -q tests (from the plugin dir)."""
import json
from types import SimpleNamespace

import pytest

import fhplugin as fh

def agent(**kw):
    base = dict(model="m", provider="", base_url="", api_key="", reasoning_config=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_copilot_maps_to_github_copilot_with_effort():
    a = agent(model="claude-opus-5.5", provider="copilot", reasoning_config={"enabled": True, "effort": "xhigh"})
    args, env, _ = fh.model_args(a, None, None, None)
    assert args == ["--provider", "github-copilot", "--model", "claude-opus-5.5", "--effort", "xhigh"]
    assert env == {}


def test_local_endpoint_maps_to_openai_chat_without_dummy_key():
    a = agent(model="qwen4-35b-a3b", provider="sparky-flash", base_url="http://192.168.4.244:8888/v1", api_key="none")
    args, env, _ = fh.model_args(a, None, None, None)
    assert args[:6] == ["--provider", "openai-chat", "--api-base", "http://192.168.4.244:8888/v1", "--model", "qwen4-35b-a3b"]
    assert "--api-key-env" not in args and env == {}
    assert args[-1] == "high"  # unknown effort -> high


def test_real_key_goes_to_env_not_args():
    a = agent(model="x", provider="openrouter", base_url="https://openrouter.ai/api/v1", api_key="sk-secret")
    args, env, _ = fh.model_args(a, None, None, "low")
    assert "sk-secret" not in args and env["FREEHAND_JOB_API_KEY"] == "sk-secret"


def test_thinking_off_maps_to_none_and_overrides_win():
    a = agent(model="claude", provider="copilot", reasoning_config={"enabled": False})
    assert fh.model_args(a, None, None, None)[0][-1] == "none"
    args, _, _ = fh.model_args(a, "gpt-6.3-astra", None, "medium")
    assert args[3] == "gpt-6.3-astra" and args[-1] == "medium"


def test_freehand_default_and_unmappable():
    assert fh.model_args(None, None, "freehand-default", None)[0] == ["--effort", "high"]
    with pytest.raises(ValueError):
        fh.model_args(agent(provider="weird"), None, None, None)


def test_run_rejects_missing_workdir_and_unknown_agent(tmp_path):
    assert "does not exist" in json.loads(fh.handle_run({"task": "x", "workdir": "/nope"}))["error"]
    r = json.loads(fh.handle_run({"task": "x", "workdir": str(tmp_path)}))
    assert not r["success"] and "model" in r["error"]


def test_status_and_result_unknown_job():
    assert not json.loads(fh.handle_status({"job_id": "nope"}))["success"]
    assert not json.loads(fh.handle_result({"job_id": "../etc"}))["success"]


def test_runner_resumes_and_sends_final_notice_with_fixture_cli(tmp_path):
    import os
    import subprocess

    # Isolated PATH/HOME: this fixture is the only Freehand CLI called.
    cli = tmp_path / '.local/bin/freehand'
    cli.parent.mkdir(parents=True)
    cli.write_text('''#!/bin/bash
[[ "$*" == *--json* ]] || exit 5
if [[ "$*" == *-c* ]]; then
    echo '{"type": "result", "status": "done", "summary": "verified"}'
else
    echo '{"type": "reasoning", "delta": "hidden"}'
    echo '{"type": "result", "status": "stopped_max_turns"}'
fi
''')
    cli.chmod(0o700)
    job = tmp_path / 'job'
    job.mkdir()
    (job / 'args').write_text('--effort\nhigh\n')
    (job / 'prompt.txt').write_text('fixture')
    (job / 'workdir').write_text(str(tmp_path))
    p = subprocess.run(['bash', str(fh.HERE / 'runner.sh'), str(job)],
                       env={'HOME': str(tmp_path), 'PATH': os.defpath}, capture_output=True,
                       text=True, timeout=10, check=True)
    assert 'FREEHAND JOB job finished: status=done exit=0 resumes=1' in p.stdout
    assert 'verified' not in p.stdout and 'hidden' not in p.stdout
    assert json.loads((job / 'end.json').read_text())['resumes'] == 1
    assert not (job / 'end.tmp').exists()
