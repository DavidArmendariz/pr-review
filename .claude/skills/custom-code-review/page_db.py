#!/usr/bin/env python3
"""The review page's local data: button presses, their outcomes, followed GitHub threads, ignores.

One JSON file per review, `<reviews_dir>/<repo-name>-<n>.db.json`, shared by the inbox (which
serves the page and answers its buttons) and by review sessions:
  {"collections": {"requests": {id: doc}, "acks": {id: doc}, "threads": {...}, "ignored": {...}}}

CLI:
  page_db.py pending <owner/repo> <n>           requests with no final ack, oldest first, as JSON
  page_db.py list <owner/repo> <n> <collection> that collection's docs, as JSON {id: doc}
  page_db.py ack <owner/repo> <n> <id> working
  page_db.py ack <owner/repo> <n> <id> done [url]
  page_db.py ack <owner/repo> <n> <id> failed <one short line>
  page_db.py sync <owner/repo> <n>              refresh the followed GitHub threads
"""

import datetime
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import review_config  # noqa: E402

NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+-\d+$")
FINAL = ("done", "failed")


class BadNameError(Exception):
    pass


def name_for(repo, number):
    return f"{repo.split('/')[1]}-{number}"


def path_for(name):
    if not NAME_RE.match(name):
        raise BadNameError(name)
    return review_config.REVIEWS_DIR / f"{name}.db.json"


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def load(name):
    path = path_for(name)
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    data.setdefault("collections", {})
    return data


def version(name):
    """Changes whenever the file does; the page waits on it."""
    try:
        return path_for(name).stat().st_mtime_ns
    except FileNotFoundError:
        return 0


def mutate(name, change):
    """Read, change and replace the file under a lock, so the inbox and a session can't lose each other's write."""
    path = path_for(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = load(name)
        result = change(data["collections"])
        handle, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
        with os.fdopen(handle, "w") as out:
            json.dump(data, out, indent=1)
        os.replace(tmp, path)
        return result


def set_doc(name, collection, doc_id, doc):
    mutate(name, lambda collections: collections.setdefault(collection, {}).__setitem__(doc_id, doc))


def delete_doc(name, collection, doc_id):
    mutate(name, lambda collections: collections.get(collection, {}).pop(doc_id, None))


def ack(name, request_id, state, url=None, error=None):
    doc = {"state": state, "at": now()}
    if url:
        doc["url"] = url
    if error:
        doc["error"] = error
    set_doc(name, "acks", request_id, doc)


def pending(name):
    collections = load(name)["collections"]
    acks = collections.get("acks", {})
    waiting = [{"id": request_id, **doc, "ack": acks.get(request_id)}
               for request_id, doc in collections.get("requests", {}).items()
               if (acks.get(request_id) or {}).get("state") not in FINAL]
    return sorted(waiting, key=lambda request: request.get("created_at", ""))


def sync_threads(repo, number):
    """Runs sync_threads.py and stores what it wrote. Returns how many threads are followed."""
    name = name_for(repo, number)
    boxes = review_config.REVIEWS_DIR / f"{name}.threads.json"
    if not boxes.exists():
        return 0
    with tempfile.TemporaryDirectory() as out_dir:
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parent / "sync_threads.py"), repo, str(number), str(boxes), out_dir],
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout).strip()[-300:])
        docs = {entry["doc_id"]: json.loads(Path(entry["file"]).read_text()) for entry in json.loads(result.stdout)}
    mutate(name, lambda collections: collections.setdefault("threads", {}).update(docs))
    return len(docs)


def follow_thread(repo, number, comment_id, box):
    boxes = review_config.REVIEWS_DIR / f"{name_for(repo, number)}.threads.json"
    current = json.loads(boxes.read_text()) if boxes.exists() else {}
    current[str(comment_id)] = box
    boxes.write_text(json.dumps(current, indent=1))


def main():
    args = sys.argv[1:]
    if len(args) < 3 or args[0] not in ("pending", "list", "ack", "sync") or not args[2].isdigit():
        sys.exit(__doc__.strip())
    command, repo, number = args[:3]
    name = name_for(repo, number)
    if command == "pending":
        json.dump(pending(name), sys.stdout, indent=1)
    elif command == "list" and len(args) == 4:
        json.dump(load(name)["collections"].get(args[3], {}), sys.stdout, indent=1)
    elif command == "ack" and len(args) >= 5 and args[4] in ("working", *FINAL):
        state, extra = args[4], " ".join(args[5:]).strip()
        if state == "failed" and not extra:
            sys.exit("failed needs a reason")
        ack(name, args[3], state, url=extra if state == "done" else None, error=extra if state == "failed" else None)
        print(f"{args[3]}: {state}")
    elif command == "sync" and len(args) == 3:
        print(f"{sync_threads(repo, int(number))} threads followed")
    else:
        sys.exit(__doc__.strip())


if __name__ == "__main__":
    main()
