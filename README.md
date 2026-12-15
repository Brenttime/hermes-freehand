# hermes-freehand

A [Hermes Agent](https://hermes-agent.nousresearch.com/) plugin that hands coding work to
[Freehand](https://github.com/microsoft/FreeHand), Microsoft's minimal coding harness, as **durable background
jobs** — instead of a skill that tells the model which shell commands to type.

| Tool | What it does |
|---|---|
| `freehand_run(task, workdir)` | Starts a Freehand job on the **calling agent's own model, provider and reasoning effort**, under a `systemd --user` unit (survives gateway restarts). No turn/cost budget by default: it auto-resumes on Freehand's per-run turn cap. A completion notice comes back into the chat. |
| `freehand_status(job_id?)` | Live progress (tool calls, last command, last message), or a list of recent jobs. |
| `freehand_result(job_id)` | Final status, summary, token usage, and the git diff/commits since the job started. |
| `freehand_stop(job_id)` | Stops a job; partial work stays in the workdir. |

Optional `model` / `provider` / `effort` arguments override the mirroring (`provider: "freehand-default"` uses
whatever `~/.freehand/config.json` says).

## Requirements

- Linux with `systemd --user` (jobs run as transient user units).
- Hermes Agent with plugin support.
- Freehand on `PATH` (`~/.local/bin/freehand`): `uv tool install "freehand-ai"` — see the
  [Freehand README](https://github.com/microsoft/FreeHand). Copilot users: use the
  [patched install](#github-copilot-provider-patch) instead.

### How the model is mirrored

| Calling Hermes agent | Freehand args |
|---|---|
| any provider with a `base_url` (local vLLM/llama.cpp/Ollama, OpenRouter, Nous, …) | `--provider openai-chat --api-base <base_url> --model <model>`; a real API key is passed through a `0600` env file, never on the command line |
| `copilot` | `--provider github-copilot --model <model>` — needs Freehand built with the patch in [`freehand-patch/`](#github-copilot-provider-patch) (upstream Freehand doesn't have this provider). |
| reasoning effort | copied from the agent (`none`…`max`), `high` if unknown |

## GitHub Copilot provider patch

Upstream Freehand's `--provider copilot` goes through the official Copilot SDK, which some accounts reject with
`403 managed settings or unresolved policy`. [`freehand-patch/0001-github-copilot-provider.patch`](freehand-patch/0001-github-copilot-provider.patch)
adds a `github-copilot` provider that talks to the Copilot API directly, the way Hermes does:

- Token from `COPILOT_GITHUB_TOKEN` / `GH_TOKEN` / `GITHUB_TOKEN`, else `gh auth token`; exchanged at
  `api.github.com/copilot_internal/v2/token` (raw token as fallback). Never logged.
- Model list from the live Copilot catalog (`freehand models --provider github-copilot`).
- Claude models go to chat completions, GPT/Codex models to the Responses API; the transcript stays chat-shaped,
  so `/model` can switch between them mid-session.
- Uses your Copilot plan's premium-request quota.

Install Freehand with it (clones microsoft/FreeHand, applies the patch on latest `main`, falls back to the tested
base in `BASE_COMMIT`, installs with uv):

```bash
git clone https://github.com/Brenttime/hermes-freehand && hermes-freehand/freehand-patch/install-freehand.sh
freehand --provider github-copilot --model claude-sonnet-5.5 -p "say hi"
```

Don't run `freehand update` afterwards — it replaces the patched build with PyPI's; re-run the script instead.
Skip all this if you don't use Copilot.

## Install

```bash
hermes plugins install Brenttime/hermes-freehand --enable
# per extra profile:
hermes -p <profile> plugins install Brenttime/hermes-freehand --enable
```

Start a **new** session — tools load at session start. Check: `hermes tools list | grep freehand`.

## Getting your agent to use it

Tools are always in the agent's tool list, so it can call them unprompted. To make it the default for coding,
paste this to your Hermes agent (or drop [`skills/freehand/SKILL.md`](skills/freehand/SKILL.md) into
`~/.hermes/skills/autonomous-ai-agents/freehand/`):

> Install the Freehand plugin for yourself: make sure `freehand` is installed (`uv tool install freehand-ai`, or
> `freehand-patch/install-freehand.sh` from that repo if you run on GitHub Copilot), run `hermes plugins install Brenttime/hermes-freehand --enable`, and copy
> `skills/freehand/SKILL.md` from that repo into your skills as `autonomous-ai-agents/freehand`. From now on, use
> `freehand_run` for coding tasks (builds, fixes, refactors) on your own model, end your turn after launching, and use
> `freehand_result` when the completion notice arrives.

Then, in a new session: *"Use freehand_run to add a --verbose flag to ~/projects/foo and commit it."*

## Files

- Job state: `~/.local/state/hermes-freehand/jobs/<id>/` (`prompt.txt`, `events.jsonl`, `run.err`, `end.json`,
  `meta.json`). Override with `FREEHAND_JOBS_DIR`.
- Units: `systemctl --user status freehand-<id>`.

## Safety

Freehand has **no sandbox**: commands run as your user with network access. Point it at git repos or worktrees you
trust, or run it in a container (see Freehand's `docs/container.md`).

## Development

```bash
uv run --with pytest python -m pytest -q tests
hermes plugins validate .
```

MIT licensed.
