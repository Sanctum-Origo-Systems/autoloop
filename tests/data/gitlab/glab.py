"""Stand-in for `glab api`, for a project in groups within groups.

The answers are recorded ones of gitlab.com, with made-up content. state.json next to this file
has the issues, merge requests and notes, and `answers`, which come before everything else. As
with the real one, there is no answer without a login. With a file `expired` next to it, no login
is valid any more.
"""

import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

HERE = Path(__file__).parent
PROJECT = "projects/acme%2Ftools%2Fpython%2Fwidget"


def show(status, body, **headers):
    """Print an answer as `glab api --include` does."""
    kind = "text/html" if body.lstrip().startswith("<") else "application/json"
    headers = {"Content-Type": kind, "X-Gitlab-Meta": '{"version":"1"}'} | headers
    lines = [f"HTTP/2.0 {status} Words", *(f"{name}: {text}" for name, text in headers.items())]
    print("\n".join(lines), end=f"\n\n{body}")


def fail(status, answer, words):
    show(status, json.dumps(answer))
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
        commit = git("rev-parse", "--verify", "--quiet", f"refs/heads/{unquote(rest[1])}")
        if not commit:
            fail(404, {"message": "404 Branch Not Found"}, "404 Branch Not Found (HTTP 404)")
        return {"commit": {"id": commit}}
    if kind == "pipelines":
        if rest and rest[0] not in state["jobs"]:
            fail(404, {"message": "404 Not found"}, "404 Not found (HTTP 404)")
        return state["jobs"][rest[0]] if rest else state["pipelines"]
    if (kind, rest[1:]) == ("jobs", ["trace"]) and rest[0] in state["traces"]:
        return state["traces"][rest[0]]
    if kind == "users":
        return [
            user for user in state["users"] if query["search"].lower() in user["username"].lower()
        ]
    items = state[kind]
    if kind == "labels" and not rest:
        if method == "POST":
            if data["name"] == state.get("refused_label"):
                fail(500, {"message": "500 Internal Server Error"}, "500 (HTTP 500)")
            items[data["name"]] = data
            return data
        return [{"name": name} for name in items]
    if not rest:
        if method == "GET":
            return [item for item in items.values() if matches(item, query)]
        if data.get("target_project_id") == 0:
            fail(404, {"message": "404 Not found"}, "404 Not found (HTTP 404)")
        if kind == "issues":
            number = str(max(map(int, items)) + 1)
            items[number] = {**items["2"], "iid": int(number), "state": "opened"}
            return change(items[number], data)
        for number, mr in items.items():
            if mr["source_branch"] == data["source_branch"] and mr["state"] == "opened":
                text = (
                    f"Another open merge request already exists for this source branch: !{number}"
                )
                fail(409, {"message": [text]}, f"map[message:[{text}]]")
        number = str(max(map(int, items)) + 1)
        url = f"https://gitlab.com/acme/tools/python/widget/-/merge_requests/{number}"
        items[number] = {**state["new_mr"], **data, "iid": int(number), "web_url": url}
        return items[number]
    number, *what = rest
    if number not in items:
        fail(404, {"message": "404 Not found"}, "404 Not found (HTTP 404)")
    item = items[number]
    if kind == "merge_requests" and "origin" in state:
        item["sha"] = git("rev-parse", f"refs/heads/{item['source_branch']}")
    if what == ["notes"]:
        notes = state["notes"].setdefault(f"{kind}/{number}", [])
        if method == "POST":
            notes.append({**state["new_note"], "body": data["body"]})
            return notes[-1]
        return notes
    if what == ["resource_state_events"]:
        return item.get(what[0], [])
    if what == ["related_merge_requests"]:
        return [mr for mr in state["merge_requests"].values() if f"#{number}" in mr["description"]]
    if what:
        return item[what[0]]
    if method == "PUT" and "reviewer_ids" in data:
        item["reviewers"] = [user for user in state["users"] if user["id"] in data["reviewer_ids"]]
        return item
    return change(item, data) if method == "PUT" else item


def main(args):
    with open(HERE / "started.jsonl", "a", encoding="utf-8") as log:
        log.write(json.dumps({"pid": os.getpid(), "session": os.getsid(0), "args": args}) + "\n")
    if args == ["--version"]:
        print(json.loads((HERE / "state.json").read_text(encoding="utf-8"))["version"])
        return
    method, address = args[args.index("--method") + 1], args[args.index("--method") + 2]
    data = json.load(sys.stdin) if "--input" in args else None
    url = urlsplit(address)
    query = {key: values[0] for key, values in parse_qs(url.query).items()}
    if not os.environ.get("GITLAB_TOKEN") and address == PROJECT:
        fail(404, {"message": "404 Project Not Found"}, "404 Project Not Found (HTTP 404)")
    if not os.environ.get("GITLAB_TOKEN") or (HERE / "expired").exists():
        fail(401, {"message": "401 Unauthorized"}, "401 Unauthorized (HTTP 401)")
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
        stdout, stderr, code, *headers = fixed
        status = re.search(r"HTTP (\d{3})", stderr)
        if status or stdout or code == 0:  # without a network, there is no answer at all
            status = status[1] if status else 500 if code else 200
            show(status, stdout, **(headers[0] if headers else {}))
        print(stderr, end="", file=sys.stderr)
        sys.exit(code)
    if "page" in query:
        size, page = int(query["per_page"]), int(query["page"])
        result = result[size * (page - 1) : size * page]
    if isinstance(result, str):
        show(200, result, **{"Content-Type": "text/plain; charset=utf-8"})
    else:
        show(200, json.dumps(result))


main(sys.argv[1:])
