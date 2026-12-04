"""Optionally recover a DSH turn after its transport retries are exhausted."""
import json
import os
import re
import subprocess
import sys
import time

def run_turn(command, stdin):
    final = {}
    with subprocess.Popen(command, stdin=stdin, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT) as child:
        for line in child.stdout:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
            if line.startswith(b'{"type":"final"'):
                try:
                    final = json.loads(line)
                except ValueError:
                    final = {}
        return child.wait(), final

def main(prompt, command):
    session = os.environ.get("FCS_DSH_RESUME_SESSION")
    if session:
        code, final = run_turn([*command, "--session-id", session,
            "Continue the interrupted task. The exported /app/submission files were restored. "
            "Check other working paths before relying on them."], subprocess.DEVNULL)
    else:
        with open(prompt, "rb") as stream:
            code, final = run_turn([*command, "-"], stream)
    delays = (20, 60) if os.environ.get("FCS_DSH_RETRY_TRANSPORT") == "1" else ()
    for delay in delays:
        reason = final.get("reason") or {}
        session = final.get("sessionId") or ""
        error = reason.get("error") or {}
        unavailable = error.get("code") == "SERVER" and error.get("status") == 503
        if (code != 1 or reason.get("kind") != "error" or
                (not unavailable and error.get("code") not in {"TRANSPORT", "TIMEOUT"}) or
                not re.fullmatch(r"session-[a-zA-Z0-9-]+", session)):
            break
        print(f"DSH connection interrupted; resuming the same session after {delay}s", flush=True)
        time.sleep(delay)
        code, final = run_turn([*command, "--session-id", session,
                                "Continue the interrupted task from the existing workspace."], subprocess.DEVNULL)
    return code

if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
