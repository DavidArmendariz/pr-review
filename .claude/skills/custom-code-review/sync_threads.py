#!/usr/bin/env python3
"""Write one JSON file per GitHub review thread on a PR, ready for the review page's db.

Usage: sync_threads.py <owner/repo> <number> <boxes.json> <out_dir>
boxes.json maps a thread's first comment id to the page element that shows it:
  {"4575638033": "post-run-now", "4568682106": "bugbot-origin"}
Only threads listed there are written, as <out_dir>/c<first comment id>.json, with
fields: box, path, line, subject, hunk (last lines of the diff), url, resolved, outdated, comments[{author, body, at, url}], synced_at.
"""

import datetime
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import review_config  # noqa: E402

QUERY = """
query($owner:String!, $repo:String!, $n:Int!) {
  repository(owner:$owner, name:$repo) {
    pullRequest(number:$n) {
      reviewThreads(first:100) {
        nodes {
          isResolved isOutdated path line originalLine subjectType
          comments(first:100) { nodes { databaseId author { login } body createdAt url diffHunk } }
        }
      }
    }
  }
}
"""
BODY_LIMIT = 2000
HUNK_LINES = 6


def clean(body):
    body = re.sub(r"<!--.*?-->", "", body or "", flags=re.S)
    body = re.sub(r"<details>.*?</details>", "", body, flags=re.S)
    body = re.sub(r"<div>\s*<a [^>]*cursor\.com[^>]*>.*?</div>", "", body, flags=re.S)
    body = re.sub(r"<[^>]+>", "", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return body if len(body) <= BODY_LIMIT else body[:BODY_LIMIT] + "…"


def main():
    repo, number, boxes_file, out_dir = sys.argv[1], int(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4])
    boxes = json.loads(boxes_file.read_text())
    owner, name = repo.split("/")
    raw = subprocess.run(
        ["gh", "api", "graphql", "-f", f"query={QUERY}", "-F", f"owner={owner}", "-F", f"repo={name}",
         "-F", f"n={number}"],
        capture_output=True, text=True, check=True, env=review_config.gh_env(review_config.account_for(repo)),
    ).stdout
    threads = json.loads(raw)["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
    out_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    written = []
    for thread in threads:
        comments = thread["comments"]["nodes"]
        if not comments or str(comments[0]["databaseId"]) not in boxes:
            continue
        first_id = str(comments[0]["databaseId"])
        doc = {
            "box": boxes[first_id],
            "path": thread["path"],
            "line": thread["line"] or thread["originalLine"],
            "url": comments[0]["url"],
            "subject": (thread.get("subjectType") or "LINE").lower(),
            "hunk": "\n".join((comments[0].get("diffHunk") or "").splitlines()[1:][-HUNK_LINES:]),
            "resolved": thread["isResolved"],
            "outdated": thread["isOutdated"],
            "comments": [
                {"author": (c["author"] or {}).get("login", "ghost"), "body": clean(c["body"]),
                 "at": c["createdAt"], "url": c["url"]}
                for c in comments
            ],
            "synced_at": now,
        }
        path = out_dir / f"c{first_id}.json"
        path.write_text(json.dumps(doc, indent=1))
        written.append({"doc_id": f"c{first_id}", "file": str(path), "box": doc["box"], "comments": len(comments)})
    json.dump(written, sys.stdout, indent=1)


if __name__ == "__main__":
    main()
