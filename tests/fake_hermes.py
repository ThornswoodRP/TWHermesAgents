"""A stand-in for the hermes command in apply.py's tests: only
`hermes -p <bot> cron list --all|create|edit|run|remove`, printed as Hermes 0.23.0
prints them (hermes_cli/cron.py cron_list). It keeps the jobs in the JSON
file named by FAKE_HERMES_STATE, logs each call beside it, and fails every
call when the state file holds {"broken": true}."""

import json
import os
import sys
import uuid
from pathlib import Path

state_file = Path(os.environ["FAKE_HERMES_STATE"])
state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
args = sys.argv[1:]
with open(state_file.with_suffix(".log"), "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
if state.get("broken"):
    print("Error: the cron store is not writable", file=sys.stderr)
    sys.exit(1)
if args[:1] != ["-p"] or args[2:3] != ["cron"]:
    sys.exit(2)
profile, verb, rest = args[1], args[3], args[4:]
jobs = state.setdefault("jobs", {}).setdefault(profile, [])


def options(items):
    out, i = {}, 0
    while i < len(items):
        if items[i].startswith("--"):
            out.setdefault(items[i][2:], []).append(items[i + 1])
            i += 2
        else:
            out.setdefault("_", []).append(items[i])
            i += 1
    return out


if verb == "list":
    if not jobs:
        print(f"No scheduled jobs in profile '{profile}'.")
    for job in jobs:
        print(f"  {job['id']} [{job.get('state', 'active')}]")
        print(f"    {'Name:':<11}{job['name']}")
        print(f"    {'Schedule:':<11}{job.get('schedule_display', job['schedule'])}")
        if job.get("next_run_at"):
            print(f"    {'Next run:':<11}{job['next_run_at']}")
        print(f"    {'Script:':<11}{job.get('script', '')}")
        print()
    sys.exit(0)
o = options(rest)
if verb == "create":
    schedule, prompt = o["_"]
    jobs.append({"id": uuid.uuid4().hex[:12], "name": o["name"][0], "schedule": schedule, "prompt": prompt,
                 "skills": o.get("skill", []), "script": o.get("script", [""])[0], "deliver": o["deliver"][0],
                 "timezone": o.get("timezone", [None])[0]})
elif verb == "edit":
    job = next(j for j in jobs if j["id"] == o["_"][0])
    job.update({"name": o["name"][0], "prompt": o["prompt"][0],
                "skills": o.get("skill", []), "deliver": o["deliver"][0]})
    for key in ("schedule", "script", "timezone"):
        if key in o:
            job[key] = o[key][0]
elif verb == "run":
    job = next((j for j in jobs if j["id"] == o["_"][0]), None)
    if job is None:
        print(f"Job '{o['_'][0]}' not found", file=sys.stderr)
        sys.exit(1)
    job["runs"] = job.get("runs", 0) + 1
    job["state"] = "active"  # Hermes's trigger_job resumes a paused job
elif verb == "remove":
    before = len(jobs)
    jobs[:] = [j for j in jobs if j["id"] != o["_"][0]]
    if len(jobs) == before:
        print(f"Job '{o['_'][0]}' not found", file=sys.stderr)
        sys.exit(1)
else:
    sys.exit(2)
state_file.write_text(json.dumps(state), encoding="utf-8")
