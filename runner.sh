#!/bin/bash
# Freehand job runner. Usage: runner.sh <job_dir>
# Reads <job_dir>/args (one freehand CLI arg per line), prompt.txt, workdir, max_resumes.
# Writes events.jsonl, run.err, end.json. Resumes on stopped_max_turns (unlimited budget).
set -u
J="$1"
export PATH="$HOME/.local/bin:$PATH"
[ -f "$J/env" ] && set -a && . "$J/env" && set +a
mapfile -t ARGS < "$J/args"
WD="$(cat "$J/workdir")"
MAXR="$(cat "$J/max_resumes" 2>/dev/null || echo 20)"
cd "$WD" || { echo "{\"status\":\"error\",\"summary\":\"workdir missing: $WD\"}" > "$J/end.json"; exit 2; }
date -Is > "$J/started"
last_status() { grep '"type": "result"' "$J/events.jsonl" | tail -1 | python3 -c 'import sys,json
try: print(json.loads(sys.stdin.read()).get("status",""))
except Exception: print("")'; }
freehand "${ARGS[@]}" -p "$(cat "$J/prompt.txt")" --json >> "$J/events.jsonl" 2>> "$J/run.err"; rc=$?
n=0
while [ "$(last_status)" = "stopped_max_turns" ] && [ "$n" -lt "$MAXR" ]; do
  n=$((n+1)); echo "resume $n" >> "$J/run.err"
  freehand "${ARGS[@]}" -c -p "Continue the task until it is complete and verified." --json >> "$J/events.jsonl" 2>> "$J/run.err"; rc=$?
done
python3 - "$J" "$rc" "$n" <<'EOF'
import json, sys, datetime, os
j, rc, n = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
res = {}
for line in open(f"{j}/events.jsonl", errors="replace"):
    if '"type": "result"' in line:
        try: res = json.loads(line)
        except Exception: pass
out = {"status": res.get("status", "error" if rc else "unknown"), "exit_code": rc, "resumes": n,
       "summary": res.get("summary", ""), "usage": res.get("usage"),
       "ended": datetime.datetime.now().astimezone().isoformat(timespec="seconds")}
with open(f"{j}/end.tmp", "w") as f:
    json.dump(out, f, indent=1)
os.replace(f"{j}/end.tmp", f"{j}/end.json")
if out["status"] not in ("done", "completed", "replied", "error", "stopped_max_turns", "stopped_max_cost", "stopped_usage_limit", "stopped_refusal"): out["status"] = "unknown"
print(f"FREEHAND JOB {j.rsplit('/',1)[-1]} finished: status={out['status']} exit={rc} resumes={n}")
EOF
exit $rc
