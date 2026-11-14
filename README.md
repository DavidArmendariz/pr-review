# PR review

A local review inbox plus a Claude Code skill (`/custom-code-review`) that turns a pull request
into a private review page: what the PR does, an architecture diagram, every finding in plain
words with the technical detail folded, and buttons to post comments, submit the review, go
deeper on a finding, follow GitHub threads and catch up with new commits.

Works across several GitHub accounts. Each repo belongs to one account, and that account
decides which GitHub login and which Claude Code profile (`claude` or `claude-personal`)
reviews it, so work code is only ever reviewed and published under the work account.

## Setup

Needs Claude Code, Python 3 (standard library only), and `gh` logged in to every GitHub
account you'll list (`gh auth login`, once per account).

1. Run `./setup.sh`. The first time, it creates `config.json` from `config.example.json` and
   stops.
2. Fill in `config.json`, one entry per account: its GitHub login, its Claude Code config dir
   (`~/.claude` for `claude`, `~/.claude-personal` for `claude-personal`), the GitHub owners
   whose repos belong to it, and local checkouts (`repos`) for repos you want the inbox to
   generate reviews for.
3. Run `./setup.sh` again. It links the skill into the `skills/` folder of every Claude Code
   profile in `config.json`, so `/custom-code-review` works from inside any repo, and checks
   that `gh` is logged in as each account's GitHub user. The links store this folder's full
   path: if you move or re-clone the folder, run `./setup.sh` again to repair them.
4. Trust each repo checkout once in each Claude Code profile you'll review it with (start
   `claude` or `claude-personal` there and accept the prompt), since the inbox starts its
   background review sessions inside the checkout.

Review a PR from a Claude Code session started inside that repo's checkout, so `/code-review`
can read the code and the repo's own CLAUDE.md / AGENTS.md rules apply. Use this folder only
to change the tool itself.

## Use

- Inbox: `python3 server.py`, then open http://127.0.0.1:8765. Per account: PRs waiting on
  your review, reviewed PRs still open, and your own PRs with what needs you (CI, conflicts,
  requested changes, unresolved BugBot and reviewer threads). Generate / Update review start
  the skill in a background session under the right account.
- Skill: in Claude Code, `/custom-code-review <PR URL>` (`update` to catch up with new commits,
  `rebuild` to start over). It refuses to run a PR from the wrong account's session.

## Layout

- `server.py`, `index.html`: the inbox.
- `.claude/skills/custom-code-review/`: the skill, its scripts and `reference-page.html`, the
  template every review page starts from.
- `setup.sh`: first-time setup and link repair.
- `config.json` (gitignored), `config.example.json`.
- `reviews/` (gitignored): generated page sources, `index.json` (PR → page and reviewed
  commit), thread maps.
- `state/` (gitignored): inbox Done marks and running generations.
