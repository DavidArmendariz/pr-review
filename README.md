# PR review

A local review inbox plus a Claude Code skill (`/custom-code-review`) that turns a pull request
into a private review page: what the PR does, an architecture diagram, every finding in plain
words with the technical detail folded, and buttons to post comments, submit the review, go
deeper on a finding, follow GitHub threads and catch up with new commits.

## Why

Reviewing a PR well means reading the diff, the code around it, what BugBot already flagged
and what teammates already said, then writing comments that hold up. This project does the
legwork and puts it all on one page, so you start from an explanation and a checked list of
findings instead of a raw diff, and you stay in control of what reaches GitHub.

## How it works

1. **Collect.** The skill reviews the PR (Claude Code's `/code-review`, or its own review
   pass when Grok or Codex runs it) and pulls the existing BugBot and human review threads
   with `gh`.
2. **Explain.** It writes the background, the key terms, what the PR changes and a
   before/after architecture diagram, all grounded in `path:line` links.
3. **Verify and sort.** Each finding is checked against the code (and, where possible, in a
   dev environment), then grouped by who raised it: BugBot, new findings, people, and
   dropped findings with the reason they were rejected.
4. **Show it locally.** The result is a page the inbox serves on this machine, with a short
   narrated video that walks through the change. Nothing is posted to GitHub unless you
   press **Post to PR** or submit the review box on that page.
5. **Follow up.** `update` re-checks the review against new commits, marking findings as
   fixed, changed or new, and the page syncs the GitHub threads it started.

The inbox (`server.py`) is a small local web app that lists the PRs that need you across
your GitHub accounts and starts reviews in the background.

Works across several GitHub accounts. Each repo belongs to one account, and that account
decides which GitHub login and which Claude Code profile (`claude` or `claude-personal`)
reviews it, so work code is only ever reviewed and published under the work account.

## Reviewers

A review can be run by Claude Code, Grok Build (`grok`) or Codex (`codex`), each
with any model the tool offers. Each inbox row has a dropdown for who runs Generate, Update
and Rebuild, and a **Second opinion** dropdown and button: another reviewer checks the same
commit and adds what it finds to the page, tagged with its name, without touching the first
reviewer's cards. Settings (http://127.0.0.1:8765/settings) switches models on and off so the
dropdowns stay short, sets the default (Grok · Gemini 4 Neon High), and shows the skill.
Claude runs are `claude --bg` sessions (`claude attach <id>`); Grok and Codex runs are
child processes of the inbox with a log link on the row. Grok and Codex send the code they
read to their own providers: check that's allowed for each repo.

## Explainers on your own PRs

In **Your PRs**, a PR whose description has no reviewer explainer section gets an **Add explainer**
button. The skill comes from the folder set for that account in Settings (**PR explainer skill**),
or, when that is blank, from the repo's own `.claude/skills/pr-explainer`; with neither there is no
button. It starts a `claude --bg` session in the PR's checkout, under the account's Claude profile,
with `target=github`: the skill writes the whole explainer into the PR description (videos
included) instead of a claude.ai Artifact, so it runs without stopping to ask you anything. The row
shows the run, with a `claude attach` command to watch it, until the PR description carries the
explainer section, or for 2 hours.

## Automatic reviews

Off by default. With **Generate reviews automatically** on in Settings, the inbox checks GitHub
every few minutes (2 to 30, your choice) and starts the default reviewer on PRs that ask for your
review by name, so the page is ready when you open the inbox. It skips drafts, team requests,
assignments, repos without a local checkout, and requests that were already waiting when you
switched it on, unless they get new activity. At most 2 reviews run at a time, and each commit is
tried once (`state/auto.json`), so a failed run waits for a new commit or a press on Generate.
Nothing is posted to GitHub. It only works while `server.py` is running, and it sends every such
PR to the default reviewer's provider without asking per PR.

## Ask your reviewers from the inbox

List the people who usually review your PRs in Settings, one list per account: search that
account's GitHub organizations' members and teams by name (the list is fetched with `gh` and kept
a day in `state/`), or type any username. Each open PR under **Your PRs** that isn't a draft then
shows their avatars, faded while they haven't been asked, and a **Request review** button that asks
the ones still missing: anyone already asked or whose latest review approves is left alone. When
GitHub refuses (someone who isn't a collaborator on that repo, for example), the row says why.

## Demo video

**Record demo** on a review page runs the PR's code in an isolated copy of the app on this
machine, records the main happy path in a real browser and shows it under the walkthrough,
with the results it checked. It needs a `demo_hint` in `config.json` saying how to start and
stop such a copy for that repo; it never touches the checkout you work in, uses made-up data
only and posts nothing. When the change can't be shown, the page says why instead.

## Your review style

The skill is shared; preferences aren't. Each person keeps a `style.md` at the root of this
folder (gitignored), edited in Settings or by hand, starting from `style.example.md`: what to
look for and skip, what counts as blocking, how GitHub comments should sound and how much to
explain. Reviews, updates, second opinions and chat answers all follow it. It can't change the
page format, the buttons, the scripts, the check that findings are real or the rule that
nothing goes to GitHub without a press. Without one, the skill's defaults apply.
`PR_REVIEW_STYLE` points at another file.

## Ask about a PR

Each review page has a chat button at the bottom right. Pick who answers (any reviewer switched
on in Settings), ask anything about the PR, and the answer reads the code at the reviewed commit,
read-only: Claude Code with read tools only, Grok and Codex in a read-only sandbox.
The conversation is kept with the page (in its `.db.json`), so it's there next time; Clear
starts over.

## Video

Every build and update renders `reviews/<repo-name>-<n>.mp4` with `review_video.py`: the
reviewer writes a 1600x900 scene and 4 to 8 captioned steps, the script screenshots each
step in headless Chrome, speaks it with [Kyutai Pocket TTS](https://github.com/kyutai-labs/pocket-tts)
(a pinned, checksummed release binary cached in `~/.cache/pocket-tts-bin`, run on this
machine, so PR text never leaves it) and joins the clips with ffmpeg. `REVIEW_TTS=say` uses
macOS `say` instead, `off` gives captions only. Needs Google Chrome and `brew install ffmpeg`.

## Setup

Needs Claude Code (and optionally Grok Build and Codex), Python 3 (standard library only), and `gh` logged in to every GitHub
account you'll list (`gh auth login`, once per account).
Grok only adds a folder it already trusts: run `grok --trust` once in this folder before the first Grok review.
Grok chat answers run under a `review-chat` sandbox profile; add it to `~/.grok/sandbox.toml`:

```toml
[profiles.review-chat]
extends = "read-only"
restrict_network = false
```

1. Run `./setup.sh`. The first time, it creates `config.json` from `config.example.json` and
   stops.
2. Fill in `config.json`, one entry per account: its GitHub login, its Claude Code config dir
   (`~/.claude` for `claude`, `~/.claude-personal` for `claude-personal`), the GitHub owners
   whose repos belong to it, and local checkouts (`repos`) for repos you want the inbox to
   generate reviews for.
3. Run `./setup.sh` again. It links the skill into the `skills/` folder of every Claude Code
   profile in `config.json`, so `/custom-code-review` works from inside any repo, and checks
   that `gh` is logged in as each account's GitHub user. It also adds a permission rule to
   each profile's `settings.json` that allows the skill's `submit_review.py`: the review
   box's buttons reach Claude as page comments, and without the rule auto mode blocks the
   submit. That rule lets any session in the profile submit a review through the script,
   which only submits while the PR is still at the reviewed commit. The links and the rule
   store this folder's full path: if you move or re-clone the folder, run `./setup.sh` again
   to repair them.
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
- Review page: the inbox opens it from this machine (`/review/<repo-name>-<n>`), and answers
  its buttons itself. Post to PR, Approve / Request changes / Comment and Sync run `gh`
  straight away, with no Claude session. Go deeper starts a background session and the
  page shows when it's done. Pages are never published to claude.ai: a page there can only
  wake a cloud session, not one on this machine.

## Desktop app

`desktop/` wraps the inbox in an Electron app. It starts `server.py` itself (stop a server you started by
hand first) and stops it on quit. Closing a window keeps the app running in the menu bar.

- Menu bar and dock badge: the inbox's own count (waiting on you plus unread replies).
- Notifications for a new review request, a finished review, a new reply, and something new needing you
  on your own PR. Clicking one opens the matching page. GitHub data is re-fetched every 10 minutes.
- Tabs: one window with a tab bar. The inbox is the first tab and stays; Review page and run logs open
  in tabs beside it (an open one is reused), and links back to the inbox switch to its tab. A dot marks a
  tab whose review is running. ⌘W closes a tab, ⌘⇧] / ⌘⇧[ or ⌃Tab switch, ⌘1–⌘9 jump; middle-click closes.
  The icons on the right open Notifications (with the unread-replies count), Past reviews, Settings and
  Agents as tabs. Closing the Agents tab stops the terminals it opened (the runs themselves keep going).
- Past reviews (`/past`): every review page whose PR has left the inbox, grouped by date, with search
  (⌘F) and a verdict filter; ↑↓ and ↵ open one.
- Hotkeys: ⌘⌥R shows or hides the window, ⌘⌥A opens Agents.
- Agents: a tiled live terminal for every running review and explainer. Claude runs open with
  `claude attach` and take input; Grok and Codex runs follow their log. New runs open on their own,
  and New shell opens a login shell.
- Open at login: in the menu-bar menu, packaged app only.

Build: `cd desktop && npm install && npm run dist`, then move `dist/mac-arm64/PR Review.app` to
/Applications. The build records this checkout's path, so rebuild if you move the repo. For development,
`npm start` runs it unpackaged.

## Layout

- `server.py`, `index.html`, `settings.html`: the inbox and its settings. `review_page.py`:
  serves review pages and answers their buttons. `reviewers.py`: the model catalog, settings
  and how each tool is started.
- `.agents/skills/custom-code-review/`: the skill (the cross-tool Agent Skills location), its
  scripts and `reference-page.html`, the
  template every review page starts from (a fictional example review, not a real PR).
- `desktop/`: the Electron app (`main.js`, and the Agents window in `agents.*`).
- `setup.sh`: first-time setup, link repair and the `submit_review.py` permission rule.
- `config.json` (gitignored), `config.example.json`.
- `reviews/` (gitignored): generated page sources, `index.json` (PR → page and reviewed
  commit), thread maps, each page's local data (`.db.json`).
- `state/` (gitignored): inbox Done marks, running generations, settings, model lists and
  Grok/Codex run logs.
