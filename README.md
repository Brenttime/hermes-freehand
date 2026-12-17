# hermes-freehand

A [Hermes Agent](https://hermes-agent.nousresearch.com/) plugin that hands coding work to
[Freehand](https://github.com/microsoft/FreeHand), Microsoft's minimal coding harness, as **durable background
jobs** — instead of a skill that tells the model which shell commands to type.

| Tool | What it does |
|---|---|
| `freehand_run(task, workdir)` | Starts a Freehand job on the **calling agent's own model, provider and reasoning effort**, under a `systemd --user` unit (survives gateway restarts). No turn/cost budget by default: it auto-resumes on Freehand's per-run turn cap. Desktop shows live activity; a completion notice comes back into the chat. |
| `freehand_status(job_id?)` | Live progress (tool calls, last command, last message), or a list of recent jobs. |
| `freehand_result(job_id)` | Final status, summary, token usage, and the git diff/commits since the job started. |
| `freehand_stop(job_id)` | Stops a job; partial work stays in the workdir. |

Optional `model` / `provider` / `effort` arguments override the mirroring (`provider: "freehand-default"` uses
whatever `~/.freehand/config.json` says).

## Live activity in Hermes Desktop

Launch with `freehand_run` and **end the parent turn**. Open the originating chat’s
**Subagents** section in the composer or the Agents panel. The **Freehand · <job_id>**
row shows the latest operation; expand it for recent activity and a plain-text
transcript with file previews. For example:

```text
Freehand #3 pytest -q tests: OK (exit 0, 0.8s) · 2 passed
Freehand · edited src/app.py +1 -1
@@ -2 +2 @@
-return old
+return new
```

This is a view of the existing job, not another Hermes model call. No polling by the
agent is needed. Use `freehand_stop` to stop the unit; the live row’s interrupt
control also requests a stop. Steering is not supported. The live row retires on
completion, failure or stop. The normal terminal completion notice and
`freehand_status` / `freehand_result` are independent of this view.

### How it works and limits

- `freehand_run` and `freehand_status(job_id)` report `live_activity.attached`
  or a `reason` (e.g. `no_parent`, `stale_turn`, `session_detached`, `completed`).
  Each job’s `live_activity.json` is one overwritten diagnostic snapshot with
  fixed labels, flags, counts and an `updated` timestamp, not an event log. It
  records the last observed state, not proof of delivery to a connected screen.
  A stale timestamp can indicate a stopped gateway. Attachment failure does not
  cancel the durable job.
- On the default gateway (`tui_gateway.ws` → `SessionAuthority`), the plugin
  binds the local turn’s progress callback only after verifying its executing
  generation and exact adopted agent. It registers a read-only child linked to
  that parent by weak reference. Hermes checks this ancestry for **both**
  post-turn events and `subagent.list` / `subagent.tail`. Standalone TUI
  ownership is checked separately. Neither path guesses from focus or a
  durable session ID.
- A daemon thread tails `events.jsonl` through resumes, checks for a lost unit
  and drains the log and worktree again on `end.json`. Desktop reconciles the
  roster every 5 s. The bounded private `activity.txt` is removed on teardown.
  This needs a compatible **in-process** plugin and gateway (tested with Hermes
  `2e0157dd930`). The unit survives a gateway restart, not the watcher. Losing
  the original session or parent can end the feed; rows are not chat history.
- `tool_start` shows recognized command names/subcommands and selected flags only;
  an unfamiliar command may just say `bash`. `tool_end` reports Freehand’s exit or
  timeout footer and numeric test counts when available, not arbitrary stdout.
  No prompt, reasoning, model text, raw shell arguments, stderr or result summary
  is forwarded to the live row. The completion notice, local job logs and explicit
  inspection tools retain their separate, more detailed output; keep them private.
- The observer samples Git paths under `workdir` on tool activity and about every
  1.5 s. It compares with the **pre-dispatch working bytes** (including existing
  staged, unstaged and untracked work), using the initial commit for clean paths.
  A quick edit + commit stays visible. Later edits are relative to the previous
  sample. It reports observations, **not authorship**: intermediate edits between
  samples can coalesce or disappear. Use separate worktrees for independent jobs.
  Overlapping watched directories in one plugin instance suppress file reporting;
  other processes’ simultaneous edits cannot reliably be distinguished.
- Git-ignored paths, sensitive names, links and non-regular files are excluded.
  Text snippets use zero context and are withheld on secret indicators or Hermes
  redaction matches. Detection is conservative, not a guarantee for arbitrary
  unlabeled data. Previews are limited to 10 lines / 640 characters, up to 12 files
  per sample. Binary or long files may show metadata only. Large sets (>512 candidate
  paths, >128 KiB/file or >16 MiB retained), failed Git reads and non-Git directories
  may omit file updates. Command progress still works.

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

Optional installed-gateway check. Use Hermes’ active Python (not a stale
checkout `venv`). For a PM-managed installation:

```bash
H="$HOME/.hermes/hermes-agent"
V=$(PYTHONPATH="$H" python3 -B -c 'import sys; from pathlib import Path; from pm.environments import committed_venv; print(committed_venv(Path(sys.argv[1])))' "$H")
PYTHONPATH="$H" "$V/bin/python" -B tests/gateway_smoke.py
```

This runs in a separate process with temporary `HOME`, `HERMES_HOME` and Git
repo under `TMPDIR`. It loads the directory plugin, sends `session.create` and
`prompt.submit` through the Desktop WebSocket dispatcher, and runs a real
`AIAgent` with deterministic HTTP responses requesting deferred `tool_call`.
Only the terminal launch is stubbed in the tool chain. It checks post-turn
command and file updates, roster refresh, private tail, second-chat isolation
and cleanup. No graphical UI, external model, Freehand job or service is needed.

MIT licensed.
