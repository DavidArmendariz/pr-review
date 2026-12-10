#!/usr/bin/env python3
"""Local PR review inbox for one or more GitHub accounts.

Run: python3 server.py   then open http://127.0.0.1:8765
Settings: config.json next to this file (accounts, their GitHub logins, Claude Code configs and
repo checkouts), shared with the /custom-code-review skill in .claude/skills/; see config.example.json.
Env: PR_REVIEW_PORT (8765), PR_REVIEW_CONFIG (settings path).
Needs: gh (logged in to every account's GitHub login) and claude on PATH.

Per account: PRs waiting on your review, reviewed PRs still open ("Following"), and your own
PRs with what needs you. Review pages come from reviews/index.json, which the skill writes;
Generate / Update review start the skill with `claude --bg` under that account's Claude config,
inside the repo checkout. "Done" marks and running generations live in state/.
"""

import datetime
import json
import os
import re
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / ".claude" / "skills" / "custom-code-review"))
import review_config  # noqa: E402

PORT = int(os.environ.get("PR_REVIEW_PORT", "8765"))
STATE_DIR = HERE / "state"
STATE_DIR.mkdir(exist_ok=True)
DONE_FILE = STATE_DIR / "done.json"
GEN_FILE = STATE_DIR / "generating.json"
REVIEWS_INDEX = review_config.REVIEWS_DIR / "index.json"
DONE_LOCK = threading.Lock()
GEN_LOCK = threading.Lock()
GEN_STALE_AFTER = datetime.timedelta(hours=2)
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
BG_ID_RE = re.compile(r"backgrounded · ([0-9a-f]+)")

SEARCH_FIELDS = "number,title,repository,author,url,updatedAt,createdAt,isDraft"
VIEW_FIELDS = "headRefOid,additions,deletions,changedFiles,reviewDecision,statusCheckRollup,latestReviews"
FAILED = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}
PENDING = {"PENDING", "IN_PROGRESS", "QUEUED", "EXPECTED", "WAITING", "REQUESTED"}

THREADS_QUERY = """
query($owner:String!, $repo:String!, $n:Int!) {
  repository(owner:$owner, name:$repo) {
    pullRequest(number:$n) {
      reviewThreads(first:100) { nodes { isResolved comments(first:1) { nodes { author { login } } } last: comments(last:1) { nodes { author { login } } } } }
    }
  }
}
"""


class Account:
    """One configured account: its settings plus a gh environment logged in as its GitHub login."""

    def __init__(self, raw, settings):
        self.raw = raw
        self.name = raw["name"]
        self.login = raw["github"]
        self.repos = {repo: review_config.expand(path) for repo, path in raw.get("repos", {}).items()}
        self.owners = set(raw.get("owners", []))
        self.bugbot = set(raw.get("bugbot_logins", settings["bugbot_logins"]))
        self.noise = set(raw.get("noise_logins", settings["noise_logins"]))
        self.claude_config_dir = review_config.expand(raw["claude_config_dir"])
        self.env = review_config.gh_env(raw)

    def owns(self, repo):
        return repo in self.repos or repo.split("/")[0] in self.owners

    def run(self, args, timeout=60):
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=self.env)
        if result.returncode != 0:
            raise RuntimeError(f"{args[0]} failed for {self.name}: {result.stderr.strip() or result.stdout.strip()}")
        return result.stdout

    def gh_json(self, args):
        return json.loads(self.run(["gh", *args]))

    def search(self, query):
        return self.gh_json(["search", "prs", query, "--state=open", "--json", SEARCH_FIELDS, "--limit", "100"])


def accounts():
    settings = review_config.load()
    return [Account(raw, settings) for raw in settings["accounts"]]


def account_for(repo):
    return next((account for account in accounts() if account.owns(repo)), None)


def read_json(path):
    try:
        return json.loads(path.read_text()) if path.exists() else {}
    except json.JSONDecodeError:
        return {}


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def review_entry(reviews, key):
    """Index entries are {"url", "commit", "account"}; older ones were a bare URL string."""
    entry = reviews.get(key)
    if isinstance(entry, str):
        return {"url": entry}
    return entry or {}


def checked_since(reviews, key, started):
    """The skill stamps checked_at (UTC ISO) at the end of every run, even one with no new commits."""
    checked = review_entry(reviews, key).get("checked_at")
    try:
        checked_at = datetime.datetime.fromisoformat(checked) if checked else None
    except ValueError:
        return False
    if checked_at and checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=datetime.timezone.utc)
    return checked_at is not None and checked_at >= started


def generating_state(reviews):
    """Finished once the skill stamps checked_at after the start, the index points at a page for a
    newer commit, or a first page appears; else times out."""
    def still_running(key, entry):
        started = datetime.datetime.fromisoformat(entry["started"])
        too_old = now_utc() - started > GEN_STALE_AFTER
        first_page_written = not entry["had_review"] and key in reviews
        current = review_entry(reviews, key).get("commit")
        commit_moved = entry.get("from_commit") is not None and current not in (None, entry["from_commit"])
        return not too_old and not first_page_written and not commit_moved and not checked_since(reviews, key, started)

    with GEN_LOCK:
        current = read_json(GEN_FILE)
        live = {key: entry for key, entry in current.items() if still_running(key, entry)}
        if live != current:
            GEN_FILE.write_text(json.dumps(live, indent=1))
        return live


def ci_status(rollup):
    states = {(check.get("conclusion") or check.get("state") or check.get("status") or "").upper() for check in rollup}
    if states & FAILED:
        return "failing"
    if states & PENDING:
        return "running"
    return "passing" if rollup else "none"


def commits_since(account, repo, reviewed, head):
    if not reviewed or reviewed == head:
        return 0
    try:
        return int(account.run(["gh", "api", f"repos/{repo}/compare/{reviewed}...{head}", "--jq", ".ahead_by"]).strip())
    except (RuntimeError, ValueError):
        return None


def start_review(key, repo, number, mode):
    account = account_for(repo)
    if not account:
        raise RuntimeError(f"{repo} isn't in any account in config.json")
    path = account.repos.get(repo)
    if not path or not Path(path).is_dir():
        raise RuntimeError(f"no local checkout configured for {repo} in the {account.name} account's repos")
    label = {"update": "Update review", "requests": "Page requests"}.get(mode, "Review")
    # The inbox already asked before a rebuild, so the skill must not ask again in a background session.
    mode_args = "rebuild confirmed" if mode == "rebuild" else mode
    env = dict(os.environ)
    # Setting CLAUDE_CONFIG_DIR to the default ~/.claude makes claude read ~/.claude/.claude.json,
    # which lacks the workspace trust that ~/.claude.json holds, so leave it unset for the default.
    if Path(account.claude_config_dir).resolve() == (Path.home() / ".claude").resolve():
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = account.claude_config_dir
    result = subprocess.run(
        ["claude", "--bg", "-n", f"{label} #{number}", f"/custom-code-review {mode_args} https://github.com/{repo}/pull/{number}"],
        capture_output=True, text=True, timeout=60, cwd=path, env=env,
    )
    match = BG_ID_RE.search(result.stdout)
    if not match:
        raise RuntimeError(f"claude did not start ({account.name}): {(result.stdout + result.stderr).strip()[:300]}")
    with GEN_LOCK:
        state = read_json(GEN_FILE)
        reviews = read_json(REVIEWS_INDEX)
        state[key] = {"id": match.group(1), "started": now_utc().isoformat(timespec="seconds"), "mode": mode,
                      "account": account.name, "had_review": key in reviews,
                      "from_commit": review_entry(reviews, key).get("commit")}
        GEN_FILE.write_text(json.dumps(state, indent=1))
    return match.group(1)


def followed_pr(account, key):
    """An open PR I already have a review page for, kept after GitHub clears the review request."""
    repo, _, number = key.partition("#")
    if not REPO_RE.match(repo) or not number.isdigit():
        return None
    view = account.gh_json(["pr", "view", number, "-R", repo, "--json", "number,title,url,author,createdAt,updatedAt,isDraft,state"])
    if view.pop("state") != "OPEN":
        return None
    return {**view, "repository": {"name": repo.split("/")[1], "nameWithOwner": repo}, "reason": "following"}


def pr_details(account, pr, done, reviews, generating):
    repo = pr["repository"]["nameWithOwner"]
    key = f"{repo}#{pr['number']}"
    view = account.gh_json(["pr", "view", str(pr["number"]), "-R", repo, "--json", VIEW_FIELDS])
    latest = [r for r in view["latestReviews"] if not r["author"].get("login", "").endswith("[bot]")]
    entry = review_entry(reviews, key)
    return {
        **pr,
        "repo": repo,
        "key": key,
        "sha": view["headRefOid"],
        "additions": view["additions"],
        "deletions": view["deletions"],
        "changedFiles": view["changedFiles"],
        "reviewDecision": view["reviewDecision"],
        "ci": ci_status(view["statusCheckRollup"]),
        "approvals": sum(r["state"] == "APPROVED" for r in latest if r["author"].get("login") != account.login),
        "changesRequested": sum(r["state"] == "CHANGES_REQUESTED" for r in latest),
        "youReviewed": any(r["author"].get("login") == account.login for r in latest),
        "done": done.get(key) == view["headRefOid"],
        "reviewUrl": entry.get("url"),
        "reviewedCommit": entry.get("commit"),
        "commitsSinceReview": commits_since(account, repo, entry.get("commit"), view["headRefOid"]),
        "generating": generating.get(key),
        "canGenerate": repo in account.repos,
    }


def list_reviewing(account, done, reviews, generating):
    with ThreadPoolExecutor(max_workers=3) as pool:
        direct, requested, assigned = pool.map(
            account.search, ["user-review-requested:@me", "review-requested:@me", "assignee:@me"]
        )
    keyed = lambda prs: {(p["repository"]["nameWithOwner"], p["number"]): p for p in prs}
    direct, requested, assigned = keyed(direct), keyed(requested), keyed(assigned)
    merged = {}
    for key, pr in {**requested, **assigned}.items():
        if pr["author"]["login"] == account.login:
            continue
        reason = "you" if key in direct else "assigned" if key in assigned else "team"
        merged[key] = {**pr, "reason": reason}
    listed = {f"{repo}#{number}" for repo, number in merged}
    followed_keys = [k for k in reviews if k not in listed and "#" in k and account.owns(k.partition("#")[0])]
    with ThreadPoolExecutor(max_workers=4) as pool:
        for pr in pool.map(lambda k: followed_pr(account, k), followed_keys):
            if pr:
                merged[(pr["repository"]["nameWithOwner"], pr["number"])] = pr
    with ThreadPoolExecutor(max_workers=8) as pool:
        prs = list(pool.map(lambda pr: pr_details(account, pr, done, reviews, generating), merged.values()))
    return sorted(prs, key=lambda p: p["createdAt"])


def unresolved_threads(account, repo, number):
    owner, name = repo.split("/")
    data = json.loads(account.run(["gh", "api", "graphql", "-f", f"query={THREADS_QUERY}", "-F", f"owner={owner}",
                                   "-F", f"repo={name}", "-F", f"n={number}"]))
    counts = {"bugbot": 0, "bots": 0, "people": 0, "answered": 0}
    for thread in data["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]:
        first = thread["comments"]["nodes"]
        if thread["isResolved"] or not first:
            continue
        login = (first[0]["author"] or {}).get("login", "")
        last = thread["last"]["nodes"]
        if last and (last[0]["author"] or {}).get("login") == account.login:
            counts["answered"] += 1
        elif login in account.bugbot:
            counts["bugbot"] += 1
        elif login.endswith("[bot]") or login in account.noise:
            counts["bots"] += 1
        elif login != account.login:
            counts["people"] += 1
    return counts


def my_pr_details(account, pr):
    repo = pr["repository"]["nameWithOwner"]
    view = account.gh_json(["pr", "view", str(pr["number"]), "-R", repo, "--json",
                            "headRefOid,reviewDecision,statusCheckRollup,latestReviews,mergeable,additions,deletions,changedFiles"])
    reviews = [r for r in view["latestReviews"] if (r["author"] or {}).get("login") not in (account.login, None)
               and not r["author"]["login"].endswith("[bot]")]
    threads = unresolved_threads(account, repo, pr["number"])
    ci = ci_status(view["statusCheckRollup"])
    changes_requested = [r["author"]["login"] for r in reviews if r["state"] == "CHANGES_REQUESTED"]
    attention = []
    if ci == "failing":
        attention.append("CI failing")
    if changes_requested:
        attention.append("changes requested")
    if view["mergeable"] == "CONFLICTING":
        attention.append("merge conflict")
    if threads["bugbot"]:
        attention.append(f"{threads['bugbot']} BugBot")
    if threads["people"]:
        attention.append(f"{threads['people']} from people")
    return {
        **pr,
        "repo": repo,
        "key": f"{repo}#{pr['number']}",
        "additions": view["additions"],
        "deletions": view["deletions"],
        "changedFiles": view["changedFiles"],
        "ci": ci,
        "approvals": sum(r["state"] == "APPROVED" for r in reviews),
        "changesRequestedBy": changes_requested,
        "conflict": view["mergeable"] == "CONFLICTING",
        "threads": threads,
        "attention": attention,
    }


def list_mine(account):
    with ThreadPoolExecutor(max_workers=8) as pool:
        prs = list(pool.map(lambda pr: my_pr_details(account, pr), account.search("author:@me")))
    prs.sort(key=lambda p: p["updatedAt"], reverse=True)
    prs.sort(key=lambda p: (not p["attention"], p["isDraft"]))
    return prs


def account_view(account, done, reviews, generating):
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            reviewing = pool.submit(list_reviewing, account, done, reviews, generating)
            mine = pool.submit(list_mine, account)
            return {"name": account.name, "login": account.login, "prs": reviewing.result(), "mine": mine.result()}
    except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
        return {"name": account.name, "login": account.login, "prs": [], "mine": [], "error": str(error)}


def inbox():
    with DONE_LOCK:
        done = read_json(DONE_FILE)
    reviews = read_json(REVIEWS_INDEX)
    generating = generating_state(reviews)
    configured = accounts()
    with ThreadPoolExecutor(max_workers=max(1, len(configured))) as pool:
        views = list(pool.map(lambda a: account_view(a, done, reviews, generating), configured))
    open_keys = {pr["key"] for view in views for pr in view["prs"]}
    with DONE_LOCK:
        current = read_json(DONE_FILE)
        pruned = {k: v for k, v in current.items() if k in open_keys}
        if pruned != current and not any(view.get("error") for view in views):
            DONE_FILE.write_text(json.dumps(pruned, indent=1))
    return {"accounts": views}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"[pr-review] {self.command} {self.path} -> {args[1] if len(args) > 1 else ''}")

    def send(self, status, body, content_type="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            return self.send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/prs":
            return self.send(200, inbox())
        self.send(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        # Custom header forces a CORS preflight, so other sites can't write here or start sessions.
        if path not in ("/api/done", "/api/generate") or self.headers.get("X-PR-Review") != "1":
            return self.send(404, {"error": "not found"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        except json.JSONDecodeError:
            return self.send(400, {"error": "bad json"})
        repo, _, number = str(body.get("key", "")).partition("#")
        if path == "/api/generate":
            return self.generate(body.get("key", ""), repo, number, body.get("mode"))
        sha = body.get("sha")
        if not REPO_RE.match(repo) or not number.isdigit() or (sha is not None and not SHA_RE.match(sha)):
            return self.send(400, {"error": "bad key or sha"})
        with DONE_LOCK:
            done = read_json(DONE_FILE)
            if sha:
                done[body["key"]] = sha
            else:
                done.pop(body["key"], None)
            DONE_FILE.write_text(json.dumps(done, indent=1))
        self.send(200, {"ok": True})

    def generate(self, key, repo, number, mode):
        if not REPO_RE.match(repo) or not number.isdigit() or mode not in ("update", "rebuild", "requests"):
            return self.send(400, {"error": "bad key or mode"})
        if key in generating_state(read_json(REVIEWS_INDEX)):
            return self.send(409, {"error": "a review is already being generated for this PR"})
        try:
            session = start_review(key, repo, number, mode)
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            return self.send(502, {"error": str(error)})
        self.send(200, {"session": session})


if __name__ == "__main__":
    print(f"PR review inbox on http://127.0.0.1:{PORT} (settings: {review_config.config_path()})")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
