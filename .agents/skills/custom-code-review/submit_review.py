#!/usr/bin/env python3
"""Submit my GitHub review on a PR, as the account that owns the repo.

Usage: submit_review.py <owner/repo> <number> <APPROVE|REQUEST_CHANGES|COMMENT> <commit>  < body

The body comes on stdin, verbatim (it may be empty for APPROVE). The review is submitted
only if the PR head still equals <commit>, the commit the review page covers.
Prints the review URL on success. Exit codes: 0 submitted, 2 bad arguments,
3 head moved (nothing submitted), 1 GitHub refused or another error.

It is one standalone command so a single permission rule can allow it: the review page's
Approve / Request changes / Comment buttons reach the session as artifact comments, and
auto mode blocks a bare `gh pr review` triggered that way.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import review_config  # noqa: E402

FLAGS = {"APPROVE": "--approve", "REQUEST_CHANGES": "--request-changes", "COMMENT": "--comment"}


def gh(args, env, stdin=None):
    result = subprocess.run(["gh", *args], input=stdin, capture_output=True, text=True, env=env)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip())
    return result.stdout


def main():
    if len(sys.argv) != 5 or sys.argv[3] not in FLAGS or not re.fullmatch(r"[^/\s]+/[^/\s]+", sys.argv[1]) \
            or not sys.argv[2].isdigit() or not re.fullmatch(r"[0-9a-f]{7,40}", sys.argv[4]):
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    repo, number, event, commit = sys.argv[1:]
    body = sys.stdin.read().strip()
    if event != "APPROVE" and not body:
        print("GitHub needs a body for request changes and comment reviews.", file=sys.stderr)
        return 2
    try:
        account = review_config.account_for(repo)
    except review_config.UnknownRepoError as error:
        print(error, file=sys.stderr)
        return 2
    env = review_config.gh_env(account)
    try:
        head = gh(["pr", "view", number, "-R", repo, "--json", "headRefOid", "-q", ".headRefOid"], env).strip()
        if not head.startswith(commit):
            print(f"the PR has a new commit ({head[:7]}) since this review ({commit[:7]}). Update the review, or submit on GitHub",
                  file=sys.stderr)
            return 3
        gh(["pr", "review", number, "-R", repo, FLAGS[event], "--body-file", "-"], env, stdin=body)
        reviews = json.loads(gh(["api", f"repos/{repo}/pulls/{number}/reviews", "--paginate", "--slurp"], env))
        mine = [r for page in reviews for r in page if (r.get("user") or {}).get("login") == account["github"]]
    except RuntimeError as error:
        print(f"GitHub refused the review: {error}", file=sys.stderr)
        return 1
    print(mine[-1]["html_url"] if mine else f"https://github.com/{repo}/pull/{number}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
