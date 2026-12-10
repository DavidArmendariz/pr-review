---
name: custom-code-review
description: Personal PR review. Runs /code-review on a pull request, collects what BugBot and teammates already said on it, and explains the PR (the problem, how it fixes it, an architecture diagram) plus every finding with code pointers and a possible fix, keeping my findings separate from BugBot's and people's. Reports as a private Artifact page. Use when the user runs /custom-code-review [level] <PR number|URL>, or asks for "my review" / "the full review" of a PR.
argument-hint: "[update|rebuild [confirmed]|requests] [low|medium|high|xhigh] <PR number or URL>"
---

# Custom code review

Turn a PR into one read-through: what it does and why, then every finding, sorted by
who raised it, each with the code it points at and how to fix it.

Arguments: optional mode, optional effort level (default `medium`), then a PR number or
URL. With no PR, use the current branch's PR (`gh pr view --json number`). A bare number
means the repo of the current directory.

**Mode:** `update` re-checks an existing review against the PR's new commits (step 9);
`rebuild` builds the page from scratch (steps 1-7); `requests` handles the page's
queued presses (step 7, "`requests` mode"). With no mode: `update` when
`<reviews_dir>/index.json` already has this PR, otherwise a fresh build.

**Rebuild over an existing page asks first**, unless the arguments include `confirmed`
(the review inbox passes `rebuild confirmed` after its own confirmation dialog). Before
doing any work, ask me with AskUserQuestion: "Rebuild replaces this review page's content
with a fresh review. Kept: the page link, your ignores, the GitHub threads it follows.
Lost: fixed/changed history, Go deeper explanations and corrections, edited Post to PR
drafts. Use update instead?" with options Rebuild / Update instead / Cancel. A fresh
build of a PR with no page never asks.

**This skill only reports to me.** Never post comments, reviews, replies or resolutions on
GitHub on your own, never pass `--comment` or `--fix` to /code-review, and don't write draft
replies in chat unless I ask. The one way something reaches the PR is the "Post to PR" box
on the review page (step 7): I press Post to PR, or Approve / Request changes / Comment in
the review box, and you submit exactly the text I sent.

## Files

This skill lives in the pr-review folder at `.claude/skills/custom-code-review/`, next to the
review inbox (`server.py`), `config.json` (gitignored; `config.example.json` shows the
shape) and `reviews/`. Run Claude Code (`claude` or `claude-personal`) inside that folder,
or link the skill into `~/.claude/skills` / `~/.claude-personal/skills` to use it anywhere.

`<skill dir>` below means this skill's base directory (shown when the skill loads).

In this skill's folder:
- `review_config.py`: settings loader. `python3 <skill dir>/review_config.py where <PR URL>`
  prints the PR's account, its GitHub login, the local checkout (`repo_path`), the
  `reviews_dir`, the ticket system, the verify hint, the bot lists, and `right_session`.
- `fetch_feedback.py`: PR metadata plus every BugBot, bot and human comment, as JSON.
- `sync_threads.py`: followed GitHub review threads, as db docs for the page.
- `submit_review.py`: submits my Approve / Request changes / Comment from the review box
  (step 7), only while the PR head still equals the reviewed commit.
- `reference-page.html`: the complete working review page used as the template.
The scripts pick the account's GitHub login by themselves.

Written per review, in `<reviews_dir>/`:
- `<repo-name>-<n>.html`: the page source; `<repo-name>-<n>.threads.json`: which GitHub
  thread shows under which card; `index.json`: PR → page URL and reviewed commit (the review inbox at
  `server.py` in the pr-review folder reads it to link "Review page" and keep reviewed PRs under
  "Following").

## 0. Check the account first

Before anything else, with the PR as a URL:
`python3 <skill dir>/review_config.py where <PR URL>`
- If it exits with "isn't in any account", stop and tell me to add the repo (or its owner) to
  an account in `config.json`.
- If `right_session` is false, stop: this PR belongs to the `<account>` account, so it must
  be reviewed from a Claude Code session using `claude_config_dir` (work: `claude`, personal:
  `claude-personal`). Reviewing it here would send its code and publish its page to the
  wrong claude.ai account. Say exactly that and do nothing else.
- Keep the output: `repo_path`, `reviews_dir`, `ticket`, `verify_hint` and the bot lists are
  used below. Every `index.json` entry gets `"account": "<account>"`.

## 1. Start /code-review first

It is the slow part, so launch it before anything else: call the Skill tool with
`skill: "code-review"` and `args: "<level> <PR>"`. It runs in the background and reports
back as a message; keep working while it runs, and wait for its report before step 5.
Don't run your own reviewer agents in parallel; /code-review is the review.

## 2. Gather context while it runs

```bash
python3 <skill dir>/fetch_feedback.py <PR> [--repo owner/name]
```

Prints JSON: title, description, ticket id from the title, size, files, head sha, inline
`threads` and `general` reviews/comments, each tagged `source`: `bugbot`, `bot` or `human`.
Bots listed in `noise_logins` in the config are already dropped.

- **Ticket:** if `ticket` is set, read it from the system named in `ticket_system` (from step 0's `ticket`)
  (`linear`: the Linear MCP `get_issue`, plus `list_comments` when the description is thin;
  `github`: `gh issue view`). With `none`, rely on the PR description. The ticket is where the problem lives;
  the PR description is where the solution lives.
- **Code at the PR head:** read files without touching the working tree:
  `git -C <repo_path> fetch origin <head>` then `git -C <repo_path> show FETCH_HEAD:<path>`
  (`repo_path` from step 0, so it works from any folder; with no `repo_path`, use the PR's
  files through `gh api`). If you put the sha in a shell
  variable, write `"${S}:<path>"`: in zsh `$S:a...` is a path modifier and breaks the ref. For the diff:
  `gh pr diff <PR> -R <repo>`. For callers and related code, grep on master
  (`git -C <repo_path> grep <symbol> origin/<base>`) and in `FETCH_HEAD`.
- **Stacked PRs:** if `base` isn't `master`, say so, and review only this PR's diff.

## 3. Understand the PR

**Reader:** write the page for a technical manager or architect: someone who reads
architecture and data flow, not code. Don't assume I know how the area works today, or even
that the subsystem exists. Before judging anything, work out from ticket, description, diff
and the code on master:
- **Start here (zero context):** the subsystem the PR is built on, explained as if I have
  never heard of it: what it is for in one sentence, what its records mean in everyday
  words, **where its data is stored** (the tables, the columns that matter, any running
  totals), **how a record gets written** end to end (the real event → the code path →
  the row, numbered), and how one is undone or corrected. Read the pack or module's
  models, public API and schema for this, not only the files the PR touches. Test it:
  could I follow the findings with only this section in my head? If a
  finding needs a concept (a place, a state, a pool, an IOU account), it belongs here.
- **Worked example:** one concrete scenario with real-looking numbers (dollars, counts),
  shown as a small table of the records or balances before and after the PR's code runs.
  Reuse the same numbers in the findings' examples so I only learn one story.
- **Background:** how this part of the system works today, before the PR: what the
  pieces are, who calls whom, why it exists. Read the code on the base branch and any AGENTS.md / CLAUDE.md
  near it; this is where most of my missing context is.
- **Terms:** every name or piece of jargon the report will use that isn't plain for this stack:
  domain words (replay, stream, hold), the codebase's own names
  (`Billing::OutboxWriter`, "order services", "origin"), and patterns (transactional outbox,
  compatibility view). Define each from the code, not from general knowledge. Then pick the plain
  business name the page will use for each; the code name only appears in Technical detail.
- **Problem:** what is wrong or missing today, and who feels it. Concrete, not "improves X".
- **Fix:** how the change solves it: the mechanism, the main moving parts, the files that
  carry it. Mention migrations, flags, backfills and deploy ordering if present.
- **Not in scope:** what the PR deliberately leaves for later, if the ticket or description says.

## 4. Check what others already raised

For each BugBot/bot/human thread, read the code it points at (at the head sha) and decide:
- **Still valid** — the problem exists at head.
- **Fixed** — a later commit addressed it (the thread may still be open).
- **Disagree** — the claim is wrong; say why with code.
Resolved threads: one line each unless the fix looks wrong.

## 5. Verify /code-review's findings

/code-review doesn't re-verify. For each finding, open the code at head and mark it:
- **Confirmed** — you can see the failure in the code; show it.
- **Plausible** — depends on runtime/data you can't see; say what would settle it.
- **Rejected** — wrong; drop it from the main list and give one line in "Dropped".

Line numbers from /code-review may be diff positions, not file lines; locate the real
`path:line` before quoting.

Then dedupe: a /code-review finding that matches an existing thread (same code, same
failure) goes under the earlier raiser with "also found by /code-review", not twice.

## 6. Report as a private artifact

The report is an Artifact page, not chat text. Before writing it, load the `artifact-design`
skill (page contract, theming, layout) and the `artifact-diagramming` skill (inline SVG that
works in light and dark). Artifacts are private by default: **never share it, never pass
capabilities that expose it to others, and don't link it from the PR.**

**File and URL.** Write the page to `<reviews_dir>/<repo-name>-<number>.html`. Keep a
map of PR → page in `<reviews_dir>/index.json`:
`{"example-org/storefront#1234": {"url": "https://claude.ai/...", "commit": "<reviewed head sha>", "reviewed_at": "YYYY-MM-DD"}}`
(older entries may be a bare URL string; rewrite them in this shape). Write `commit` after
the page is published. Then, as the very last step of every run that has an index entry
(a build, an update, a rebuild, or an update that stops at "no new commits"), set
`"checked_at"` to the current UTC time (`date -u +%Y-%m-%dT%H:%M:%S+00:00`): the review
inbox treats a `checked_at` later than the run's start as "the run finished". If the PR
already has a URL, read it (`Artifact action: "read"`) and republish to that `url`; otherwise publish new with `icon: "code"`, then save the entry.
Title: `PR <number> review`. Description: the PR title.

**Building the page.** Start from `<skill dir>/reference-page.html`, a
complete working review page (a fictional example PR), never from scratch or memory:
1. Copy it to `<reviews_dir>/<repo-name>-<number>.html`.
2. Keep its `<style>` and every `<script>` IIFE unchanged; they are the working versions of
   all the buttons (Post to PR, review box, Go deeper, Copy prompt, Ignore, quiet-thread
   collapse, GitHub threads, Sync).
3. Edit the one `REVIEW` config block at the top of the `<script>`: `repo`, `number`,
   `commit` (head sha), `branch`, `page` (artifact URL; fill it in after the first publish
   and republish), `source` (the local file path), `me` (my GitHub login).
4. Replace the content: `<title>`, header, sidebar links and counts, Start here, What it
   does, the diagram, every finding card, Dropped, the verdict and the review box text,
   keeping the markup patterns described below (class names and `data-*` attributes the
   scripts read).
5. Publish with `capabilities: {comments: {}, db: {}}`.
When you improve the page's look or behaviour on a real review, port only the improved
`<style>`, scripts and markup patterns back into `reference-page.html`, keeping its
fictional example content. Never copy a real review over it: this repo is public, and
the reference page must not contain any real repo, PR, person, ticket, code or link.

**Page sections, in order:**

**Writing rules for the whole page** (they override anything below that conflicts):
- **Concise.** Straight to the point. Cut background that a finding doesn't need. Budgets:
  Start here ≤200 words plus the example table; What it does ≤3 Fix bullets; each In plain
  words box 4 bullets of ≤35 words; verdict ≤3 sentences.
- **No code words outside Technical detail.** Outside the folded Technical detail, the Post
  to PR drafts and the review box (those go to developers), never write class, method,
  column, flag, event or symbol names, and never lists like "wire_rows: issuer, commission".
  Say what the thing does in plain words ("the step that repays IOUs only looks at issuer
  and commission payouts"). Name a business concept instead of its table ("the ledger",
  "issuer funds", "the IOU account"). Ticket and PR numbers are fine.
- **Diagrams follow the same rule:** every box and arrow label is plain English describing
  the role ("Treasury bookkeeping", "Escrow account", "event"), never a code identifier.

1. **Header:** title, repo · author · head → base · +A −D, F files · links to the PR, the
   ticket and the diff. No verdict here: context comes first.
   **Sidebar:** wrap the page in `<div class="layout">` with a `<nav class="side">` before
   `.wrap`: PR, Diff and ticket links, then "On this page" links to each `<h2 id>`
   (Start here, What it does, Architecture, each findings group with its count, Dropped,
   Verdict). It sticks on the left at 1180px and wider and hides below that, where the
   header links remain. Copy the markup and the `.layout`/`.side` CSS from `reference-page.html`.
2. **Start here** (`<h2 id="start">`, `<section class="start">`): the zero-context primer
   from step 3, in plain words. One short paragraph on what the subsystem is, how its
   records are stored and how a record is written and undone (business terms, no code
   names); a small table of the concepts the findings use (e.g. the accounts money moves
   between, each with a one-line meaning); then the **Example used on this page** as a
   table of balances or records before → after. It replaces a separate Background and
   Key terms list.
3. **What it does:** Problem (1-2 sentences), Fix (≤3 bullets), Watch out for (deploy
   order, stacked PRs, flags; omit if none). Plain words; file paths belong in the
   findings' Technical detail.
4. **Architecture diagram:** inline SVG, before → after, of the parts this PR touches:
   the components/packs/classes/tables involved and how calls or data flow between them.
   Show the old shape and the new shape side by side (or stacked on narrow screens),
   highlight what's new, moved or removed, and mark where each High/Medium finding sits
   with its number so the diagram doubles as a map of the findings. Draw the real
   mechanism from the code you read, not a generic box chart. If the PR is too small for
   an architecture view (a one-file fix), draw the data/control flow of the changed method
   instead. Labels are plain-English roles (see the writing rules), and must make sense to someone who
   read only Start here: no bare letters or symbols (write "the $500 Treasury share", not
   "T"), and never a code-only state name without a short gloss. Draw "this code writes
   these rows" differently from "money/data moves here" (dashed vs solid, labelled in the
   legend), so an arrow from a class into a table is never read as money flowing out of
   the class. Start the caption with one "How to read" sentence (what the columns and
   arrow styles mean) before saying what changed. Keep the caption to 1-2 sentences.
5. **Findings**, three groups, each with a count badge and "None." when empty:
   - **New (from /code-review)**
   - **Already raised by BugBot**: thread link, open/resolved, Still valid | Fixed | Disagree
   - **Already raised by people**: grouped by person, their point in one line first
   **Simple first, detail on demand.** Each card opens with an **In plain words** box,
   written when you build the page from the verified findings: four short bullets in
   everyday language (**What happens**, **Example** using the page's example numbers,
   **Impact today**, **Fix**), no file paths or code names, any term
   defined in a few words:
   `<div class="field plain"><b>In plain words</b><ul><li><strong>What happens:</strong> …</li>…</ul></div>`
   Everything technical below goes inside `<details class="tech"><summary>Technical detail</summary>…</details>`,
   folded by default. The Post to PR box and GitHub thread stay outside it.
   Each finding is a card, ordered by severity: severity badge, verdict
   (Confirmed/Plausible), title, `path:line` linked to the file at the head sha on GitHub
   (`https://github.com/<repo>/blob/<sha>/<path>#L<line>`), the code snippet in a
   monospace block, **What breaks**, **Related code** (linked `path:line` + snippet when it
   matters), **Possible fix** (short code sketch when not obvious). "also found by
   /code-review" as a tag where deduped.
   **Every finding card** (all three groups) gets two buttons as the last child of its
   `<header>`, written in the markup (script-added buttons didn't render in the viewer):
   `<div class="post-actions ask"><button type="button" class="primary" data-ask="send">Go deeper</button><button type="button" data-ask="copy">Copy prompt</button><button type="button" data-ignore>Ignore</button><button type="button" data-expand hidden>Show</button><span class="post-status" role="status"></span></div>`
   Each `<article class="finding">` carries `data-card="<slug of its title>"`, the stable key
   for Ignore. **Ignore** collapses the card to one line with **Un-ignore**; the state lives
   in the page db `ignored` collection (doc id = the card slug), with localStorage as the
   fallback. Copy the last `<script>` IIFE (ignore) and the `article.finding.ignored` CSS
   from `reference-page.html`.
   **Quiet threads collapse by themselves:** a card whose GitHub thread has my comment and
   no reply after it (or is resolved) collapses to one line, "Commented, no reply yet ·
   <title>" or "Resolved · <title>", with **Show** to open it. When someone replies after
   me, it opens again and its title gets "· new reply". This is driven by the `threads`
   db docs, so it only knows about replies as of the last thread sync. The logic lives in
   `markWaiting` inside the threads `<script>` IIFE in `reference-page.html`, with the
   `article.finding.waiting` / `.replied` CSS. Ignored wins over collapsed.
   **BugBot cards start collapsed:** write them as
   `<article class="finding waiting" data-card="…" data-source="bugbot">` with
   `<h3 data-wait-label="BugBot">` and the Show button without `hidden`. Collapsed, they keep
   their severity pill so a High BugBot finding still stands out. They open again when a
   person (not a bot, not me) replies after the last comment, and show "Resolved" once the
   thread is resolved.
   **On a regeneration**, read the `ignored` collection first (`ArtifactData list`) and keep
   the same slug for the same finding so its ignore carries over; leave ignored findings out
   of the verdict and the review box summary, and say so in the verdict ("2 findings you
   ignored aren't counted").
   **Go deeper** sends a go-deeper prompt about that finding to the Claude session
   watching the page (`comments.sendToClaude`, enabled only when `canSendToClaude()` is
   `"available"`); the answer comes back in that comment thread and the card updates
   (step 8). **Copy prompt** copies the same prompt for pasting into Claude Code when no
   session is watching. Its script and the `.ask` CSS come with `reference-page.html` and read `REVIEW`. It
   reads each card's `h3`, `header .pill/.tag`, first `a.path` and the In plain words list.
   **Only cards in "New (from /code-review)"** also get a **Post to PR box** (step 7):
   a textarea prefilled with a comment ready for GitHub, plus Post to PR, Copy and a
   link to the PR's diff. BugBot's and people's findings are already on the PR: no box.
6. **Dropped:** collapsed `<details>`, one line per rejected finding and why.
7. **Verdict:** last, after the findings, 1-2 sentences naming the blocking findings by
   number, styled by outcome (blocking / mergeable with nits / mergeable). Right under it,
   the **review box** (step 7): a textarea prefilled with a review summary that matches
   the verdict, and Request changes / Comment / Approve buttons. Put the button that
   matches the verdict first and make it primary.
8. **Footer:** head sha reviewed, /code-review level, date. Note that nothing goes to GitHub unless I press Post to PR.

Rules: escape all code and comment text before inserting it into HTML. No blockquotes.
Plain language. Balance old and new context: each finding's **What breaks** first says
in one sentence what the code did before (or what the caller expects), then what goes
wrong now. A term not in Start here gets a short plain gloss the first time it appears.
Never introduce a variable, letter or abbreviation (T, R, X, "the share") without defining
it in the same sentence; prefer concrete numbers from the worked example. Don't paste the
whole report into chat.

The same zero-context rule applies to explanations in chat ("I don't understand this PR",
Go deeper answers): start from what the subsystem is and where its data lives, then the
worked example, then the change. If I say I still don't understand, simplify Start here
and the In plain words bullets on the page too, not only the chat answer.

## 7. Post to PR box

There is no GitHub connector, so the page can't post by itself. It sends the comment to
a Claude session watching the page (artifact comment "Send to Claude"), and that session
posts it with `gh`. Copy is the fallback that always works.

**Publishing:** pass `capabilities: {comments: {}, db: {}}` on publish (omit it on later
redeploys to keep it). `comments` carries the Post/Review/Sync requests, `db` holds the
followed GitHub threads. Load the `artifact-capabilities` skill and read its
`comments.d.ts` if you change the script.

**Draft text in each box:** written as I'd write it on GitHub: 2-6 sentences, what
breaks and the suggested fix, inline code in backticks, no severity labels, no "AI"
headers, no restating the file path (the comment sits on the line). Keep under 3000
characters (the send limit is 4 KiB including the header the script adds).

**Box markup**, one per new finding; `data-path` is repo-relative from the repo root,
`data-line` is the file line at the head sha, and it must fall inside one of the PR's diff
hunks (check the `patch` from `gh api repos/<repo>/pulls/<n>/files`): GitHub refuses an
inline comment on any other line, and the fallback general comment loses the file context.
If the finding's line isn't in a hunk, use the nearest changed line in that file.

**Line or range.** A finding about one line gets `data-line` only. A finding about a block
(a missing step in a method, an action, a whole `if`, several related lines) gets a range:
`data-start-line` (first line) plus `data-line` (last line), both in the same diff hunk,
covering the smallest block that shows the problem; e.g. the `run_now` action at lines
14-17 rather than only its last line. Two comments on different aspects of the same code
must not share a single line when one of them is really about the surrounding block. The
script adds `start_line:` to the post request only when `data-start-line` is set:

~~~html
<div class="post" data-path="application/packs/x/y.rb" data-start-line="38" data-line="42">
  <label for="post-<slug>">Comment for the PR</label>
  <textarea id="post-<slug>" maxlength="3000">…draft…</textarea>
  <div class="post-actions"><button type="button" class="primary" data-act="post">Post to PR</button><button type="button" data-act="copy">Copy</button><a href="https://github.com/<repo>/pull/<n>/files" target="_blank" rel="noopener">Open diff</a><span class="post-status" role="status"></span></div>
</div>
~~~

**Script:** comes with `reference-page.html` and reads `REVIEW`. It enables Post only when
`comments.canSendToClaude()` is `"available"`, sends via `comments.sendToClaude` anchored
at the box, shows a reason for every error code, and falls back to Copy. After a send it
waits for the acknowledgement below and marks the box Posted only on `done`. The `.post*`
CSS is in the same file.

**Review box** (one per page, under the verdict):

~~~html
<div class="review-box" data-blocking="true|false">
  <label for="review-body">Submit your review on GitHub</label>
  <textarea id="review-body" maxlength="3000">…summary…</textarea>
  <div class="post-actions">
    <button type="button" data-event="REQUEST_CHANGES" class="primary">Request changes</button>
    <button type="button" data-event="COMMENT">Comment</button>
    <button type="button" data-event="APPROVE">Approve</button>
    <span class="post-status" role="status"></span>
  </div>
  <div class="confirm" hidden>
    <span>This review is marked blocking. Approve anyway?</span>
    <button type="button" data-confirm="yes">Yes, approve</button>
    <button type="button" data-confirm="no">Cancel</button>
  </div>
</div>
~~~

`data-blocking="true"` when the verdict is blocking: Approve then asks in the page before
sending (never `confirm()`, the viewer blocks it). Summary text: blocking → the blocking
findings as a short numbered list, each with its fix; mergeable with nits → one line
approving plus the nits; mergeable → empty or one line. Copy the second `<script>` IIFE
and the `.review-box` CSS from `reference-page.html` (it reads `REVIEW`).

**Page requests live in the page db.** Every Post to PR, review-box or Go deeper press
writes `requests/<id>` in the page db (`{key, text, created_at}`; `text` is the request,
in the formats below). It also wakes a Claude session watching the page when there is one,
with a comment whose first line is `request: <id>`. Local sessions usually can't be woken,
so most requests wait for the inbox's **Process page requests** (`requests` mode below).
The page shows a press as done only through `acks/<id>`, so for every request you handle:
1. **First write**, before any other work: `acks/<id>` = `{"state": "working", "at":
   "<ISO time>"}` (ArtifactData `set`, or the `db_write` tool; whichever this session has).
2. **Last write**: update that doc (pin the version the first write returned) to
   `{"state": "done", "url": "<GitHub URL, if any>"}`, or `{"state": "failed", "error":
   "<one short line>"}` when nothing reached GitHub. Never write `done` unless the post,
   review or card update actually happened.
3. If it came as a comment, reply in its thread with the result and resolve it.

**Never handle a request twice.** Skip any `id` whose ack is `done` or `failed`. A
`working` ack older than 30 minutes means its session died: before redoing a post or a
review, check GitHub for it (my comment with the same body on that path, or my review at
that commit) and, if it's there, just write `done` with its URL.

**`requests` mode** (the inbox's Process page requests, `/custom-code-review requests
<PR>`): load the page `url` from `index.json`, list the `requests` and `acks` collections,
and handle every request without a final ack, oldest first, by its `text`: a "Post this
to GitHub PR …" request, a "Submit a GitHub review on PR …" request, or a "Go deeper on
this finding …" request (step 8, without a comment thread). Then set the entry's
`checked_at` (see "File and URL") so the inbox shows the run finished, and say in chat
what each request became. No requests waiting: say so, set `checked_at`, stop.

**When a "Post this to GitHub PR …" comment arrives** in this session from the page:
1. It's my explicit request to post that exact text; no extra confirmation needed. Post
   the text after `---` verbatim: no edits, no signature.
2. **Always post as a review thread, never a general PR comment**, so replies can be
   followed. Inline at the line:
   `gh api repos/<repo>/pulls/<n>/comments -X POST -F body=@<file> -f commit_id=<commit> -f path=<path> -F line=<line> -f side=RIGHT`
   When the request has a `start_line:`, post it as a range: add
   `-F start_line=<start_line> -f start_side=RIGHT` (both ends must be in the same hunk).
   If GitHub refuses the range, retry as a single line on `line` and say so.
   If GitHub refuses the line ("could not be resolved": not in the diff), post a
   **file-level thread** on the same file instead, same command with `-f subject_type=file`
   and no `line`/`side`, and say so in the reply. Never fall back to `gh pr comment`.
3. **Follow the thread:** add `"<first comment id>": "<textarea id>"` to
   `<reviews_dir>/<repo-name>-<n>.threads.json` and run the thread sync (below) so
   the page shows it under the box.
4. Reply in the artifact comment thread (ArtifactComments tool) with the GitHub comment
   URL, or the error if both failed, then resolve the thread. Nothing else, and no reply
   before this one (no "On it"): the page must never look sent when nothing was.

**When a "Submit a GitHub review on PR …" comment arrives:**
1. Same authority: my explicit request, body verbatim.
2. Don't reply in the comment thread yet (no "On it"): the first reply is the result.
3. Submit with the skill's script, as its own Bash command: no `cd`, `export`, `&&` or
   pipe around it, so the permission rule `setup.sh` adds lets it run in auto mode.
   Pass the body with a heredoc (empty for an empty Approve):
   ~~~bash
   python3 <skill dir>/submit_review.py <repo> <n> <APPROVE|REQUEST_CHANGES|COMMENT> <commit> <<'REVIEW_BODY'
   <body after --- verbatim>
   REVIEW_BODY
   ~~~
   It checks the PR head still equals `<commit>` (exit 3: nothing submitted, reply that new
   commits landed since the review and ask me to re-run or confirm), submits as the repo's
   account, and prints the review URL. Never fall back to a bare `gh pr review`. If I'm the
   PR author, GitHub refuses approve/request changes: reply with that.
4. Reply in the artifact comment thread with the review URL, or the exact error, then
   resolve the thread. If the permission check blocks the command, reply that nothing was
   submitted and that `setup.sh` adds the rule that allows it.

**GitHub threads on the page.** Every comment I post, and every existing BugBot or human
thread on a finding, is followed: the page shows the GitHub thread (all replies, open or
resolved) under its box or card, read live from the page's `threads` db collection.
Each thread panel opens with the code it's attached to, the way GitHub shows it: the file
path and line, then the last lines of the diff hunk with +/− colouring, line numbers and the
commented line marked. `sync_threads.py` stores this as `hunk` and `subject` (`line` or
`file`); a file-level thread shows just the path and "whole file". The rendering is
`hunkBlock` in the threads script of `reference-page.html`.

- Markup: inside each `.post` box, after `.post-actions`, an empty
  `<div class="gh-thread" hidden></div>` (keyed by the box's textarea id); on each BugBot or
  people card, `<div class="gh-thread" data-thread="<slug>" hidden></div>` before
  `</article>`. One sync bar before the first findings `<h2>`:
  `<div class="sync-bar"><span class="sync-status" role="status">GitHub threads: loading…</span><button type="button" class="sync-btn">Sync GitHub threads</button></div>`
- Script and CSS: copy the last `<script>` IIFE (threads) and the `.gh-thread`, `.gh-comment`,
  `.sync-bar` CSS from `reference-page.html` (it reads `REVIEW.me` for my login). It marks a box Posted once its thread exists.
- Map file `<reviews_dir>/<repo-name>-<n>.threads.json`: first comment id → box key.
  When building a page, add every existing thread you list under BugBot/people.

**Thread sync** (after building the page, after each post, and when a "Sync the GitHub
review threads of PR …" comment arrives):
1. `python3 <skill dir>/sync_threads.py <repo> <n> <map file> <tmp dir>`
   writes one JSON doc per followed thread (`c<first comment id>.json`).
2. `ArtifactData list` the `threads` collection for current versions, then one
   `ArtifactData batch` of `set` writes with `file_path` per doc, `if_version` on docs that
   already exist (omit only for new ones).
3. If a sync request came from the page, reply in its comment thread with what changed
   (new replies, resolved threads) and resolve it.

## 8. When I ask to go deeper on a finding

The card already explains it simply, so a **Go deeper** press (an artifact comment
starting "Go deeper on this finding from my /custom-code-review …"), a pasted Copy prompt, or
any "explain this finding more" asks for the real mechanism. From the page, acknowledge it
(`working`, see "Page requests live in the page db"), update the card, republish, then
write `done`. When it came as a comment, also answer in that thread (under 4,000
characters) and resolve it.

1. **Verify before explaining.** Read the code at the reviewed commit and on master, and
   test the claim when it can be tested (a probe in the project's dev environment as the
   config's `verify_hint` describes, callers, the deploy scripts). Never restate the review unchecked.
2. **Explain readably, not densely:** short sections in plain language, terms defined:
   how this part works today, what the PR changes, a step-by-step example with the real
   code, whether you agree and whether severity should change, the fix with code
   including spec changes it forces.
3. **Update the card without being asked:** the verified detail goes into its Technical
   detail section (What breaks, Related code with linked `path:line`, a Verified field
   with probe output, Possible fix); correct the severity tag and the In plain words
   bullets if checking changed them, with a one-line "Correction to the first version: …"
   in What breaks when you were wrong; add one `explained` tag (no variants); update the
   unposted Post to PR draft if it no longer fits; update the verdict, review box and
   diagram marker if whether the PR blocks changed. Republish and say in chat in one line
   what changed on the page.

If I say I still don't understand, go back to simple: fix the In plain words bullets
rather than adding more detail.

## 9. Update mode: the author pushed changes

Goal: keep the same page and its history, and show what changed since the reviewed
commit. Never delete a card.

1. **Load the state.** From `index.json` take the page `url` and the reviewed `commit`
   (`OLD`). `Artifact action: "read"` the page and build on what comes back (merge it into
   `<reviews_dir>/<repo-name>-<n>.html` if they differ). `ArtifactData list` the
   `ignored` and `threads` collections. Get the new head (`NEW`) with
   `gh pr view <n> -R <repo> --json headRefOid`. **Refresh the page script** every run:
   replace the page's `<script>` block with the one in `reference-page.html`, keeping the
   page's own `const REVIEW = {…};` object, so pages built before a template fix get it
   (`node --check` the result). If the template's script uses CSS classes the page lacks,
   copy those rules too. A page file must not start with its own
   `<!doctype html>…<body>` line: the publish adds one, and a second nests the page.
   If `NEW == OLD`: republish the page to its `url` (same `file_path`, no `capabilities`,
   so they carry over), run a thread sync, set the entry's `checked_at` (see "File and URL"), say "no new commits", and
   stop. Don't skip the republish: the page's buttons (Approve, Post to PR, Go deeper, Sync)
   reach only the session that last published it. The session that built the page may have
   ended, and then those presses are accepted ("Sent to Claude") but nothing answers them.
2. **Start /code-review** on the PR (same level as before, default medium) in the
   background, as in step 1. While it runs:
3. **Re-check every existing card** that isn't already fixed, against `NEW` (read the code
   at `NEW`; `git diff OLD..NEW -- <path>` shows what moved):
   - **Fixed:** the problem is gone. Set `data-status="fixed" data-fixed-in="<NEW sha7>"` on
     the `<article>` and a `<span class="tag status-fixed">fixed in <sha7></span>`; the card
     collapses to "Fixed in <sha7> · <title>" by itself. Update its In plain words "Breaks
     anything today?" bullet to say it's fixed.
   - **Still there:** leave it; if the line moved, update the `path:line` links to `NEW`.
   - **Changed:** partly fixed or moved. `<span class="tag status-changed">changed in <sha7></span>`,
     rewrite its plain bullets and Technical detail for the new code.
   Ignored cards: re-check them too, but leave them ignored.
4. **New problems.** When /code-review reports back, verify each finding as in step 5 and
   match it against existing cards (same code, same failure). Matches: skip. The rest go in
   a **New since last review** section (`<h2 id="since">`, placed before "New findings from
   /code-review", sidebar link with its count): normal cards with
   `<span class="tag status-new">new in <sha7></span>`, In plain words, Technical detail, and
   a Post to PR box. The section holds only this update's cards: if it already exists from
   an earlier update, first move its cards, unchanged and with their `new in` tags, to the
   end of "New findings from /code-review", then refill it. If this update finds nothing
   new, remove the section and its sidebar link. Update both sections' sidebar counts.
   Also run `fetch_feedback.py` for BugBot or human threads that appeared
   since `OLD`, and add those to their sections the usual way.
5. **Update the rest of the page:**
   - `REVIEW.commit` and `REVIEW.branch` in the config block, the header "Reviewed at"
     (`<sha7 OLD> → <sha7 NEW>`), and the footer ("Updated to <sha7> on <date>").
   - What it does: one line on what the new commits changed, if it matters.
   - The diagram markers: grey out fixed findings, add markers for new High/Medium ones.
   - Verdict and review box: count only open, non-ignored findings, and lead with the
     change, e.g. "2 fixed, 1 still blocking (1), 1 new". Set `data-blocking` again.
6. **Publish to the same URL**, run a thread sync, then update the `index.json` entry's
   `commit` to `NEW`, `reviewed_at` to today, and `checked_at` to now. If you improved the page's markup or
   scripts along the way, port those changes into `reference-page.html` as in step 5 of
   "Building the page" (fictional content stays; never copy a real review over it).
7. **Chat:** three lines: what got fixed, what's still open, what's new, plus the link.

## 10. Chat reply

Three lines max: the verdict, the count of findings per group, and the artifact link.
