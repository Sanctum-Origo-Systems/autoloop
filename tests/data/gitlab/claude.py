"""Stand-in for `claude -p`: it commits a file, or reviews one. It logs what it was started with.

A file `verdict` next to it has the answer of the reviewer, and with a file `hang`, the agent
commits something and then never ends. With a file `expires`, the login to GitLab runs out while it
works.
"""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE, prompt = Path(__file__).parent, sys.argv[-1]
with open(HERE / "claude.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps({"args": sys.argv[1:], "env": dict(os.environ)}) + "\n")

if '"approved": true | false' in prompt:
    verdict = HERE / "verdict"
    text = verdict.read_text(encoding="utf-8") if verdict.exists() else '{"approved": true}'
else:
    text = "done"
    number = re.search(r"issue #(\d+)", prompt)[1]
    Path(f"fox{number}.txt").write_text(f"{time.time()}\n", encoding="utf-8")
    for command in (["add", f"fox{number}.txt"], ["commit", "-q", "-m", "feat: fox"]):
        subprocess.run(["git", *command], check=True)
    if (HERE / "expires").exists():
        (HERE / "expired").touch()
    if (HERE / "hang").exists():
        (HERE / "hanging").touch()
        time.sleep(600)
print(json.dumps({"result": text, "total_cost_usd": 0.01, "usage": {}}))
