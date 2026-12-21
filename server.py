#!/usr/bin/env python3
"""Local PR review inbox for one or more GitHub accounts.

Run: python3 server.py   then open http://127.0.0.1:8765
Settings: config.json next to this file (accounts, their GitHub logins, Claude Code configs and
repo checkouts), shared with the /custom-code-review skill in .agents/skills/; see config.example.json.
Env: PR_REVIEW_PORT (8765), PR_REVIEW_CONFIG (settings path).
Needs: gh (logged in to every account's GitHub login) and claude on PATH.

Per account: PRs waiting on your review, reviewed PRs still open ("Following"), and your own
PRs with what needs you. Review pages come from reviews/index.json, which the skill writes;
Generate / Update review start the skill with `claude --bg` under that account's Claude config,
inside the repo checkout. "Done" marks and running generations live in state/.

With "Generate reviews automatically" on in Settings, AutoGenerate checks GitHub every few minutes,
starts the default reviewer on PRs that newly ask for your review by name, and updates a review
when its PR gets new commits.

Review pages open from here (/review/<repo-name>-<n>), and their buttons are answered here:
see review_page.py.
"""

import datetime
import html
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / ".agents" / "skills" / "custom-code-review"))
import page_db  # noqa: E402
import review_config  # noqa: E402
import review_page  # noqa: E402
import reviewers  # noqa: E402
import chat  # noqa: E402

PORT = int(os.environ.get("PR_REVIEW_PORT", "8765"))
STATE_DIR = HERE / "state"
STATE_DIR.mkdir(exist_ok=True)
DONE_FILE = STATE_DIR / "done.json"
GEN_FILE = STATE_DIR / "generating.json"
AUTO_FILE = STATE_DIR / "auto.json"
EXPLAIN_FILE = STATE_DIR / "explaining.json"
DIRECTORY_FILE = STATE_DIR / "people-directory.json"
DIRECTORY_SECONDS = 24 * 3600
DIRECTORY_QUERY = """
query($org:String!, $endCursor:String) {
  organization(login:$org) { %s(first:100, after:$endCursor) { pageInfo { hasNextPage endCursor } nodes { %s name } } }
}
"""
AUTO_MAX_RUNNING = 2
AUTO_OFF_RECHECK_SECONDS = 60
REVIEWS_INDEX = review_config.REVIEWS_DIR / "index.json"
DONE_LOCK = threading.Lock()
GEN_LOCK = threading.Lock()
GEN_STALE_AFTER = datetime.timedelta(hours=2)
# Recent runs took 2 to 10 minutes; past this the page asks me to check the run's log and decide.
SLOW_AFTER = datetime.timedelta(minutes=30)
EXPLAINER_MARKER = "<!-- pr-explainer:start -->"
EXPLAINER_SKILL = Path(".claude/skills/pr-explainer/SKILL.md")
EXPLAIN_LOCK = threading.Lock()
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
MODES = {"update": "Update review", "rebuild": "Review", "requests": "Go deeper", "opinion": "Second opinion",
         "demo": "Demo video"}
VIDEO_CHUNK = 1 << 20
STYLE_MAX_CHARS = 20000
GH_CACHE = {}
GH_CACHE_LOCK = threading.Lock()
GH_CACHE_SECONDS = 30 * 60
PAGE_API_RE = re.compile(r"^/api/page/([A-Za-z0-9_.-]+)/(db|set|delete|message|ask|chat-clear|reply)$")
PAGE_COLLECTIONS = ("requests", "threads", "ignored")
DOC_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")

SEARCH_FIELDS = "number,title,repository,author,url,updatedAt,createdAt,isDraft"
VIEW_FIELDS = "headRefOid,headRefName,baseRefName,additions,deletions,changedFiles,reviewDecision,statusCheckRollup,latestReviews,reviewRequests"
# A cancelled run was superseded or stopped (e.g. a workflow concurrency group), not broken.
FAILED = {"FAILURE", "ERROR", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}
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
        self.noise_text = [re.compile(pattern) for pattern in raw.get("noise_patterns", settings.get("noise_patterns", []))]
        self.claude_config_dir = review_config.expand(raw["claude_config_dir"])
        self.env = review_config.gh_env(raw)

    def is_noise(self, login, text):
        """Bots, CI and linkback accounts, and comments whose text matches a noise pattern (deploy notices)."""
        return (not login or login.endswith("[bot]") or login in self.bugbot or login in self.noise
                or any(pattern.search(text) for pattern in self.noise_text))

    def owns(self, repo):
        return repo in self.repos or repo.split("/")[0] in self.owners

    def run(self, args, timeout=60, cached=True):
        """Runs a read-only gh call, reusing its answer until Refresh or GH_CACHE_SECONDS pass."""
        key = (self.name, tuple(args))
        with GH_CACHE_LOCK:
            hit = GH_CACHE.get(key)
        if cached and hit and time.monotonic() - hit[0] < GH_CACHE_SECONDS:
            return hit[1]
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=self.env)
        if result.returncode != 0:
            raise RuntimeError(f"{args[0]} failed for {self.name}: {result.stderr.strip() or result.stdout.strip()}")
        with GH_CACHE_LOCK:
            GH_CACHE[key] = (time.monotonic(), result.stdout)
        return result.stdout

    def gh_json(self, args):
        return json.loads(self.run(["gh", *args]))

    def pr_view(self, number, repo, fields):
        """A PR's view; while its CI runs the answer isn't kept, so the next poll sees the checks finish."""
        args = ["gh", "pr", "view", str(number), "-R", repo, "--json", fields]
        view = json.loads(self.run(args))
        if ci_status(view["statusCheckRollup"]) == "running":
            with GH_CACHE_LOCK:
                GH_CACHE.pop((self.name, tuple(args)), None)
        return view

    def search(self, query, cached=True):
        args = ["gh", "search", "prs", query, "--state=open", "--json", SEARCH_FIELDS, "--limit", "100"]
        return json.loads(self.run(args, cached=cached))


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
        if entry.get("pid") and not reviewers.alive(entry["pid"]):
            return False
        return not too_old and not first_page_written and not commit_moved and not checked_since(reviews, key, started)

    with GEN_LOCK:
        current = read_json(GEN_FILE)
        live = {key: entry for key, entry in current.items() if still_running(key, entry)}
        if live != current:
            GEN_FILE.write_text(json.dumps(live, indent=1))
        return live


def stop_run(entry):
    """Ends a run: `claude stop` for a background session, SIGTERM for a Grok or Codex process."""
    if entry.get("engine") == "claude":
        account = next((a for a in accounts() if a.name == entry.get("account")), None)
        subprocess.run(["claude", "stop", entry["id"]], env=claude_env(account, os.environ),
                       capture_output=True, text=True, timeout=30, check=True)
    elif entry.get("pid") and reviewers.alive(entry["pid"]):
        os.kill(entry["pid"], signal.SIGTERM)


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


def my_review(key):
    """The user's latest approve / request-changes review on a PR, straight from GitHub, or None."""
    repo, _, number = key.partition("#")
    account = account_for(repo)
    if not account or not REPO_RE.match(repo) or not number.isdigit():
        return None
    return decisive_review(account, repo, number, cached=False)


def decisive_review(account, repo, number, cached=True):
    data = json.loads(account.run(["gh", "api", f"repos/{repo}/pulls/{number}/reviews?per_page=100"], cached=cached))
    decisive = [r for r in data if (r.get("user") or {}).get("login", "").lower() == account.login.lower()
                and r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")]
    if not decisive:
        return None
    last = decisive[-1]
    return {"state": last["state"], "commit": last.get("commit_id"), "at": last.get("submitted_at"),
            "url": last.get("html_url")}


def claude_env(account, base):
    env = dict(base)
    # Setting CLAUDE_CONFIG_DIR to the default ~/.claude makes claude read ~/.claude/.claude.json,
    # which lacks the workspace trust that ~/.claude.json holds, so leave it unset for the default.
    if Path(account.claude_config_dir).resolve() == (Path.home() / ".claude").resolve():
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = account.claude_config_dir
    return env


def start_review(key, repo, number, mode, reviewer=None):
    reviewer = reviewer or reviewers.load_settings()["default"]
    account = account_for(repo)
    if not account:
        raise RuntimeError(f"{repo} isn't in any account in config.json")
    path = account.repos.get(repo)
    if not path or not Path(path).is_dir():
        raise RuntimeError(f"no local checkout configured for {repo} in the {account.name} account's repos")
    label = f"{MODES.get(mode, 'Review')} #{number}"
    # The inbox already asked before a rebuild, so the skill must not ask again in a background session.
    mode_args = "rebuild confirmed" if mode == "rebuild" else mode
    env = claude_env(account, os.environ)
    try:
        run = reviewers.launch(reviewer, mode_args, f"https://github.com/{repo}/pull/{number}", label, path, env)
    except reviewers.ReviewerError as error:
        raise RuntimeError(f"{error} ({account.name})") from error
    with GEN_LOCK:
        state = read_json(GEN_FILE)
        reviews = read_json(REVIEWS_INDEX)
        state[key] = {**run, "label": reviewers.label_for(reviewer), "started": now_utc().isoformat(timespec="seconds"),
                      "mode": mode, "account": account.name, "had_review": key in reviews,
                      "from_commit": review_entry(reviews, key).get("commit")}
        GEN_FILE.write_text(json.dumps(state, indent=1))
    return run["id"]


class AutoGenerate:
    """Starts the default reviewer on PRs that newly ask for my review by name, and updates a review
    page when its PR gets new commits, without a press.

    New reviews: direct requests on non-draft PRs in a repo with a local checkout, with activity since
    the switch was turned on. Updates: those requests and the Following PRs whose page is for an
    older commit. Each head commit is tried once (state/auto.json),
    so a run that failed isn't started again every check, and at most AUTO_MAX_RUNNING reviews run
    at a time: the rest wait for a later check. Like Generate, it posts nothing to GitHub."""

    def __init__(self):
        self.wake = threading.Event()

    def start(self):
        threading.Thread(target=self.loop, daemon=True).start()

    def settings_changed(self):
        self.wake.set()

    def loop(self):
        while True:
            settings = reviewers.load_settings()
            if settings["auto_generate"]:
                try:
                    self.check(settings)
                except Exception:  # noqa: BLE001 - one bad check must not end the loop for good
                    traceback.print_exc()
                wait = settings["auto_interval_minutes"] * 60
            else:
                wait = AUTO_OFF_RECHECK_SECONDS
            self.wake.wait(wait)
            self.wake.clear()

    def check(self, settings):
        with DONE_LOCK:
            done = read_json(DONE_FILE)
        tried = read_json(AUTO_FILE)
        reviews = read_json(REVIEWS_INDEX)
        seen_keys, complete = set(), True
        for account in accounts():
            try:
                requested = account.search("user-review-requested:@me", cached=False)
            except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
                print(f"[pr-review] auto: couldn't list {account.name}'s review requests: {error}")
                complete = False
                continue
            for pr in requested:
                key = f"{pr['repository']['nameWithOwner']}#{pr['number']}"
                seen_keys.add(key)
                if self.wanted(account, pr, settings.get("auto_since")):
                    self.consider(account, pr, key, done, tried, reviews)
            for key in reviews:
                if key in seen_keys or review_entry(reviews, key).get("account") != account.name:
                    continue
                pr = followed_pr(account, key)
                if pr:
                    seen_keys.add(key)
                    if self.wanted(account, pr, settings.get("auto_since")):
                        self.consider(account, pr, key, done, tried, reviews)
        if complete:
            tried = {key: sha for key, sha in tried.items() if key in seen_keys}
        if tried != read_json(AUTO_FILE):
            AUTO_FILE.write_text(json.dumps(tried, indent=1))

    def wanted(self, account, pr, since):
        repo = pr["repository"]["nameWithOwner"]
        if pr["isDraft"] or pr["author"]["login"] == account.login or repo not in account.repos:
            return False
        if since and datetime.datetime.fromisoformat(pr["updatedAt"]) < datetime.datetime.fromisoformat(since):
            return False
        return True

    def consider(self, account, pr, key, done, tried, reviews):
        repo, number = pr["repository"]["nameWithOwner"], str(pr["number"])
        running = generating_state(read_json(REVIEWS_INDEX))
        if key in running or len(running) >= AUTO_MAX_RUNNING:
            return
        try:
            head = account.run(["gh", "pr", "view", number, "-R", repo, "--json", "headRefOid", "--jq", ".headRefOid"],
                               cached=False).strip()
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            print(f"[pr-review] auto: couldn't read {key}: {error}")
            return
        reviewed = review_entry(reviews, key).get("commit")
        if head in (tried.get(key), done.get(key), reviewed):
            return
        tried[key] = head
        mode = "update" if key in reviews else "rebuild"
        try:
            run_id = start_review(key, repo, number, mode)
            print(f"[pr-review] auto: started {MODES[mode].lower()} of {key} at {head[:8]} ({run_id})")
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            print(f"[pr-review] auto: couldn't start a review of {key}: {error}")


AUTO = AutoGenerate()


def local_review_url(repo, number):
    name = page_db.name_for(repo, number)
    return f"/review/{name}" if (review_config.REVIEWS_DIR / f"{name}.html").is_file() else None


def start_requests_session(repo, number):
    start_review(f"{repo}#{number}", repo, str(number), "requests")


def session_running(repo, number):
    return f"{repo}#{number}" in generating_state(read_json(REVIEWS_INDEX))


def forget_gh_answers():
    """A review or comment changes who GitHub is waiting on, so the next inbox load must ask again."""
    with GH_CACHE_LOCK:
        GH_CACHE.clear()


BUTTONS = review_page.Buttons(start_requests_session, session_running, forget_gh_answers)
REPLIES_QUERY = """
query($owner:String!, $repo:String!, $n:Int!) {
  repository(owner:$owner, name:$repo) {
    pullRequest(number:$n) {
      reviewThreads(first:100) { nodes { isResolved path root: comments(first:1) { nodes { databaseId } } comments(last:30) { nodes { author { login } createdAt url bodyText } } } }
      comments(last:50) { nodes { author { login } createdAt url bodyText } }
      reviews(last:50) { nodes { author { login } submittedAt url bodyText } }
    }
  }
}
"""
REPLY_EXCERPT_CHARS = 220


def replies_to_me(account, repo, number, mine=False):
    """Unresolved threads where a person wrote after my last comment, newest first. On someone else's PR only
    threads I commented in count; on my own PR (mine=True) a thread someone else started counts too."""
    owner, name = repo.split("/")
    try:
        data = json.loads(account.run(["gh", "api", "graphql", "-f", f"query={REPLIES_QUERY}", "-F", f"owner={owner}",
                                       "-F", f"repo={name}", "-F", f"n={number}"]))
        pull = data["data"]["repository"]["pullRequest"]
        threads = pull["reviewThreads"]["nodes"]
    except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError, KeyError, TypeError) as error:
        print(f"[pr-review] replies for {repo}#{number}: {error}")
        return []
    replies = []
    name = page_db.name_for(repo, number)
    on_page = read_json(review_config.REVIEWS_DIR / f"{name}.threads.json")
    has_page = (review_config.REVIEWS_DIR / f"{name}.html").is_file()
    for thread in threads:
        comments = thread["comments"]["nodes"]
        logins = [(c["author"] or {}).get("login", "") for c in comments]
        started = account.login not in logins
        if thread["isResolved"] or (started and not mine):
            continue
        last_mine = -1 if started else max(i for i, login in enumerate(logins) if login == account.login)
        after = [c for c, login in zip(comments[last_mine + 1:], logins[last_mine + 1:])
                 if not account.is_noise(login, c["bodyText"])]
        if not after:
            continue
        latest = after[-1]
        root = thread["root"]["nodes"]
        box = on_page.get(str(root[0]["databaseId"])) if root and has_page else None
        replies.append({"pageUrl": f"/review/{name}#thread={quote(str(box), safe='')}" if box else None,"who": latest["author"]["login"], "at": latest["createdAt"], "url": latest["url"],
                        "path": thread["path"], "count": len(after), "started": started,
                        "text": " ".join(latest["bodyText"].split())[:REPLY_EXCERPT_CHARS]})
    replies += conversation_notices(account, pull, mine)
    return sorted(replies, key=lambda r: r["at"], reverse=True)


def conversation_notices(account, pull, mine):
    """Top-level PR comments and review summaries a person posted after my last one. On someone else's PR they
    count only once I've written at that level; on my own PR, always."""
    entries = [{"login": (c["author"] or {}).get("login", ""), "at": c["createdAt"], "url": c["url"], "text": c["bodyText"]}
               for c in pull["comments"]["nodes"]]
    entries += [{"login": (r["author"] or {}).get("login", ""), "at": r["submittedAt"], "url": r["url"], "text": r["bodyText"]}
                for r in pull["reviews"]["nodes"] if r["submittedAt"] and r["bodyText"].strip()]
    entries.sort(key=lambda e: e["at"])
    mine_at = [i for i, e in enumerate(entries) if e["login"] == account.login]
    if not mine_at and not mine:
        return []
    after = entries[mine_at[-1] + 1:] if mine_at else entries
    return [{"pageUrl": None, "who": e["login"], "at": e["at"], "url": e["url"], "path": None, "count": 1,
             "started": not mine_at, "conversation": True, "text": " ".join(e["text"].split())[:REPLY_EXCERPT_CHARS]}
            for e in after if not account.is_noise(e["login"], e["text"])]


def stack_mates(key):
    """The other PRs in key's stack in the inbox, bottom to tip."""
    for view in inbox()["accounts"]:
        prs = view["prs"] + view["mine"]
        stack = next((pr["stack"]["id"] for pr in prs if pr["key"] == key and "stack" in pr), None)
        if stack:
            members = sorted((pr for pr in prs if pr.get("stack", {}).get("id") == stack), key=lambda pr: pr["stack"]["position"])
            return [pr["key"] for pr in members if pr["key"] != key]
    return []


CHAT = chat.Chat(account_for, lambda account: claude_env(account, account.env), stack_mates)


def followed_pr(account, key):
    """An open PR I already have a review page for, kept after GitHub clears the review request,
    until I approve it: a dismissed approval or a new request brings it back."""
    repo, _, number = key.partition("#")
    if not REPO_RE.match(repo) or not number.isdigit():
        return None
    view = account.gh_json(["pr", "view", number, "-R", repo, "--json", "number,title,url,author,createdAt,updatedAt,isDraft,state"])
    if view.pop("state") != "OPEN":
        return None
    if (decisive_review(account, repo, number) or {}).get("state") == "APPROVED":
        return None
    return {**view, "repository": {"name": repo.split("/")[1], "nameWithOwner": repo}, "reason": "following"}


def pr_details(account, pr, done, reviews, generating):
    repo = pr["repository"]["nameWithOwner"]
    key = f"{repo}#{pr['number']}"
    view = account.pr_view(pr["number"], repo, VIEW_FIELDS)
    latest = [r for r in view["latestReviews"] if not r["author"].get("login", "").endswith("[bot]")]
    entry = review_entry(reviews, key)
    mine = next((r for r in latest if r["author"].get("login") == account.login), None)
    # gh leaves latestReviews' commit empty, so the approved commit comes from the reviews API.
    approved_at = (decisive_review(account, repo, pr["number"]) or {}).get("commit") if mine and mine["state"] == "APPROVED" else None
    # Still asked for my review after approving an older commit means a new request, not an approval.
    you_approved = bool(approved_at) and (approved_at == view["headRefOid"] or pr["reason"] == "approved")
    return {
        **pr,
        "repo": repo,
        "key": key,
        "sha": view["headRefOid"],
        "head": view["headRefName"],
        "base": view["baseRefName"],
        "additions": view["additions"],
        "deletions": view["deletions"],
        "changedFiles": view["changedFiles"],
        "reviewDecision": view["reviewDecision"],
        "ci": ci_status(view["statusCheckRollup"]),
        "approvals": sum(r["state"] == "APPROVED" for r in latest if r["author"].get("login") != account.login),
        "changesRequested": sum(r["state"] == "CHANGES_REQUESTED" for r in latest),
        "youReviewed": mine is not None,
        "youApproved": you_approved,
        "commitsSinceApproval": commits_since(account, repo, approved_at, view["headRefOid"]) if you_approved else 0,
        "otherReviewers": other_reviewers(account, view, ()),
        "approvedBy": [r["author"]["login"] for r in latest if r["state"] == "APPROVED" and r["author"].get("login") != account.login],
        "changesRequestedBy": [r["author"]["login"] for r in latest if r["state"] == "CHANGES_REQUESTED" and r["author"].get("login") != account.login],
        "done": done.get(key) == view["headRefOid"],
        "reviewUrl": local_review_url(repo, pr["number"]),
        "reviewer": entry.get("reviewer"),
        "opinions": entry.get("opinions", []),
        "reviewedCommit": entry.get("commit"),
        "commitsSinceReview": commits_since(account, repo, entry.get("commit"), view["headRefOid"]),
        "generating": generating.get(key),
        "canGenerate": repo in account.repos,
        "replies": replies_to_me(account, repo, pr["number"]),
    }


def list_reviewing(account, done, reviews, generating):
    with ThreadPoolExecutor(max_workers=4) as pool:
        direct, requested, assigned, reviewed = pool.map(
            account.search, ["user-review-requested:@me", "review-requested:@me", "assignee:@me", "reviewed-by:@me"]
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
    # PRs I approved stay beside a stack-mate that still waits on me; only one from the same repo and author can be.
    owners = {(repo, pr["author"]["login"]) for (repo, _), pr in merged.items()}
    for key, pr in keyed(reviewed).items():
        if key not in merged and (key[0], pr["author"]["login"]) in owners:
            merged[key] = {**pr, "reason": "approved"}
    with ThreadPoolExecutor(max_workers=8) as pool:
        prs = list(pool.map(lambda pr: pr_details(account, pr, done, reviews, generating), merged.values()))
    return keep_approved_in_stacks(prs)


def keep_approved_in_stacks(prs):
    """Drops PRs I approved, except beside a PR in the same stack that still waits on me, or until the next
    GitHub update when I approved here (the whole stack stays with it, so it leaves together)."""
    for pr in prs:
        pr["justApproved"] = BUTTONS.approved_since_update(pr["key"], pr["sha"])
        pr["youApproved"] = pr["youApproved"] or pr["justApproved"]
        pr["keep"] = not pr["youApproved"] or pr["justApproved"]
    prs = [p for p in prs if p["youApproved"] or p["reason"] != "approved"]
    grouped = group_stacks(sorted(prs, key=lambda p: p["createdAt"]))
    stacks = {}
    for pr in grouped:
        if "stack" in pr:
            stacks.setdefault(pr["stack"]["id"], []).append(pr)
    for members in stacks.values():
        anchors = [m for m in members if not m["youApproved"]] or [m for m in members if m["justApproved"]]
        for member in members if anchors else []:
            member["keep"] = True
            if member["reason"] == "approved":
                member["reason"] = anchors[0]["reason"]
    kept = [p for p in grouped if p.pop("keep")]
    for pr in grouped:
        pr.pop("justApproved")
    for pr in kept:
        pr.pop("stack", None)
    return group_stacks(kept)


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


def my_pr_details(account, pr, people=()):
    repo = pr["repository"]["nameWithOwner"]
    view = account.pr_view(pr["number"], repo,
                           "headRefOid,headRefName,baseRefName,reviewDecision,statusCheckRollup,latestReviews,mergeable,additions,deletions,changedFiles,reviewRequests,body")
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
        "approvedBy": [r["author"]["login"] for r in reviews if r["state"] == "APPROVED"],
        "changesRequestedBy": changes_requested,
        "conflict": view["mergeable"] == "CONFLICTING",
        "head": view["headRefName"],
        "base": view["baseRefName"],
        "threads": threads,
        "attention": attention,
        "toAsk": [] if pr["isDraft"] else still_to_ask(account, view, people),
        "otherReviewers": other_reviewers(account, view, people),
        "replies": replies_to_me(account, repo, pr["number"], mine=True),
        "hasExplainer": EXPLAINER_MARKER in (view.get("body") or ""),
        "canExplain": explainer_available(account, repo),
    }


def explainer_skill(account, repo):
    """The skill folder an explainer for this repo uses: the account's setting, else the repo's own copy.
    Returns (folder, from_settings), or (None, False) when there is none or no local checkout."""
    path = account.repos.get(repo)
    if not path or not Path(path).is_dir():
        return None, False
    configured = reviewers.load_settings()["explainer_skills"].get(account.name)
    if configured:
        folder = Path(configured).expanduser()
        return (folder, True) if (folder / "SKILL.md").is_file() else (None, False)
    own = Path(path) / EXPLAINER_SKILL
    return (own.parent, False) if own.is_file() else (None, False)


def account_summary(account):
    """An account for the settings page, with the skill folder Add explainer uses in each of its repos."""
    home = str(Path.home())
    explainers = []
    for repo in account.repos:
        folder = explainer_skill(account, repo)[0]
        explainers.append({"repo": repo, "folder": str(folder).replace(home, "~", 1) if folder else None})
    return {"name": account.name, "login": account.login, "explainers": explainers}


def explainer_available(account, repo):
    return explainer_skill(account, repo)[0] is not None


def explainer_command(folder, from_settings, number):
    if not from_settings:
        return ["claude", "--bg", "-n", f"Explainer #{number}", f"/pr-explainer {number} target=github"]
    prompt = (f"Run the pr-explainer skill with the arguments {number} target=github. First read {folder}/SKILL.md "
              f"in full, then follow it exactly. Its scripts are in {folder}/scripts: use that folder wherever the "
              f"skill builds the path to its scripts or assets from the repo root.")
    return ["claude", "--bg", "-n", f"Explainer #{number}", "--add-dir", str(folder), prompt]


def explaining_state(prs):
    """Explainer runs still going: done once the PR body carries the explainer section, else time out."""
    with_section = {pr["key"] for pr in prs if pr["hasExplainer"]}
    with EXPLAIN_LOCK:
        current = read_json(EXPLAIN_FILE)
        live = {key: entry for key, entry in current.items() if key not in with_section
                and now_utc() - datetime.datetime.fromisoformat(entry["started"]) <= GEN_STALE_AFTER}
        if live != current:
            EXPLAIN_FILE.write_text(json.dumps(live, indent=1))
        return live


def runs():
    """Running reviews and explainers, each with the command that watches it in a terminal: claude runs are
    attached to, Grok and Codex runs have their log followed."""
    def claude_run(key, entry, label, account):
        return {"key": key, "label": label, "engine": "claude", "id": entry["id"], "started": entry["started"],
                "command": ["claude", "attach", entry["id"]], "env": claude_env(account, {}) if account else {}}

    found = []
    for key, entry in generating_state(read_json(REVIEWS_INDEX)).items():
        label = f"{MODES.get(entry.get('mode'), 'Review')} of {key} by {entry.get('label', '')}"
        if entry["engine"] == "claude":
            account = next((a for a in accounts() if a.name == entry.get("account")), None)
            found.append(claude_run(key, entry, label, account))
        else:
            found.append({"key": key, "label": label, "engine": entry["engine"], "id": entry["id"],
                          "started": entry["started"], "env": {},
                          "command": ["tail", "-n", "+1", "-f", str(reviewers.RUNS_DIR / entry["log"])]})
    with EXPLAIN_LOCK:
        explaining = read_json(EXPLAIN_FILE)
    for key, entry in explaining.items():
        found.append(claude_run(key, entry, f"Explainer {key}", account_for(key.partition("#")[0])))
    return {"runs": found}


def start_explainer(key, repo, number):
    account = account_for(repo)
    folder, from_settings = explainer_skill(account, repo) if account else (None, False)
    if folder is None:
        raise RuntimeError(f"no pr-explainer skill for {repo}: set one for the account in Settings")
    result = subprocess.run(explainer_command(folder, from_settings, number),
                            capture_output=True, text=True, timeout=60, cwd=account.repos[repo],
                            env=claude_env(account, os.environ))
    match = reviewers.BG_ID_RE.search(result.stdout)
    if not match:
        raise RuntimeError(f"claude did not start: {(result.stdout + result.stderr).strip()[:300]}")
    with EXPLAIN_LOCK:
        state = read_json(EXPLAIN_FILE)
        state[key] = {"id": match.group(1), "started": now_utc().isoformat(timespec="seconds")}
        EXPLAIN_FILE.write_text(json.dumps(state, indent=1))
    return match.group(1)


def list_mine(account):
    with ThreadPoolExecutor(max_workers=8) as pool:
        people = reviewers.load_settings()["people"].get(account.name, [])
        prs = list(pool.map(lambda pr: my_pr_details(account, pr, people), account.search("author:@me")))
    running = explaining_state(prs)
    for pr in prs:
        pr["explaining"] = running.get(pr["key"])
        if pr["explaining"]:
            body = account.run(["gh", "pr", "view", str(pr["number"]), "-R", pr["repo"], "--json", "body", "--jq", ".body"],
                               cached=False)
            pr["hasExplainer"] = EXPLAINER_MARKER in body
    if any(pr["explaining"] and pr["hasExplainer"] for pr in prs):
        running = explaining_state(prs)
        for pr in prs:
            pr["explaining"] = running.get(pr["key"])
    prs.sort(key=lambda p: p["updatedAt"], reverse=True)
    prs.sort(key=lambda p: (not p["approvedBy"], not p["attention"], p["isDraft"]))
    return group_stacks(prs)


def group_stacks(prs):
    """Keeps each stack of my PRs together, bottom to tip, where its best-placed PR would be.
    A PR is in a stack when its base branch is the head of another of my open PRs in the same repo."""
    by_head = {(pr["repo"], pr["head"]): pr for pr in prs}
    def bottom(pr):
        seen = set()
        while (pr["repo"], pr["base"]) in by_head and pr["key"] not in seen:
            seen.add(pr["key"])
            pr = by_head[(pr["repo"], pr["base"])]
        return pr
    stacks = {}
    for pr in prs:
        stacks.setdefault(bottom(pr)["key"], []).append(pr)
    ordered, placed = [], set()
    for pr in prs:
        root = bottom(pr)["key"]
        if root in placed:
            continue
        placed.add(root)
        members = stacks[root]
        if len(members) > 1:
            chain, current = [], by_head[(members[0]["repo"], bottom(pr)["head"])]
            while current:
                chain.append(current)
                current = next((m for m in members if m["base"] == current["head"]), None)
            members = chain + [m for m in members if m not in chain]
            for position, member in enumerate(members, 1):
                member["stack"] = {"id": root, "position": position, "size": len(members)}
        ordered += members
    return ordered


def organization_list(account, org, field, key):
    """One organization's members or teams as [[login or slug, name]], or [] when the owner is a person."""
    try:
        out = account.run(["gh", "api", "graphql", "--paginate", "-f", f"query={DIRECTORY_QUERY % (field, key)}",
                           "-f", f"org={org}", "--jq", f".data.organization.{field}.nodes[] | [.{key}, .name]"],
                          cached=False)
    except (RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"[pr-review] couldn't list {org}'s {field}: {error}")
        return []
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def people_directory(fresh=False):
    """Who Settings can suggest, per account: the members and teams of the organizations that account
    works in, as {account: [{"id": login or org/team, "name", "kind"}]}, kept a day in state/."""
    configured = accounts()
    try:
        if not fresh and time.time() - DIRECTORY_FILE.stat().st_mtime < DIRECTORY_SECONDS:
            saved = json.loads(DIRECTORY_FILE.read_text())
            if isinstance(saved, dict) and set(saved) == {account.name for account in configured}:
                return saved
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    directory = {}
    for account in configured:
        found = {}
        for org in sorted(account.owners | {repo.split("/")[0] for repo in account.repos}):
            for login, name in organization_list(account, org, "membersWithRole", "login"):
                if login.lower() != account.login.lower():
                    found[login] = {"id": login, "name": name or "", "kind": "person"}
            for slug, name in organization_list(account, org, "teams", "slug"):
                found[f"{org}/{slug}"] = {"id": f"{org}/{slug}", "name": name or "", "kind": "team"}
        directory[account.name] = sorted(
            found.values(), key=lambda entry: (entry["kind"] != "person", (entry["name"] or entry["id"]).lower()))
    if any(directory.values()):
        DIRECTORY_FILE.write_text(json.dumps(directory, indent=1))
    return directory


def people_to_ask(account, repo, number, people):
    view = json.loads(account.run(["gh", "pr", "view", str(number), "-R", repo, "--json", "reviewRequests,latestReviews"],
                                  cached=False))
    return still_to_ask(account, view, people)


def other_reviewers(account, view, people):
    """Reviewers on this PR outside my people list: asked (users and teams) or already reviewed, not me or bots."""
    mine = {person.lower() for person in people} | {account.login.lower()}
    found = [request.get("login") or request["slug"] for request in view["reviewRequests"]]
    found += [(review.get("author") or {}).get("login", "") for review in view["latestReviews"]]
    found = [login for login in found
             if login and not login.endswith("[bot]") and login not in account.bugbot and login not in account.noise]
    seen = set()
    return [person for person in found
            if person.lower() not in mine and person.lower() not in seen and not seen.add(person.lower())]


def still_to_ask(account, view, people):
    """Which of the people this PR still needs asking: not already asked, not approving, not me."""
    asked = set()
    for request in view["reviewRequests"]:
        asked.update(str(value).lower() for value in (request.get("login"), request.get("slug"), request.get("name")) if value)
    approved = {(r.get("author") or {}).get("login", "").lower() for r in view["latestReviews"] if r["state"] == "APPROVED"}
    return [person for person in people
            if person.lower() != account.login.lower() and person.lower() not in approved
            and person.lower() not in asked and person.lower().split("/")[-1] not in asked]


def ask_people(account, repo, number, people):
    """Requests a review on one PR of mine from each of the people it still needs. Returns who was asked."""
    missing = people_to_ask(account, repo, number, people)
    if missing:
        fields = [arg for person in missing for arg in
                  ("-f", f"team_reviewers[]={person.split('/')[1]}" if "/" in person else f"reviewers[]={person}")]
        account.run(["gh", "api", "-X", "POST", f"repos/{repo}/pulls/{number}/requested_reviewers", *fields, "--silent"],
                    cached=False)
        forget_gh_answers()
    return missing


# Each account's last good view, shown (marked stale) when GitHub can't be reached, instead of an empty inbox.
LAST_VIEWS = {}


def account_view(account, done, reviews, generating):
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            reviewing = pool.submit(list_reviewing, account, done, reviews, generating)
            mine = pool.submit(list_mine, account)
            view = {"name": account.name, "login": account.login, "prs": reviewing.result(), "mine": mine.result(),
                    "at": now_utc().isoformat(timespec="seconds")}
    except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
        last = LAST_VIEWS.get(account.name)
        if last:
            return {**last, "error": str(error), "stale": True}
        return {"name": account.name, "login": account.login, "prs": [], "mine": [], "error": str(error)}
    LAST_VIEWS[account.name] = view
    return view


PAGE_TITLE_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.S | re.I)
VERDICT_RE = re.compile(r'class="verdict([^"]*)"[^>]*>\s*<strong>(.*?)</strong>', re.S)


def verdict_kind(classes, text):
    if text.lower().startswith("blocking") or (" blocking" in text.lower() and not text.lower().startswith("mergeable")):
        return "blocking"
    if "ok" in classes.split() or text.rstrip(".").lower() == "mergeable":
        return "ok"
    return "nits" if text.lower().startswith("mergeable") else ""


def past_reviews():
    """Every review page except the PRs in the inbox now, newest first, for the Past reviews page."""
    current = {pr["key"] for view in inbox()["accounts"] for pr in view["prs"] + view["mine"]}
    index = read_json(REVIEWS_INDEX)
    found = []
    for path in review_config.REVIEWS_DIR.glob("*.html"):
        name = path.name[:-len(".html")]
        if name.endswith(".scene"):
            continue
        try:
            repo, number = review_page.meta(name)
        except review_page.UnknownPageError:
            continue
        key = f"{repo}#{number}"
        if key in current:
            continue
        text = path.read_text()
        heading = PAGE_TITLE_RE.search(text)
        title = html.unescape(re.sub(r"<[^>]+>", "", heading.group(1))).strip() if heading else f"PR {number}"
        verdict = VERDICT_RE.search(text)
        verdict_text = html.unescape(re.sub(r"<[^>]+>", "", verdict.group(2))).strip() if verdict else ""
        reviewer = index.get(key, {}).get("reviewer")
        found.append({
            "url": f"/review/{name}", "repo": repo, "number": number, "title": title,
            "verdict": verdict_kind(verdict.group(1), verdict_text) if verdict else "", "verdictText": verdict_text,
            "reviewer": reviewers.label_for(reviewer) if reviewer else "",
            "reviewerLogo": reviewers.logo_url(reviewer),
            "at": datetime.datetime.fromtimestamp(path.stat().st_mtime, datetime.timezone.utc).isoformat(timespec="seconds"),
        })
    return sorted(found, key=lambda r: r["at"], reverse=True)


def inbox(fresh=False):
    if fresh:
        BUTTONS.github_updated()
        with GH_CACHE_LOCK:
            GH_CACHE.clear()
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
    return {"accounts": views, "reviewers": reviewers.choices(), "people": reviewers.load_settings()["people"]}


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

    def local_host(self):
        """Another site can point its own domain at 127.0.0.1 to read this server; its Host header gives it away."""
        return self.headers.get("Host", "") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def do_GET(self):
        url = urlparse(self.path)
        path = url.path
        if not self.local_host():
            return self.send(404, {"error": "not found"})
        if path == "/":
            return self.send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/runs":
            # It hands out commands for the desktop app to run, so only to this machine's own address.
            return self.send(200, runs()) if self.local_host() else self.send(404, {"error": "not found"})
        if path == "/api/prs":
            return self.send(200, inbox(fresh=parse_qs(urlparse(self.path).query).get("fresh") == ["1"]))
        if re.fullmatch(r"/logos/[a-z]+\.png", path) and (HERE / path.lstrip("/")).is_file():
            return self.send(200, (HERE / path.lstrip("/")).read_bytes(), "image/png")
        if path in ("/favicon.svg", "/favicon.ico"):
            return self.send(200, (HERE / "favicon.svg").read_bytes(), "image/svg+xml")
        if path == "/notifications":
            return self.send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/past":
            return self.send(200, (HERE / "past.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/past":
            return self.send(200, {"reviews": past_reviews()})
        if path == "/settings":
            return self.send(200, (HERE / "settings.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/connectors":
            refresh = parse_qs(urlparse(self.path).query).get("refresh") == ["1"]
            try:
                found = reviewers.list_connectors([claude_env(a, os.environ) for a in accounts()], refresh)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                return self.send(502, {"error": f"couldn't list the connectors: {error}"})
            return self.send(200, {"connectors": found, "enabled": reviewers.load_settings()["chat_connectors"]})
        if path == "/api/settings":
            return self.send(200, {"catalog": reviewers.catalog(), "settings": reviewers.load_settings(),
                                   "accounts": [account_summary(a) for a in accounts()],
                                   "auto_intervals": reviewers.AUTO_INTERVALS})
        if path == "/api/people-directory":
            return self.send(200, {"people": people_directory(fresh=parse_qs(url.query).get("fresh") == ["1"])})
        if path == "/api/my-review":
            try:
                return self.send(200, {"review": my_review(parse_qs(urlparse(self.path).query).get("key", [""])[0])})
            except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
                return self.send(502, {"error": str(error)})
        if path == "/api/reviewers":
            return self.send(200, self.reviewers_for(parse_qs(urlparse(self.path).query).get("key", [""])[0]))
        if path == "/api/style":
            style = review_config.STYLE_FILE
            return self.send(200, {"text": style.read_text() if style.is_file() else "", "exists": style.is_file(),
                                   "example": (HERE / "style.example.md").read_text(), "path": str(style)})
        if path == "/api/skill":
            return self.send(200, (reviewers.SKILL_DIR / "SKILL.md").read_bytes(), "text/plain; charset=utf-8")
        if path.startswith("/runs/"):
            log = reviewers.log_path(path[len("/runs/"):])
            if log:
                return self.send(200, log.read_bytes(), "text/plain; charset=utf-8")
            return self.send(404, {"error": "not found"})
        page_api = PAGE_API_RE.match(path)
        try:
            if path.startswith("/review/") and path.endswith("/video.mp4"):
                return self.send_video(path[len("/review/"):-len("/video.mp4")])
            if path.startswith("/review/") and path.endswith("/video.vtt"):
                name = path[len("/review/"):-len("/video.vtt")]
                subtitles = review_page.source(name).with_suffix(".vtt")
                if not subtitles.is_file():
                    return self.send(404, {"error": "no subtitles"})
                return self.send(200, subtitles.read_bytes(), "text/vtt; charset=utf-8")
            if path.startswith("/review/") and path.endswith("/demo.mp4"):
                return self.send_video(path[len("/review/"):-len("/demo.mp4")], ".demo.mp4")
            if path.startswith("/review/"):
                name = path[len("/review/"):]
                body = review_page.render(name)
                BUTTONS.opened(name)
                return self.send(200, body, "text/html; charset=utf-8")
            if page_api and page_api.group(2) == "db":
                review_page.source(page_api.group(1))
                since = parse_qs(url.query).get("since", [""])[0]
                return self.send(200, review_page.wait_for_change(page_api.group(1), since))
        except review_page.UnknownPageError:
            pass
        self.send(404, {"error": "not found"})

    def send_video(self, name, suffix=".mp4"):
        """Serves a review's video with byte ranges, which browsers need to seek."""
        review_page.source(name)
        video = review_config.REVIEWS_DIR / f"{name}{suffix}"
        if not video.is_file():
            return self.send(404, {"error": "no video"})
        size = video.stat().st_size
        start, end = 0, size - 1
        wanted = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
        if wanted and (wanted.group(1) or wanted.group(2)):
            if wanted.group(1):
                start = int(wanted.group(1))
                end = min(int(wanted.group(2)), size - 1) if wanted.group(2) else size - 1
            else:
                start = max(0, size - int(wanted.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return None
        self.send_response(206 if wanted else 200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Cache-Control", "no-store")
        if wanted:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(video, "rb") as data:
            data.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = data.read(min(VIDEO_CHUNK, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)
        return None

    def reviewers_for(self, key):
        """What a review page's tools bar needs: who can review, who already did, and any run going."""
        reviews = read_json(REVIEWS_INDEX)
        entry = review_entry(reviews, key)
        run = generating_state(reviews).get(key)
        if run:
            run = {**run, "slow": now_utc() - datetime.datetime.fromisoformat(run["started"]) > SLOW_AFTER}
        return {**reviewers.choices(), "reviewer": entry.get("reviewer"), "opinions": entry.get("opinions", []),
                "generating": run}

    def stop(self, key, retry=False):
        """Ends the PR's run; with retry, starts the same mode and reviewer again."""
        with GEN_LOCK:
            entry = read_json(GEN_FILE).get(key)
        if not entry:
            return self.send(404, {"error": "nothing is running for this PR"})
        try:
            stop_run(entry)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            return self.send(502, {"error": f"couldn't stop the run: {error}"})
        with GEN_LOCK:
            state = read_json(GEN_FILE)
            state.pop(key, None)
            GEN_FILE.write_text(json.dumps(state, indent=1))
        if not retry:
            return self.send(200, {"ok": True})
        repo, number = key.split("#")
        try:
            start_review(key, repo, number, entry["mode"], entry["reviewer"])
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            return self.send(502, {"error": f"stopped, but couldn't start it again: {error}"})
        return self.send(200, {"ok": True})

    def save_style(self, body):
        text = body.get("text")
        if not isinstance(text, str) or len(text) > STYLE_MAX_CHARS:
            return self.send(400, {"error": f"the style must be text under {STYLE_MAX_CHARS} characters"})
        style = review_config.STYLE_FILE
        temp = style.with_suffix(".md.tmp")
        temp.write_text(text.strip() + "\n" if text.strip() else "")
        temp.replace(style)
        return self.send(200, {"saved": True})

    def save_settings(self, body):
        enabled = body.get("enabled")
        if not isinstance(enabled, list) or not isinstance(body.get("default"), str):
            return self.send(400, {"error": "bad settings"})
        auto, minutes = body.get("auto_generate"), body.get("auto_interval_minutes")
        if auto not in (None, True, False) or not (minutes is None or type(minutes) is int):
            return self.send(400, {"error": "bad settings"})
        try:
            settings = reviewers.save_settings(body["default"], [str(r) for r in enabled], auto, minutes)
        except reviewers.ReviewerError as error:
            return self.send(400, {"error": str(error)})
        AUTO.settings_changed()
        return self.send(200, {"settings": settings})

    def save_people(self, body):
        people, account = body.get("people"), body.get("account")
        if not isinstance(people, list) or account not in {a.name for a in accounts()}:
            return self.send(400, {"error": "bad people or account"})
        try:
            settings = reviewers.save_people(account, people)
        except reviewers.ReviewerError as error:
            return self.send(400, {"error": str(error)})
        return self.send(200, {"settings": settings})

    def save_explainer_skill(self, body):
        folder, account = body.get("folder"), body.get("account")
        if not isinstance(folder, str) or account not in {a.name for a in accounts()}:
            return self.send(400, {"error": "bad folder or account"})
        try:
            settings = reviewers.save_explainer_skill(account, folder)
        except reviewers.ReviewerError as error:
            return self.send(400, {"error": str(error)})
        forget_gh_answers()
        return self.send(200, {"settings": settings})

    def ask_people(self, body):
        repo, _, number = str(body.get("key", "")).partition("#")
        if not REPO_RE.match(repo) or not number.isdigit():
            return self.send(400, {"error": "bad key"})
        account = account_for(repo)
        people = reviewers.load_settings()["people"].get(account.name if account else "", [])
        if not account or not people:
            return self.send(400, {"error": "no reviewers for this account in settings"})
        try:
            return self.send(200, {"asked": ask_people(account, repo, number, people)})
        except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError, KeyError) as error:
            return self.send(502, {"error": str(error).strip().splitlines()[-1][:300]})

    def thread_reply(self, name, thread, text):
        """Replies in a GitHub thread this page follows, as the account that owns the repo."""
        if not re.fullmatch(r"c\d+", thread) or thread not in page_db.load(name)["collections"].get("threads", {}):
            return self.send(400, {"error": "that thread isn't on this page"})
        if not text or len(text) > 6000:
            return self.send(400, {"error": "write a reply of at most 6000 characters"})
        repo, number = review_page.meta(name)
        try:
            posted = review_page.post_comment.reply(repo, number, thread[1:], text)
        except (review_page.post_comment.PostError, review_config.UnknownRepoError) as error:
            return self.send(502, {"error": str(error).strip().splitlines()[-1][:300]})
        BUTTONS.sync_quietly(repo, number)
        forget_gh_answers()
        self.send(200, {"ok": True, "url": posted["url"], **review_page.snapshot(name)})

    def page_post(self, name, action, body):
        try:
            review_page.source(name)
            if action == "message":
                BUTTONS.message(name, str(body.get("text", "")))
                return self.send(200, {"ok": True})
            if action in ("ask", "chat-clear", "chat-rewind"):
                try:
                    if action == "ask":
                        CHAT.ask(name, str(body.get("question", "")), str(body.get("reviewer", "")),
                                 str(body.get("review_text", "")))
                    elif action == "chat-rewind":
                        CHAT.rewind(name, str(body.get("id", "")))
                    else:
                        CHAT.clear(name)
                except chat.ChatError as error:
                    return self.send(409, {"error": str(error)})
                return self.send(200, review_page.snapshot(name))
            if action == "reply":
                return self.thread_reply(name, str(body.get("thread", "")), str(body.get("text", "")).strip())
            collection, doc_id = body.get("collection"), str(body.get("id", ""))
            if collection not in PAGE_COLLECTIONS or not DOC_ID_RE.match(doc_id):
                return self.send(400, {"error": "bad collection or id"})
            if action == "delete":
                if collection != "ignored":
                    return self.send(400, {"error": "only ignores can be removed"})
                page_db.delete_doc(name, collection, doc_id)
            elif not isinstance(body.get("data"), dict):
                return self.send(400, {"error": "bad data"})
            else:
                known = doc_id in page_db.load(name)["collections"].get(collection, {})
                page_db.set_doc(name, collection, doc_id, body["data"])
                if collection == "requests" and not known:
                    BUTTONS.pressed(name, doc_id, body["data"])
            self.send(200, review_page.snapshot(name))
        except review_page.UnknownPageError:
            self.send(404, {"error": "not found"})
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            self.send(502, {"error": str(error)})

    def do_POST(self):
        path = urlparse(self.path).path
        page_api = PAGE_API_RE.match(path)
        allowed = path in ("/api/done", "/api/generate", "/api/explainer", "/api/settings", "/api/style", "/api/people", "/api/explainer-skill", "/api/ask-people", "/api/chat-connectors") or (page_api and page_api.group(2) != "db")
        # Custom header forces a CORS preflight, so other sites can't write here, post to GitHub or start sessions.
        if not allowed or not self.local_host() or self.headers.get("X-PR-Review") != "1":
            return self.send(404, {"error": "not found"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        except json.JSONDecodeError:
            return self.send(400, {"error": "bad json"})
        if not isinstance(body, dict):
            return self.send(400, {"error": "bad json"})
        if page_api:
            return self.page_post(page_api.group(1), page_api.group(2), body)
        repo, _, number = str(body.get("key", "")).partition("#")
        if path == "/api/settings":
            return self.save_settings(body)
        if path == "/api/chat-connectors":
            names = body.get("enabled")
            if not isinstance(names, list):
                return self.send(400, {"error": "bad connectors"})
            return self.send(200, {"settings": reviewers.save_chat_connectors(names)})
        if path == "/api/style":
            return self.save_style(body)
        if path == "/api/people":
            return self.save_people(body)
        if path == "/api/ask-people":
            return self.ask_people(body)
        if path == "/api/explainer-skill":
            return self.save_explainer_skill(body)
        if path == "/api/explainer":
            return self.explainer(body.get("key", ""), repo, number)
        if path in ("/api/stop", "/api/retry"):
            return self.stop(body.get("key", ""), retry=path == "/api/retry")
        if path == "/api/generate":
            return self.generate(body.get("key", ""), repo, number, body.get("mode"), body.get("reviewer"))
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

    def explainer(self, key, repo, number):
        if not REPO_RE.match(repo) or not number.isdigit():
            return self.send(400, {"error": "bad key"})
        with EXPLAIN_LOCK:
            if key in read_json(EXPLAIN_FILE):
                return self.send(409, {"error": "an explainer is already being built for this PR"})
        try:
            session = start_explainer(key, repo, number)
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            return self.send(502, {"error": str(error)})
        forget_gh_answers()
        self.send(200, {"session": session})

    def generate(self, key, repo, number, mode, reviewer):
        if not REPO_RE.match(repo) or not number.isdigit() or mode not in MODES:
            return self.send(400, {"error": "bad key or mode"})
        if reviewer is not None and reviewer not in {choice["id"] for choice in reviewers.choices()["enabled"]}:
            return self.send(400, {"error": "that reviewer isn't enabled in settings"})
        if mode in ("opinion", "demo") and not local_review_url(repo, int(number)):
            return self.send(409, {"error": f"a {MODES[mode].lower()} needs a review page first"})
        if key in generating_state(read_json(REVIEWS_INDEX)):
            return self.send(409, {"error": "a review is already being generated for this PR"})
        try:
            session = start_review(key, repo, number, mode, reviewer)
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            return self.send(502, {"error": str(error)})
        self.send(200, {"session": session})


if __name__ == "__main__":
    print(f"PR review inbox on http://127.0.0.1:{PORT} (settings: {review_config.config_path()})")
    BUTTONS.start()
    CHAT.recover()
    AUTO.start()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    server.daemon_threads = True
    server.serve_forever()
