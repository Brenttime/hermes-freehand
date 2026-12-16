---
name: freehand
description: Use when doing coding work. Run it in Freehand jobs.
version: 1.0.0
license: MIT
metadata:
  hermes:
    tags: [Coding-Agent, Freehand, Harness]
---

# Freehand coding jobs

## When to Use
- Coding work: builds, bug fixes, refactors, features, harness tests. Not for research or ops.

## How
1. Make sure the target is a git repo or worktree (Freehand has no sandbox; `git init` a scratch dir if needed).
2. Call `freehand_run(task, workdir)`. The task must be self-contained: Freehand knows nothing of this chat. Include
   goals, file paths, constraints, and how to verify ("run the tests", "commit when green").
3. Don't pass `model`/`provider`/`effort` unless the user named one; the plugin mirrors your own model.
4. End your turn after launching. Don't poll. On supported Hermes Desktop sessions, the Freehand job row in
   Subagents shows live command/test outcomes and observed Git changes. A completion notice arrives in chat.
5. On completion, call `freehand_result(job_id)`, check the diff and summary, verify the important claims
   yourself (run the tests), then report.
6. Progress on request: `freehand_status(job_id)`. Cancel: `freehand_stop(job_id)`.

## Pitfalls
- If the tools are missing, the plugin isn't enabled for this profile, or the session started before it was
  installed: `hermes plugins install Brenttime/hermes-freehand --enable`, then start a new session.
- `copilot` mirroring needs Freehand installed via the repo's `freehand-patch/install-freehand.sh`; otherwise pass provider/model.
