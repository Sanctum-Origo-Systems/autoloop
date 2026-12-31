"""Stand-in for `glab api`, for a project in groups within groups.

The answers are recorded ones of gitlab.com, with made-up content. state.json next to this file
has the issues, merge requests and notes, and `answers`, which come before everything else. As
with the real one, there is no answer without a login.
"""

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

HERE = Path(__file__).parent
PROJECT = "projects/acme%2Ftools%2Fpython%2Fwidget"


def fail(answer, words):
    print(json.dumps(answer))
    sys.exit(f"glab: {words}")


def git(*args):
    command = ["git", "-C", str(HERE / "origin.git"), *args]
    return subprocess.run(command, capture_output=True, text=True).stdout.strip()


def matches(item, query):
    wanted = query.get("state", "all")
    return (
        wanted in ("all", item["state"])
        and query.get("labels", "") in ("", *item["labels"])
        and query.get("source_branch") in (None, item.get("source_branch"))
    )


def change(item, data):
    def names(key):
        return set(filter(None, data.get(key, "").split(",")))

    labels = names("labels") if "labels" in data else set(item["labels"])
    item["labels"] = sorted((labels | names("add_labels")) - names("remove_labels"))
    states = {"close": "closed", "reopen": "opened"}
    item["state"] = states.get(data.get("state_event"), item["state"])
    item |= {key: data[key] for key in ("title", "description") if key in data}
    return item


def answer(state, method, path, query, data):
    if not path.startswith(f"{PROJECT}/"):
        return state["others"][path]
    # `labels` has them by name, in the form of the other kinds.
    kind, *rest = path.removeprefix(f"{PROJECT}/").split("/")
    if (kind, rest[:1]) == ("repository", ["branches"]):
        return {"commit": {"id": git("rev-parse", f"refs/heads/{unquote(rest[1])}")}}
    if kind == "pipelines":
        return state["jobs"][rest[0]] if rest else state["pipelines"]
    items = state[kind]
    if not rest:
        if method == "GET":
            return [item for item in items.values() if matches(item, query)]
        if kind == "issues":
            number = str(max(map(int, items)) + 1)
            items[number] = {**items["2"], "iid": int(number), "state": "opened"}
            return change(items[number], data)
        for number, mr in items.items():
            if mr["source_branch"] == data["source_branch"] and mr["state"] == "opened":
                text = (
                    f"Another open merge request already exists for this source branch: !{number}"
                )
                fail({"message": [text]}, f"map[message:[{text}]]")
        number = str(max(map(int, items)) + 1)
        url = f"https://gitlab.com/acme/tools/python/widget/-/merge_requests/{number}"
        items[number] = {**state["new_mr"], **data, "iid": int(number), "web_url": url}
        return items[number]
    number, *what = rest
    if number not in items:
        fail({"message": "404 Not found"}, "404 Not found (HTTP 404)")
    item = items[number]
    if kind == "merge_requests" and "origin" in state:
        item["sha"] = git("rev-parse", f"refs/heads/{item['source_branch']}")
    if what == ["notes"]:
        notes = state["notes"].setdefault(f"{kind}/{number}", [])
        if method == "POST":
            notes.append({**state["new_note"], "body": data["body"]})
            return notes[-1]
        return notes
    if what:
        return item[what[0]]
    return change(item, data) if method == "PUT" else item


def main(args):
    with open(HERE / "started.jsonl", "a", encoding="utf-8") as log:
        log.write(json.dumps({"pid": os.getpid(), "session": os.getsid(0), "args": args}) + "\n")
    if not os.environ.get("GITLAB_TOKEN"):
        fail({"message": "401 Unauthorized"}, "401 Unauthorized (HTTP 401)")
    method, address = args[args.index("--method") + 1], args[args.index("--method") + 2]
    data = json.load(sys.stdin) if "--input" in args else None
    url = urlsplit(address)
    query = {key: values[0] for key, values in parse_qs(url.query).items()}
    with open(HERE / "state.json", "r+", encoding="utf-8") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        state = json.load(file)
        with open(HERE / "log.jsonl", "a", encoding="utf-8") as log:
            log.write(json.dumps([method, address, data]) + "\n")
        fixed = state.get("always") or state["answers"].get(f"{method} {url.path}")
        if not fixed:
            result = answer(state, method, url.path, query, data)
            file.seek(0)
            file.truncate()
            json.dump(state, file)
    if fixed:
        time.sleep(state.get("seconds", 0))
        stdout, stderr, code = fixed
        print(stdout, end="")
        print(stderr, end="", file=sys.stderr)
        sys.exit(code)
    if "page" in query:
        size, page = int(query["per_page"]), int(query["page"])
        result = result[size * (page - 1) : size * page]
    print(result if isinstance(result, str) else json.dumps(result), end="")


main(sys.argv[1:])
