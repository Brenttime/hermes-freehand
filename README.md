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

- The plugin captures the calling agent’s `tool_progress_callback` and the gateway’s
  **runtime** session/transport ownership at launch. A daemon thread tails the job’s
  `events.jsonl` through resumes, checks for a lost unit and drains the log and
  worktree once more when `end.json` appears. It never guesses a chat from the
  focused window, job metadata or durable session ID.
- `tui_gateway/tool_progress.py` routes `subagent.start/tool/progress/complete` to
  the session even with ordinary tool progress disabled. Desktop retires ordinary
  tool progress at turn end. Its `gateway-event/tools.ts` projects native subagent
  events into `store/subagents.ts` independently of the assistant bubble. The
  plugin also registers the job with Hermes’ in-process subagent registry:
  `use-subagent-snapshot.ts` would otherwise prune it at the next `subagent.list`
  refresh (5 s). `subagent.tail` serves a bounded private temporary transcript,
  removed at teardown. No fake assistant messages, child sessions or core edits.
- This live view needs a compatible gateway in the launching process (tested with
  Hermes `2e0157dd930`). Without it, the regular job tools still work. The **unit**
  survives a gateway restart, not the live watcher. Closing/replacing the session
  can end the feed; Desktop also suppresses mid-flight updates on an explicitly
  interrupted turn. Rows are not permanent chat history.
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

Optional isolated gateway integration check (no Freehand/model run, service or live
chat required). Use an installed Hermes checkout and its Python environment:

```bash
H="$HOME/.hermes/hermes-agent"
HERMES_DISABLE_LAZY_INSTALLS=1 PYTHONPATH="$H" "$H/venv/bin/python" -B tests/gateway_smoke.py
```

This uses a temporary Hermes home and Git repo, a fixture launcher and an in-memory
transport. It exercises the installed `_agent_cbs` → `_on_tool_progress` → event
path **after** `message.complete`, then `subagent.list` and `subagent.tail` across
Desktop’s refresh interval and roster cleanup. It does not open the graphical UI.

MIT licensed.
