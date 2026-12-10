#!/usr/bin/env python3
"""Shared settings for the review skill scripts and the review inbox.

Settings live in config.json at the root of the pr-review folder (override with PR_REVIEW_CONFIG);
see config.example.json. Each GitHub repo belongs to one account (by its "repos" list, else by
its owner in "owners"), and that account decides which GitHub login and which Claude Code config
(claude vs claude-personal) review it. Top-level keys are defaults an account can override.

CLI: review_config.py where <owner/repo | PR URL>
  prints the account, its paths and whether this Claude Code session is the right one to review it.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
REVIEWS_DIR = ROOT / "reviews"
STYLE_FILE = Path(os.environ.get("PR_REVIEW_STYLE", ROOT / "style.md"))
OVERRIDABLE = ("bugbot_logins", "noise_logins", "ticket", "verify_hint", "demo_hint")
DEFAULTS = {
    "accounts": [],
    "bugbot_logins": ["cursor", "cursor[bot]"],
    "noise_logins": ["github-actions", "codecov", "vercel", "sonarqubecloud", "dependabot[bot]"],
    "ticket": {"system": "none", "pattern": r"\b([A-Z]{2,6}-\d+)\b"},
    "verify_hint": "",
    "demo_hint": "",
}


class UnknownRepoError(Exception):
    pass


def config_path():
    return Path(os.environ.get("PR_REVIEW_CONFIG", ROOT / "config.json"))


def load():
    path = config_path()
    return {**DEFAULTS, **(json.loads(path.read_text()) if path.exists() else {})}


def expand(path):
    return str(Path(path).expanduser())


def account_for(repo, settings=None):
    """The account that owns a repo, with top-level defaults filled in."""
    settings = settings or load()
    owner = repo.split("/")[0]
    for match in (lambda a: repo in a.get("repos", {}), lambda a: owner in a.get("owners", [])):
        for account in settings["accounts"]:
            if match(account):
                merged = {key: settings[key] for key in OVERRIDABLE}
                merged.update(account)
                merged["repo_path"] = expand(account["repos"][repo]) if repo in account.get("repos", {}) else None
                return merged
    raise UnknownRepoError(f"{repo} isn't in any account in {config_path()} (add it to an account's repos or owners)")


def current_claude_config_dir():
    return expand(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude"))


def gh_env(account):
    """Environment that makes gh act as the account's GitHub login."""
    env = dict(os.environ)
    try:
        token = subprocess.run(["gh", "auth", "token", "--user", account["github"]], capture_output=True,
                               text=True, check=True).stdout.strip()
    except subprocess.CalledProcessError:
        return env
    env["GH_TOKEN"] = token
    return env


def repo_of(target):
    match = re.match(r"https://github\.com/([^/]+/[^/]+)(?:/pull/\d+)?", target)
    return match.group(1) if match else target


def main():
    if len(sys.argv) != 3 or sys.argv[1] != "where":
        sys.exit("usage: review_config.py where <owner/repo | PR URL>")
    repo = repo_of(sys.argv[2])
    try:
        account = account_for(repo)
    except UnknownRepoError as error:
        sys.exit(str(error))
    session = current_claude_config_dir()
    wanted = expand(account["claude_config_dir"])
    json.dump({
        "repo": repo,
        "account": account["name"],
        "github": account["github"],
        "repo_path": account["repo_path"],
        "reviews_dir": str(REVIEWS_DIR),
        "claude_config_dir": wanted,
        "session_config_dir": session,
        "right_session": os.environ.get("PR_REVIEW_ENGINE", "claude") != "claude" or session == wanted,
        "ticket": account["ticket"],
        "verify_hint": account["verify_hint"],
        "demo_hint": account["demo_hint"],
        "bugbot_logins": account["bugbot_logins"],
        "noise_logins": account["noise_logins"],
        "style": str(STYLE_FILE) if STYLE_FILE.is_file() and STYLE_FILE.read_text().strip() else None,
    }, sys.stdout, indent=1)
    print()


if __name__ == "__main__":
    main()
