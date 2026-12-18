# Freehand for Hermes

Run a [Freehand](https://github.com/microsoft/FreeHand) coding job from Hermes.
Ordinary Desktop jobs stay in the conversation. All jobs still run under durable
`systemd --user` units and can outlive the gateway. Use a trusted Git worktree.

**Set up an agent:** [Requirements](#requirements) → [Install](#install) →
[Make Freehand the default coding workflow](#make-freehand-the-default-coding-workflow) →
[Verify a real handoff](#verify-a-real-handoff).

| Tool | Behavior |
| --- | --- |
| `freehand_run(task, workdir)` | Start **one** job on the caller's model, provider and effort. On supported Desktop, wait for up to `wait_seconds` (default 12, clamped to 1–25). |
| `freehand_follow(job_id)` | Another bounded wait in the originating live Desktop session. No new job. Also drains a fast/completed job. |
| `freehand_run(..., mode="async")` | Explicit background job: return ID, request the normal terminal completion notice, end the turn. Also the fallback off Desktop. |
| `freehand_status(job_id?)` | State, grouped activity and recent check outcomes, or recent jobs. No command log. |
| `freehand_result(job_id)` | End status, usage, filtered public `end.summary`, grouped activity and tracked Git counts vs starting commit (can include pre-existing work). |
| `freehand_stop(job_id)` | Stop the unit, including between follow calls. |

Optional `model`, `provider` and `effort` override mirroring; `provider="freehand-default"`
uses Freehand's own config. `max_resumes` controls continuation at Freehand's turn cap.

## What appears in Desktop

The **calling Hermes** writes ordinary assistant Markdown. The tool instructions and
[bundled workflow](skills/freehand/SKILL.md) ask it to report focus, evidence, check
outcomes and known acceptance criteria between windows, then finish in chat.
The final foreground run/follow result includes `file_summary.files`: safe relative
paths with cumulative observed `added`/`removed` counts across **all** windows,
including files no longer in `recent_observed_changes`. Unknown counts are null.
The list is bounded to the first 32 paths and 4 KiB serialized; check
`file_summary.truncated` and `worktree` for limits. This is a summary of samples,
not a complete inventory, net diff, or proof of who made the changes.

Use those rows and `progress.checks` in a normal final **Files / Checks** report.
Hermes stores the real tool reply in its conversation. Desktop's `session.history`
display omits tool bodies, but retains that assistant Markdown across reloads.
Writing the report is the caller's decision, not text injected by a daemon.
There is no new job-side store of paths, diffs or logs. Follow while `continue_follow`
is true, not by rerunning the task. A tool window bounds the wait, not the model's
whole turn, launch, Git I/O or job duration. If ending early, keep the ID: foreground
requests **no** terminal notice. Follow in a later active turn of the same live
session or use status/result after restart. Async asks for one notice; if terminal
is unavailable the direct systemd fallback cannot notify.

The Subagents row is secondary. It groups inspections and checks, shows safe paths
and sampled deltas, and can continue after settlement while its owner is attached.
It does not send chat tools after settlement. The diagnostic `live_activity` describes
this watcher, not whether a card was rendered. The legacy TUI bridge stays async.
Unsupported hosts or missing in-process hooks don't prevent durable launch.

### Native card and its limits

Verified against Hermes `2e0157dd930` (in-process GUI gateway). The actual
`TurnRunner.progress_callback` is not a file edit channel. Ordinary start/complete
callbacks also have tool-execution, snapshot and/or API semantics. Instead, a
foreground handler checks the GUI policy, exact adopted parent, live session object,
authority and executing generation, then uses the gateway's local completion payload
builder and `publish_execution` fence. A completed **observation** uses the viewer's
`edit_file` presentation alias, absolute path, `observation_only`, Freehand job ID,
unique observation ID and attributed `inline_diff`. No `tool.start`, mutation,
replay of commands, model-visible fake tool call, invented assistant message or
history write. Desktop may label the collapsed viewer part generically as an edit.
This uses version-specific Hermes internals, not a stable plugin card API.

- Desktop's `SettledChangedFiles` in `assistant-message.tsx` reads only the last,
  non-running message's parts. `changed-files.ts` accepts only file-edit tool names
  and sums inline +/- lines by path. Interim prose can split messages. Report
  structured observations live, but drain eligible diffs together in the **finishing**
  run/follow call, after the final sample. Repeating follow doesn't double them.
  Later assistant boundaries or a new user turn can hide the card. The native
  Review action looks at the actual workspace, which may differ after a commit.
- **The card itself is not persisted.** `session.history` shows genuine deferred
  run/follow calls, not extra viewer projections. Reloading loses the widget,
  not the assistant's final report. Persistent parity would need a core path to store
  attributed external edits and hydrate them as message parts. There's no safe
  plugin-only way to force placement on arbitrary later messages either.
- The feed is in-process, owner-scoped and single-consumer. Completed feeds expire
  on access after 15 minutes (at most 32 retained); restart, replacement, detachment,
  dropped events or missing follow may leave no card. Check `pending`, `projected`
  (published, **not** proof of paint), `omitted`, `worktree`, `watcher_reason` and
  `warning`. The queue caps at 64 patches / 256 KiB per job. No diff spool in job state.
- Git sampling starts **before** dispatch, including dirty and untracked bytes. Counts
  are observed transitions, not necessarily the net patch or proof of authorship.
  Rapid write/revert can be missed; external writers can be included. Use separate
  worktrees: overlapping plugin watchers disable further sampling. Non-Git, links,
  ignored/private paths, unstable/large files, binary or suspect content may yield
  only stats or nothing. Limits include 512 paths, 128 KiB/file, 16 MiB retained
  baseline, 5,000 lines and 24 KiB per inline patch. No truncated patches with
  misleading counts. Only displayable text deltas can yield green/red stats.
- Tools return bounded activity buckets, validated operands, recent check exit codes
  and strictly parsed count suffixes where available, not shell commands or output.
  For example, `python3 -B -m unittest -v` can yield `unittest: exit 0 · Ran 3 tests · OK`.
  A `cd … && pytest` exit describes the command as a whole. Compound scripts and
  remote commands get fixed activity labels, not inferred test exits. Heredoc
  bodies are never parsed for activity. Only a live worktree can validate file
  operands; status/result replay does not recover those names.
  Only successful final public summaries are eligible; they are **untrusted claims**,
  bounded and filtered. No reasoning/text stream, stderr, private prompt or raw
  JSONL in the activity view. Redaction is heuristic. Use only repositories and
  profiles where showing source in local chat and sharing tool results with the
  caller is acceptable. Existing job management tools remain profile-level.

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

Installing the plugin gives an agent the tools. **It does not tell the agent to
choose them over its own editor.** Configure each profile that should use Freehand.
First check the [requirements](#requirements), then run:

```bash
hermes profile list
profile=default  # or an existing profile ID, e.g. coder
hermes -p "$profile" plugins install Brenttime/hermes-freehand --enable
```

If already installed, use `hermes -p "$profile" plugins enable freehand` instead.
Check registration and tool access separately:

```bash
hermes -p "$profile" plugins doctor freehand --ci
hermes -p "$profile" tools list --platform cli | grep -i freehand
hermes -p "$profile" tools list --platform discord | grep -i freehand  # if used
```

Expect five registered tools and `enabled` on the platform you use. If a platform
is missing the toolset, run `hermes -p "$profile" tools enable --platform cli freehand`
(replace `cli` with `discord` for Discord). Enable it only for trusted users:
[Freehand runs as your OS user](#safety).

## Make Freehand the default coding workflow

Append the block below **once** to the agent's `SOUL.md`. Keep its existing
identity and other instructions. With the standard Hermes layout, edit:

| Agent | Operating instructions |
| --- | --- |
| Default | `~/.hermes/SOUL.md` |
| Named profile, e.g. `coder` | `~/.hermes/profiles/coder/SOUL.md` |

If you use a custom profile home, edit `SOUL.md` in that home. The
[Freehand skill](skills/freehand/SKILL.md) explains the details; the rule below
makes the choice explicit even when the agent doesn't discover the skill.

```markdown
## Coding workflow
Use Freehand by default for implementation, including small fixes, scripts,
refactors and tests, unless I request another approach. Keep investigation,
planning, review and independent verification in Hermes.

Before editing code or delegating implementation, load the freehand skill if
available. Call freehand_run once with a trusted absolute workdir and a
self-contained task: scope, constraints, acceptance criteria and tests. If the
tool is deferred, use tool_describe and tool_call. Inherit my current model,
provider and effort. Don't commit, push or deploy unless requested.

Keep the returned job_id. While continue_follow is true, call freehand_follow
with that same ID in this turn. Report meaningful changes, checks and blockers,
not shell logs. In async mode, share the ID and end the turn. On completion,
read freehand_result. Never relaunch to get progress. If the tool fails, check
any existing job and explain the blocker before falling back.

Inspect the diff and verify the requested behavior. Finish with a short Files
and Checks report in chat, including safe file counts when available and any
unverified work. Respect the original scope and approval requirements.
```

Start a **new conversation** in that profile (`/new` in chat). This is a default
instruction, not a technical restriction on which tools the agent can call.

## Verify a real handoff

Create a disposable repository on the machine running Hermes:

```bash
repo=$(mktemp -d) && git -C "$repo" init -q &&
  git -C "$repo" -c user.name=Demo -c user.email=demo@example.org commit -q --allow-empty -m baseline &&
  printf 'In %s, create hello.py that prints hello. Run it with python3, verify the output, and leave it uncommitted.\n' "$repo"
```

Paste the printed request into the new conversation **without naming Freehand**.
This tests whether the agent chooses it by default. A working handoff shows one
`freehand_run` and a job ID, not just a successful file edit.

- **Desktop:** expect `freehand_follow` only if the first window didn't finish.
  Look for file and test updates, then the final report. The [Review card](#native-card-and-its-limits)
  is temporary; its absence alone doesn't mean the job failed.
- **Discord or other async hosts:** expect the ID first. If no notice arrives,
  ask the same agent to check `freehand_status` and `freehand_result` for that ID.
- **Only direct edits?** Check the active profile's `SOUL.md`, start a new session,
  and confirm the toolset is enabled there. If `freehand_follow` is missing after
  an upgrade, see [Activating a local change](#activating-a-local-change).

In the original shell, `git -C "$repo" status --short` should show `?? hello.py`
and `python3 "$repo/hello.py"` should print `hello`.

## Activating a local change

This checkout alone does not update a running gateway. When safe, deploy the updated
plugin directory (including `progress.py` and `follow.py`) and refresh any copied
`SKILL.md` in the intended profile. Reload the plugin host in a maintenance window
and start a new Desktop session. Check that `freehand_follow` is available, including
through tool search. Old running units do not acquire a foreground feed retroactively.

## Files

- Job state: `~/.local/state/hermes-freehand/jobs/<id>/` (`prompt.txt`, `events.jsonl`, `run.err`, `end.json`,
  `meta.json`). Override with `FREEHAND_JOBS_DIR`.
- Units: `systemctl --user status freehand-<id>`.

## Safety

Freehand has **no sandbox**: commands run as your user with network access. Point it at git repos or worktrees you
trust, or run it in a container (see Freehand's `docs/container.md`).

## Development

Use an existing environment with pytest. The integration pair additionally needs
the installed gateway Python and local pnpm cache (esbuild, React, React DOM and
jsdom). No network, running gateway, UI session, model or Freehand job required.

```bash
python -m pytest -q tests
H="$HOME/.hermes/hermes-agent"
V=$(PYTHONPATH="$H" python3 -B -c 'import sys; from pathlib import Path; from pm.environments import committed_venv; print(committed_venv(Path(sys.argv[1])))' "$H")
F=$(mktemp)
PYTHONPATH="$H" "$V/bin/python" -B tests/gateway_smoke.py "$F" && HERMES_SRC="$H" node tests/desktop.cjs "$F"
rm -f "$F"
```

The smoke uses temporary homes/repo, real WebSocket dispatcher, session authority,
AIAgent and deferred `tool_call`, deterministic HTTP responses and a terminal stub.
The JS test bundles the installed `useMessageStream`, subagent store, runtime conversion, settled
selector, parser, `ChangedFilesCard` and `DiffCount` without editing Hermes. The
two-window grove fixture runs real local unittests, checks the forced Hermes
redactor, stored tool reply and an assistant report derived from that reply. It
feeds captured frames through `message.complete`, tests DOM text, color classes,
button targets and actual `session.history` hydration. A headless shell supplies
assistant-ui state, UI services, motion/icons, labels and action spies. This isn't
an Electron screenshot or an end-to-end test of the Review pane.

MIT licensed.
