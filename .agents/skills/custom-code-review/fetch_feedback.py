#!/usr/bin/env python3
"""Print a PR's metadata and every review comment on it as JSON, grouped by source.

Usage: fetch_feedback.py <pr-number-or-url> [--repo owner/name]
Sources: "bugbot" (logins in bugbot_logins), "bot" (other bots), "human".
Logins in noise_logins (CI and linkback bots) are dropped. Both lists, the ticket id pattern
and the GitHub login to use come from the repo's account in the pr-review config.json
(see review_config.py).
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import review_config  # noqa: E402

ACCOUNT = {"bugbot_logins": [], "noise_logins": [], "ticket": {"system": "none"}}
GH_ENV = None

QUERY = """
query($owner:String!, $repo:String!, $n:Int!) {
  repository(owner:$owner, name:$repo) {
    pullRequest(number:$n) {
      number title url body headRefName baseRefName headRefOid additions deletions changedFiles
      author { login }
      files(first:100) { nodes { path additions deletions } }
      reviewThreads(first:100) {
        nodes {
          isResolved isOutdated path line originalLine
          comments(first:30) { nodes { author { login } body url createdAt } }
        }
      }
      reviews(first:100) { nodes { author { login } state body url submittedAt } }
      comments(first:100) { nodes { author { login } body url createdAt } }
    }
  }
}
"""


def gh(*args):
    result = subprocess.run(["gh", *args], capture_output=True, text=True, env=GH_ENV)
    if result.returncode != 0:
        sys.exit(f"gh failed: {result.stderr.strip()}")
    return result.stdout


def ticket_id(title):
    if ACCOUNT["ticket"]["system"] == "none":
        return None
    match = re.search(ACCOUNT["ticket"]["pattern"], title)
    return match.group(1) if match else None


def source_of(login):
    if login in ACCOUNT["bugbot_logins"]:
        return "bugbot"
    if login.endswith("[bot]") or login in ACCOUNT["noise_logins"]:
        return "bot"
    return "human"


def clean(body):
    body = re.sub(r"<!--.*?-->", "", body or "", flags=re.S)
    return body.strip()


def resolve(target, repo):
    match = re.match(r"https://github\.com/([^/]+/[^/]+)/pull/(\d+)", target)
    if match:
        return match.group(1), int(match.group(2))
    if target.isdigit():
        return repo or gh("repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner").strip(), int(target)
    sys.exit(f"not a PR number or URL: {target}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("pr")
    parser.add_argument("--repo")
    args = parser.parse_args()
    repo, number = resolve(args.pr, args.repo)
    global ACCOUNT, GH_ENV
    try:
        ACCOUNT = review_config.account_for(repo)
    except review_config.UnknownRepoError as error:
        sys.exit(str(error))
    GH_ENV = review_config.gh_env(ACCOUNT)
    owner, name = repo.split("/")
    pr = json.loads(gh("api", "graphql", "-f", f"query={QUERY}", "-F", f"owner={owner}", "-F", f"repo={name}",
                       "-F", f"n={number}"))["data"]["repository"]["pullRequest"]

    threads = []
    for thread in pr["reviewThreads"]["nodes"]:
        comments = thread["comments"]["nodes"]
        if not comments:
            continue
        opener = comments[0]["author"]["login"] if comments[0]["author"] else "ghost"
        threads.append({
            "source": source_of(opener),
            "author": opener,
            "path": thread["path"],
            "line": thread["line"] or thread["originalLine"],
            "resolved": thread["isResolved"],
            "outdated": thread["isOutdated"],
            "url": comments[0]["url"],
            "comments": [{"author": c["author"]["login"] if c["author"] else "ghost", "body": clean(c["body"])}
                         for c in comments],
        })

    general = []
    for kind, items in (("review", pr["reviews"]["nodes"]), ("comment", pr["comments"]["nodes"])):
        for item in items:
            login = item["author"]["login"] if item["author"] else "ghost"
            body = clean(item["body"])
            if login in ACCOUNT["noise_logins"] or not body:
                continue
            general.append({"kind": kind, "source": source_of(login), "author": login,
                            "state": item.get("state"), "url": item["url"], "body": body})

    json.dump({
        "repo": repo,
        "number": pr["number"],
        "title": pr["title"],
        "url": pr["url"],
        "author": pr["author"]["login"],
        "head": pr["headRefName"],
        "base": pr["baseRefName"],
        "head_sha": pr["headRefOid"],
        "size": {"additions": pr["additions"], "deletions": pr["deletions"], "files": pr["changedFiles"]},
        "ticket": ticket_id(pr["title"]),
        "ticket_system": ACCOUNT["ticket"]["system"],
        "account": ACCOUNT["name"],
        "description": clean(pr["body"]),
        "files": pr["files"]["nodes"],
        "threads": threads,
        "general": general,
    }, sys.stdout, indent=1)


if __name__ == "__main__":
    main()
