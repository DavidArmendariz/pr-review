#!/usr/bin/env python3
"""Post one review comment on a PR as a review thread, as the account that owns the repo.

Usage: post_comment.py <owner/repo> <number> <commit> <path> <line> [start_line]  < body

Always a review thread, never a general PR comment, so replies can be followed. Tries the
line range, then the single line, then a file-level thread when GitHub says the line isn't
in the diff. Prints JSON {"id", "url", "placed"} where placed is range, line or file.
Exit codes: 0 posted, 2 bad arguments, 1 GitHub refused every placement or another error.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import review_config  # noqa: E402


class RefusedError(Exception):
    """GitHub answered 422: this placement isn't possible, another may be."""


class PostError(Exception):
    pass


def create(repo, number, payload, env):
    result = subprocess.run(["gh", "api", f"repos/{repo}/pulls/{number}/comments", "-X", "POST", "--input", "-"],
                            input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=60)
    if result.returncode == 0:
        return json.loads(result.stdout)
    message = (result.stderr or result.stdout).strip()
    if "HTTP 422" in message:
        raise RefusedError(message)
    raise PostError(message)


def placements(commit, path, line, start_line):
    base = {"commit_id": commit, "path": path}
    if start_line and start_line < line:
        yield "range", {**base, "line": line, "side": "RIGHT", "start_line": start_line, "start_side": "RIGHT"}
    yield "line", {**base, "line": line, "side": "RIGHT"}
    yield "file", {**base, "subject_type": "file"}


def post(repo, number, commit, path, line, start_line, body, env=None):
    """Returns {"id", "url", "placed"}. Raises PostError when nothing was posted."""
    env = env or review_config.gh_env(review_config.account_for(repo))
    refusal = "GitHub refused the comment"
    for placed, payload in placements(commit, path, line, start_line):
        try:
            comment = create(repo, number, {**payload, "body": body}, env)
        except RefusedError as error:
            refusal = str(error)
            continue
        return {"id": comment["id"], "url": comment["html_url"], "placed": placed}
    raise PostError(refusal)


def reply(repo, number, comment_id, body, env=None):
    """Replies in the review thread that starts with comment_id. Returns {"id", "url", "placed"}."""
    env = env or review_config.gh_env(review_config.account_for(repo))
    result = subprocess.run(["gh", "api", f"repos/{repo}/pulls/{number}/comments/{comment_id}/replies", "-X", "POST",
                             "--input", "-"], input=json.dumps({"body": body}), capture_output=True, text=True,
                            env=env, timeout=60)
    if result.returncode != 0:
        raise PostError((result.stderr or result.stdout).strip())
    comment = json.loads(result.stdout)
    return {"id": comment["id"], "url": comment["html_url"], "placed": "reply"}


def main():
    args = sys.argv[1:]
    if len(args) not in (5, 6) or not re.fullmatch(r"[^/\s]+/[^/\s]+", args[0]) or not args[1].isdigit() \
            or not re.fullmatch(r"[0-9a-f]{7,40}", args[2]) or not all(a.isdigit() for a in args[4:]):
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    body = sys.stdin.read().strip()
    if not body:
        print("The comment is empty.", file=sys.stderr)
        return 2
    try:
        result = post(args[0], args[1], args[2], args[3], int(args[4]), int(args[5]) if len(args) == 6 else None, body)
    except (PostError, review_config.UnknownRepoError) as error:
        print(f"Not posted: {error}", file=sys.stderr)
        return 1
    json.dump(result, sys.stdout)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
