---
name: custom-code-review
description: Personal PR review. Reviews a pull request (with /code-review in Claude Code, or its own review pass in Grok or Codex), collects what BugBot and teammates already said on it, and explains the PR (the problem, how it fixes it, an architecture diagram, a narrated video) plus every finding with code pointers and a possible fix, keeping my findings separate from BugBot's and people's. Reports as a local page the review inbox serves. Use when the user runs /custom-code-review [level] <PR number|URL>, or asks for "my review" / "the full review" of a PR.
argument-hint: "[update|rebuild [confirmed]|requests|opinion|demo] [low|medium|high|xhigh] [reviewer=<engine:model>] <PR number or URL>"
---

# Custom code review

Turn a PR into one read-through: what it does and why, then every finding, sorted by
who raised it, each with the code it points at and how to fix it.

Arguments: optional mode, optional effort level (default `medium`), then a PR number or
URL. With no PR, use the current branch's PR (`gh pr view --json number`). A bare number
means the repo of the current directory.

**Mode:** `update` re-checks an existing review against the PR's new commits (step 9);
`rebuild` builds the page from scratch (steps 1-7); `requests` answers the page's
Go deeper presses (step 7, "`requests` mode"); `opinion` adds a second reviewer's findings
to an existing page (step 11); `demo` records the change running on this machine (step
12). With no mode: `update` when
`<reviews_dir>/index.json` already has this PR, otherwise a fresh build.

**Who is reviewing.** The review inbox passes `reviewer=<engine>:<model>`, for example
`reviewer=grok:gemini-4-neon-high`, and its label in the prompt. Record it as `"reviewer"`
in the `index.json` entry and name it in the page footer. Without one, you are
`claude:<your model>`.

**Claude Code, Grok or Codex.** The inbox runs this skill in any of the three. Some steps
use Claude Code tools; outside Claude Code:
- No `/code-review` skill: do the review pass yourself (step 1).
- No AskUserQuestion: the inbox already confirmed a rebuild, so never ask; never wait for
  an answer, since nobody reads a background run's chat.
- No `artifact-diagramming` skill: write the diagram as inline SVG with `currentColor` and
  the page's CSS variables, so it works in light and dark.
- Run every command yourself; nothing is started for you in the background.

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
the review box, and the review inbox submits exactly the text I sent.

## Files

This skill lives in the pr-review folder at `.agents/skills/custom-code-review/`, next to the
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
- `post_comment.py`: posts one Post to PR box as a review thread (range, then line, then
  file-level).
- `page_db.py`: the page's local data (button presses and their outcomes, followed
  threads, ignores); sessions read and write it through its CLI.
- `review_video.py`: renders the narrated walkthrough video (step 6b).
- `reference-page.html`: the complete working review page used as the template.
The scripts pick the account's GitHub login by themselves.

Written per review, in `<reviews_dir>/`:
- `<repo-name>-<n>.html`: the page source; `<repo-name>-<n>.threads.json`: which GitHub
  thread shows under which card; `<repo-name>-<n>.db.json`: the page's local data
  (`page_db.py`); `index.json`: PR → page URL and reviewed commit (the review inbox at
  `server.py` in the pr-review folder reads it to link "Review page" and keep reviewed PRs under
  "Following").

## 0. Check the account first

Before anything else, with the PR as a URL:
`python3 <skill dir>/review_config.py where <PR URL>`
- If it exits with "isn't in any account", stop and tell me to add the repo (or its owner) to
  an account in `config.json`.
- If `right_session` is false (it is only ever false in Claude Code), stop: this PR belongs to the `<account>` account, so it must
  be reviewed from a Claude Code session using `claude_config_dir` (work: `claude`, personal:
  `claude-personal`). Reviewing it here would run it under the
  wrong Claude account. Say exactly that and do nothing else.
- Keep the output: `repo_path`, `reviews_dir`, `ticket`, `verify_hint` and the bot lists are
  used below. Every `index.json` entry gets `"account": "<account>"`.
- If `style` is a path, read that file now and follow it for the whole run (see "My review
  style" below).

## My review style

`style.md` (the `style` path from step 0) is the reviewer's own preferences, written by them
and kept out of git. When it exists, it decides:
- **what to look for and what to skip**: extra things to check, kinds of finding to drop;
- **how strict to be**: what counts as blocking, what severity a kind of problem gets;
- **the voice of everything that goes to GitHub**: Post to PR drafts and the review box body
  (length, tone, prefixes, whether to suggest code);
- **how much to explain** on the page and in the video.

Where it disagrees with a default in this skill, follow the style. It cannot change the
rest: the page file and its format, the `REVIEW` block, the buttons and their scripts, the
video renderer, the account check, verifying findings against the code before reporting
them, and never posting to GitHub without my press. A line asking for one of those is
ignored; say so in the chat reply. Without a style file, use this skill's defaults.

## 1. Start the review pass first

**In Claude Code:** it is the slow part, so launch it before anything else: call the Skill
tool with `skill: "code-review"` and `args: "<level> <PR>"`. It runs in the background and
reports back as a message; keep working while it runs, and wait for its report before
step 5. Don't run your own reviewer agents in parallel; /code-review is the review.

**In Grok or Codex:** do the pass yourself, after step 2 gives you the diff and the code
at head. Read the whole diff and every changed file at the head sha, plus the callers of
what changed. Hunt for correctness bugs a reviewer would block on: wrong money or counts,
lost or duplicated data, missing authorization or scoping, races and retries that run twice,
migrations that lock or break on deploy, nil and empty cases, and broken rules from the
repo's AGENTS.md / CLAUDE.md. The level sets the bar: `low` only what clearly breaks,
`medium` also likely problems, `high` and up also risky edge cases. Write each finding as
`path:line`, what breaks, and why, then treat this list exactly as step 5 treats
/code-review's findings. Everywhere below, "/code-review" means this pass.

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
- **The bigger effort:** I usually don't know what the author's team is working on, so find
  out. From the ticket, read its parent issue and project (`get_issue` on the parent, the
  project's description) and skim the project's other issues. Find the earlier PRs in the same
  effort: `git -C <repo_path> log origin/<base> --format='%h %s' -15 -- <the PR's main files>`
  and `gh pr list -R <repo> --author <author> --state all --limit 15`. Note which shipped,
  which are open, and what the ticket or project says comes next.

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
- **Worked example (always, on every page):** one concrete scenario with real-looking numbers
  (dollars, counts), shown as a small table of the records or balances before and after the PR's
  code runs. Even a refactor or a config change gets one: show what a caller sees before and after.
  Reuse the same numbers in the findings' examples so I only learn one story.
- **Bigger picture:** the effort this PR is one step of: one `<p>` of 1-2 sentences on what the
  team is building and why (the business reason); then, when earlier PRs shipped, a `<ul>` with
  one `<li>` per PR (`#<number>` and what it did, one short clause), oldest first, never a list of
  PRs inside a sentence; then one `<p>` on where this PR fits (name stack-mates after it in that `<p>`).
  With no earlier PRs, it is a single `<p>`. Say what each earlier PR did from its own title and diff, one clause
  per PR; never fold several PRs into one summary that credits one with another's work. This is what I'm missing most when the PR is someone else's.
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

This is a second pass, not a summary: authors often leave BugBot's comments unanswered, and
I want to know which ones are real so I can insist. Check each with the same care as your
own findings (step 5): read the code at the head sha, follow the callers, and test the
claim when it can be tested. "BugBot said so" proves nothing either way.

For each BugBot/bot/human thread, read the code it points at (at the head sha) and decide:
- **Still valid** — the problem exists at head, and you can name what goes wrong and when.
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

## 6. Report as a local page

The report is an HTML page on this machine, not chat text, and it is never published:
the review inbox serves it at `http://127.0.0.1:8765/review/<repo-name>-<number>` and
answers its buttons. Before drawing the diagram, load the `artifact-diagramming` skill
(inline SVG that works in light and dark). **Never publish it as an artifact, never share
it, and don't link it from the PR.**

**File and index.** Write the page to `<reviews_dir>/<repo-name>-<number>.html`. Keep a
map of PR → reviewed commit in `<reviews_dir>/index.json`:
`{"example-org/storefront#1234": {"commit": "<reviewed head sha>", "reviewed_at": "YYYY-MM-DD", "account": "<account>"}}`
(older entries may carry a claude.ai `url` or be a bare URL string; drop the URL and
rewrite them in this shape). Write `commit` after the page file is saved. Then, as the very last step of every run that has an index entry
(a build, an update, a rebuild, or an update that stops at "no new commits"), set
`"checked_at"` to the current UTC time (`date -u +%Y-%m-%dT%H:%M:%S+00:00`): the review
inbox treats a `checked_at` later than the run's start as "the run finished".
Title: `PR <number> review`.

**Building the page.** Copy `<skill dir>/reference-page.html` whole and edit the copy: its `<title>`, font link and `<style>` block stay, since a page without them shows unstyled. Start from `<skill dir>/reference-page.html`, a
complete working review page (a fictional example PR), never from scratch or memory:
1. Copy it to `<reviews_dir>/<repo-name>-<number>.html`.
2. Keep its `<style>` and every `<script>` IIFE unchanged; they are the working versions of
   all the buttons (Post to PR, review box, Go deeper, Copy prompt, Ignore, quiet-thread
   collapse, GitHub threads, Sync).
3. Edit the one `REVIEW` config block at the top of the `<script>`: `repo`, `number`,
   `commit` (head sha), `branch`, `source` (the local file path), `me` (my GitHub login),
   `summary` (what the PR does in one plain sentence of at most 25 words, no code names; the
   inbox shows it at the top of the page).
4. Replace the content: `<title>`, header, sidebar links and counts, Start here, What it
   does, the diagram, every finding card, Dropped, the verdict and the review box text,
   keeping the markup patterns described below (class names and `data-*` attributes the
   scripts read).
5. Check the scripts still parse (`node --check` on the `<script>` contents).
When you improve the page's look or behaviour on a real review, port only the improved
`<style>`, scripts and markup patterns back into `reference-page.html`, keeping its
fictional example content. Never copy a real review over it: this repo is public, and
the reference page must not contain any real repo, PR, person, ticket, code or link.

**Page sections, in order:**

**How the page is read.** The inbox shows The bigger picture first (the `<p>`, `<ul>` and `<p>` right after
Start here's "The bigger picture" `<h3>`, up to the next heading or table), then a summary (your `summary`, the
verdict's first sentence and the open findings), moves Start here's concepts table (its first
table, before the example) into a Glossary in the sidebar, folds Start here, What this PR changes and the
diagram into one "Background" line, shows each finding as one line until clicked, and hides
groups with no findings. So the reader sees the title of every finding first and opens only
what they need: each title must say the problem on its own, in plain words, in at most 12
words ("Export permission on one deal shows the whole company's account"), and the verdict's
first sentence must stand alone.

**Writing rules for the whole page** (they override anything below that conflicts):
- **Short.** Less is better: if a sentence doesn't change what I'd do, cut it. Budgets:
  Start here ≤200 words plus at most 2 snippets, and its table only when a finding needs the terms; What this PR changes ≤3
  Fix bullets; each In plain words box 3 bullets (**What happens**, **Fix**, **Breaks
  anything today?**) of ≤25 words, plus an **Example** bullet only when the problem can't
  be understood without one; verdict ≤2 sentences, the first one a complete answer.
- **No em dashes** ("—") anywhere: the page, the video, the Post to PR drafts and the review
  box. Use a comma, a colon or a full stop.
- **Don't repeat.** Say each thing once: a point in the verdict isn't restated in the
  summary, a finding's detail isn't repeated in What this PR changes.
- **No code words outside Technical detail.** The exceptions are Start here's snippets and
  What this PR changes' before and after snippets (below), which show the code a name stands for. Outside them, the folded Technical detail, the Post
  to PR drafts and the review box (those go to developers), never write class, method,
  column, flag, event or symbol names, and never lists like "wire_rows: issuer, commission".
  Say what the thing does in plain words ("the step that repays IOUs only looks at issuer
  and commission payouts"). Name a business concept instead of its table ("the ledger",
  "issuer funds", "the IOU account"). Ticket and PR numbers are fine.
- **Diagrams follow the same rule:** every box and arrow label is plain English describing
  the role ("Treasury bookkeeping", "Escrow account", "event"), never a code identifier.

1. **Header:** title, repo, author, head → base, "+A −D in F files", links to the PR, the
   ticket and the diff. No verdict here: context comes first.
   **Sidebar:** wrap the page in `<div class="layout">` with a `<nav class="side">` before
   `.wrap`: PR, Diff and ticket links, then "On this page" links to each `<h2 id>`
   (Start here, What this PR changes, Architecture, each findings group with its count, Dropped,
   Verdict). It sticks on the left at 1180px and wider and hides below that, where the
   header links remain. Copy the markup and the `.layout`/`.side` CSS from `reference-page.html`.
2. **Start here** (`<h2 id="start">`, `<section class="start">`): the zero-context primer
   from step 3, in plain words. First **The bigger picture** (`<h3>`): the effort, the PRs
   before this one and where this one fits, from step 3. Then one short paragraph on what the subsystem is, how its
   records are stored and how a record is written and undone (business terms, no code
   names); a small table of the concepts the findings use (e.g. the accounts money moves
   between, each with a one-line meaning); then the **Example used on this page** (required on every page) as a
   table of balances or records before → after. It replaces a separate Background and
   Key terms list.
   Then **The code before this PR**: 1 or 2 snippets of at most 10 lines each from the
   base branch, the entry point and the piece the PR changes, each after one plain sentence
   saying what it does and linked as `path:line`. Pick the code that makes the rest of the
   page click, not the diff (that's in the findings). Each term the snippets show gets its
   plain name from the table, so the page's plain words map back to code.
3. **What this PR changes** (`<h2 id="what">`): Problem (1-2 sentences), Fix (≤3 bullets), **Before and
   after** (required on every page), Watch out for (deploy order, stacked PRs, flags; omit if none). Plain
   words, except the snippets.
   **Before and after:** 1 or 2 pairs, the lines that carry the change, not whole methods: the changed
   lines plus only the context needed to read them (≤8 lines a side; cut the rest with `# ...`). Each pair is
   `<div class="before-after">` holding two halves, each an `a.path` link then its `<pre><code>`: the before
   half links the base sha (`/blob/<base sha>/<path>#L<n>`), the after half the reviewed head sha. The page
   labels them "Before this PR" and "With this PR" from those links and shows them side by side. Put one
   plain sentence above each pair saying what changed. A new file has no before half: show only the after.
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
   written when you build the page from the verified findings: three short bullets in
   everyday language (**What happens**, **Fix**, **Breaks anything today?**, plus **Example**
   using the page's example numbers only when needed), no file paths or code names, any term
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
   no reply after it (or is resolved) collapses to one line, "Commented, no reply yet:
   <title>" or "Resolved: <title>", with **Show** to open it. When someone replies after
   me, it opens again and its title gets "(new reply)". This is driven by the `threads`
   db docs, so it only knows about replies as of the last thread sync. The logic lives in
   `markWaiting` inside the threads `<script>` IIFE in `reference-page.html`, with the
   `article.finding.waiting` / `.replied` CSS. Ignored wins over collapsed.
   **A BugBot finding you confirmed needs me, so it stays open and gets a reply box.** When
   a BugBot thread is Still valid, unresolved and unanswered by a fix, write its card as
   `<article class="finding" data-card="…" data-source="bugbot" data-status="valid">` (no
   `waiting`, Show button `hidden`), so it shows open and counts in the summary. Give it a
   reply box, placed before its `.gh-thread`:
   `<div class="post" data-reply-to="<id of the thread's first comment>">` with
   `<label for="reply-<slug>">Reply in BugBot's thread</label>`, a
   `<textarea id="reply-<slug>" maxlength="3000">`, and the usual `.post-actions` with the
   primary button labelled **Reply on thread** and an "Open thread" link to the comment.
   The draft is my reply to the author, insisting with evidence: say I checked it against
   the current code and it's real, the concrete case that goes wrong, and the fix, in 2 to
   5 sentences; polite, no "as BugBot said", no severity labels. The inbox posts it as a
   reply in that thread, never as a new comment. The same box goes on a person's thread
   that is Still valid and that the author left unanswered ("Reply in the thread").
   **A thread you Disagree with also gets the reply box**, so I can tell the author it's
   safe to dismiss. Its draft says I checked it and don't think it's a bug, the reason in
   one or two sentences with the code that shows it, and that it can be resolved. Its In
   plain words box uses these three bullets instead of the usual ones: **What BugBot says**
   (or **What <name> says**), **Why I disagree** (the reason itself, with the example's
   numbers, never only "no change needed"), and **What their fix would do**. The card
   still starts collapsed as below.
   Fixed and resolved threads get no box.
   **Other BugBot cards start collapsed:** write them as
   `<article class="finding waiting" data-card="…" data-source="bugbot">` with
   `<h3 data-wait-label="BugBot">` and the Show button without `hidden`. Collapsed, they keep
   their severity pill so a High BugBot finding still stands out. They open again when a
   person (not a bot, not me) replies after the last comment, and show "Resolved" once the
   thread is resolved.
   **On a regeneration**, read the ignores first (`python3 <skill dir>/page_db.py list <repo> <n> ignored`) and keep
   the same slug for the same finding so its ignore carries over; leave ignored findings out
   of the verdict and the review box summary, and say so in the verdict ("2 findings you
   ignored aren't counted").
   **Go deeper** asks about that finding in the page's chat (the inbox routes the button
   there), so the answer arrives in the chat panel and the card itself isn't rewritten;
   step 8's `requests` mode stays for pages opened without the chat. When a chat answer
   changes what my review comment should say, the inbox puts the new text in the review
   box with an Undo. **Copy prompt** copies the same prompt for pasting into Claude Code. Its script
   and the `.ask` CSS come with `reference-page.html` and read `REVIEW`. It
   reads each card's `h3`, `header .pill/.tag`, first `a.path` and the In plain words list.
   **Only cards in "New (from /code-review)"** also get a **Post to PR box** (step 7):
   a textarea prefilled with a comment ready for GitHub, plus Post to PR, Copy and a
   link to the PR's diff. BugBot's and people's findings are already on the PR: no box.
6. **Dropped:** collapsed `<details>`, one line per rejected finding and why.
7. **Verdict:** last, after the findings, 1-2 sentences naming the blocking findings by
   number, styled by outcome (blocking / mergeable with nits / mergeable). Right under it,
   the **review box** (step 7): a textarea prefilled with a review summary that matches
   the verdict, and Request changes / Comment / Approve buttons. Put the button that
   matches the verdict first and make it primary. "Approve, no comment" always sits right after Approve.
8. **Footer:** one sentence with the reviewer, level, head sha and date ("Grok Gemini 4 Neon
   High reviewed commit 3f9c2e1 at medium effort on 1 Jan 2026"). Note that nothing goes to GitHub unless I press Post to PR.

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

## 6b. Narrated video

Every build, rebuild and update gets a short video that walks through the change, so I can
watch it before reading. It is the architecture diagram, revealed one piece at a time, with
a voice explaining each move. The page's `section.video` (from `reference-page.html`) shows
it once it exists.

1. **Scene:** write `<reviews_dir>/<repo-name>-<n>.scene.html`: an HTML fragment (a
   `<style>`, the markup, a `<script>`) for a 1600x900 frame, dark background (`#111418`,
   boxes `#1a1e24` with `#2a3039` borders, text `#e6e9ee`, accent `#6c9cf0`, the inbox's
   colours), bottom 140px
   left empty for the subtitles the player draws there. **Keep it simple enough to read at a
   glance:**
   - **At most 5 boxes.** Merge or drop parts until it fits; the video tells the story,
     it isn't the full architecture.
   - **Each box has one label of 1 to 3 everyday words, at 34px or more** ("The issuer",
     "Export button", "Background job", "CSV file"). No subtitles, no second line, no code
     names, no abbreviations.
   - **Arrows carry no text**, or one word at most. No legend: what the PR adds is simply
     drawn in the accent colour.
   - One idea per step: step `i` lights up the box or arrow the narration is about, and
     everything else is dimmed (not hidden), so the eye always knows where to look.
   Define `window.show = i => {…}` for that. The words that explain go in the caption and
   the voice, not in the boxes. No external images or fonts.
2. **Steps:** write `<reviews_dir>/<repo-name>-<n>.steps.json`: 4 to 8
   `{"caption": "..."}` objects telling the story in order: the bigger picture first (the
   effort this PR is one step of, from Start here, in one sentence), then the problem today, what
   triggers the flow, what each piece does, what the PR changes, the main risk a finding
   points at, and the verdict. One sentence each, at most 20 words, plain words, no code
   names. **The caption is what the voice says, word for word**: there is no separate
   spoken text, so what I read and what I hear always match. Only when the voice would
   mangle a word, add `"pronounce": {"CSV": "C S V", "Reg CF": "Reg C F"}` to that step:
   it respells those words for the voice and changes nothing on screen. Keep the whole
   video under about 60 seconds.
3. **Render:** `python3 <skill dir>/review_video.py <repo> <n>` (add `--force` to redo an
   unchanged scene). It prints `{seconds, steps, voice, has_audio}` and writes
   `<repo-name>-<n>.mp4` plus `<repo-name>-<n>.vtt`, the captions as subtitles the page shows above the player's controls. It skips the render when the scene and steps are unchanged.
4. **Check it:** `has_audio` must be true unless it says the voice is off. If you can read
   images, look at one still (`ffmpeg -ss <seconds/2> -i <mp4> -frames:v 1 /tmp/f.png`): no
   overlapping boxes, no text cut off, the caption readable. Fix the scene and re-render.
   If the render fails, leave the page without a video and say why in chat; never block
   the review on it.
5. **Updates:** edit the scene and steps only where the change or the verdict moved, then
   render again (the fingerprint skips it when nothing changed).

## 7. Post to PR box

I read the page as the review inbox serves it (`http://127.0.0.1:8765/review/<repo-name>-<n>`).
Its buttons talk to the inbox, which posts with `gh` itself: no Claude session is involved
in Post to PR, the review box or Sync. Opened any other way (as a file), the page switches
those buttons off. Copy is the fallback that always works.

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

**Script:** comes with `reference-page.html` and reads `REVIEW`. It enables Post only on
the inbox's copy, saves the press as a request, and marks the box Posted only when the
inbox answers `done` (see "Page requests"). The `.post*` CSS is in the same file.

**Review box** (one per page, under the verdict):

~~~html
<div class="review-box" data-blocking="true|false">
  <label for="review-body">Submit your review on GitHub</label>
  <textarea id="review-body" maxlength="3000">…summary…</textarea>
  <div class="post-actions">
    <button type="button" data-event="REQUEST_CHANGES" class="primary">Request changes</button>
    <button type="button" data-event="COMMENT">Comment</button>
    <button type="button" data-event="APPROVE">Approve</button>
    <button type="button" data-event="APPROVE" data-bare title="Approve on GitHub with no review text">Approve, no comment</button>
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

**Page requests.** Every Post to PR, review-box or Go deeper press saves
`requests/<id>` (`{key, text, created_at}`) in the page's local data, and the page shows
the press as done only through `acks/<id>` (`working`, then `done` with a URL or `failed`
with a one-line error). The inbox (`review_page.py` in the pr-review folder) answers them:
- **Post to PR:** `post_comment.py`, always a review thread, never a general PR comment:
  the line range, else the single line, else a file-level thread when the line isn't in
  the diff. It then adds `"<first comment id>": "<textarea id>"` to the map file and syncs
  the threads.
- **Review box:** `submit_review.py`, which refuses when the PR head moved past the
  reviewed commit, or when I'm the PR author.
- **Go deeper:** the inbox writes `working` and starts a session in `requests` mode.

**`requests` mode** (`/custom-code-review requests <PR>`, started by the inbox):
1. `python3 <skill dir>/page_db.py pending <repo> <n>` lists the requests with no final
   ack, oldest first. Handle only those whose `text` starts "Go deeper on this finding":
   the inbox owns the rest.
2. For each: do step 8, then `python3 <skill dir>/page_db.py ack <repo> <n> <id> done`,
   or `… ack <repo> <n> <id> failed <one short line>` when the card wasn't updated. Never
   write `done` unless the card update was saved to the page file.
3. Set the entry's `checked_at` (see "File and URL") so the inbox shows the run finished,
   and say in chat what each request became. No requests waiting: say so, set
   `checked_at`, stop.

**GitHub threads on the page.** Every comment I post, and every existing BugBot or human
thread on a finding, is followed: the page shows the GitHub thread (all replies, open or
resolved) under its box or card, read live from the `threads` collection of the page's
local data.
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

**Thread sync** (after building or updating the page): `python3 <skill dir>/page_db.py
sync <repo> <n>`. The inbox runs the same sync when I open the page, press Sync, or post.

## 8. When I ask to go deeper on a finding

The card already explains it simply, so a **Go deeper** press (a request starting "Go
deeper on this finding from my /custom-code-review …", handled in `requests` mode), a
pasted Copy prompt, or any "explain this finding more" asks for the real mechanism. Update
the card in the page file, and for a request write its `done` ack last.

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
   diagram marker if whether the PR blocks changed. Save the page file and say in chat in
   one line what changed on the page.

If I say I still don't understand, go back to simple: fix the In plain words bullets
rather than adding more detail.

## 9. Update mode: the author pushed changes

Goal: keep the same page and its history, and show what changed since the reviewed
commit. Never delete a card.

1. **Load the state.** From `index.json` take the reviewed `commit` (`OLD`), and build on
   the page file `<reviews_dir>/<repo-name>-<n>.html`. Read the ignores and threads
   (`page_db.py list <repo> <n> ignored`, then `threads`). Get the new head (`NEW`) with
   `gh pr view <n> -R <repo> --json headRefOid`. **Refresh the page script** every run:
   replace the page's `<script>` block with the one in `reference-page.html`, keeping the
   page's own `const REVIEW = {…};` object (add a `summary` to it if it has none), so pages built before a template fix get it
   (`node --check` the result). If the template's script uses CSS classes the page lacks,
   copy those rules too.
   If `NEW == OLD`: save the refreshed page, and if `<reviews_dir>/<repo-name>-<n>.mp4` doesn't
   exist yet, make the video now (step 6b) from the page as it stands. Then run a thread
   sync, set the entry's `checked_at` (see "File and URL"), say "no new commits", and stop.
2. **Start /code-review** on the PR (same level as before, default medium) in the
   background, as in step 1. While it runs:
3. **Re-check every existing card** that isn't already fixed, against `NEW` (read the code
   at `NEW`; `git diff OLD..NEW -- <path>` shows what moved):
   - **Fixed:** the problem is gone. Set `data-status="fixed" data-fixed-in="<NEW sha7>"` on
     the `<article>` and a `<span class="tag status-fixed">fixed in <sha7></span>`; the card
     collapses by itself, with that tag in front of its title. It is the card's only status tag: remove any
     "Fixed" or "resolved" tag, since "fixed in" already says both. When the fix lives in a later PR of the stack
     instead, the card keeps `data-status="valid"` and gets one tag, `<span class="tag">fixed later in #<number></span>`,
     with no "Still valid at head" or "resolved on GitHub" tag beside it. Update its In plain words "Breaks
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
   - What this PR changes: one line on what the new commits changed, if it matters.
   - The diagram markers: grey out fixed findings, add markers for new High/Medium ones.
   - Verdict and review box: count only open, non-ignored findings, and lead with the
     change, e.g. "2 fixed, 1 still blocking (1), 1 new". Set `data-blocking` again.
6. **Video:** update the scene and steps for what the new commits changed and render it
   again (step 6b).
7. **Save the page file**, run a thread sync, then update the `index.json` entry's
   `commit` to `NEW`, `reviewed_at` to today, and `checked_at` to now. If you improved the page's markup or
   scripts along the way, port those changes into `reference-page.html` as in step 5 of
   "Building the page" (fictional content stays; never copy a real review over it).
8. **Chat:** three lines: what got fixed, what's still open, what's new, plus the page's
   inbox link.

## 10. Chat reply

Three lines max: the verdict, the count of findings per group, and the page's inbox link
(`http://127.0.0.1:8765/review/<repo-name>-<n>`).

## 11. Second opinion (`opinion` mode)

The inbox's **Second opinion** starts this mode with another reviewer than the one that
built the page (`reviewer=` names you). Goal: an independent check of the same commit,
added to the existing page. Never rewrite or delete the first reviewer's cards.

1. Step 0, then load `index.json` and the page file `<reviews_dir>/<repo-name>-<n>.html`.
   Review the commit in `REVIEW.commit` (the reviewed commit), not a newer head: fetch it
   and read the code there.
2. **Review on your own first:** do the review pass from step 1 (in Claude Code, run
   /code-review) and verify every finding as in step 5, before reading the page's
   findings, so their framing doesn't steer you.
3. **Compare with the page.** For each of your confirmed or plausible findings:
   - **Already on the page** (same code, same failure): add a tag to that card,
     `<span class="tag">also found by <reviewer label></span>`, and nothing else.
   - **Disagree with a card** (you can show from the code that it's wrong): add one line at
     the end of that card's What breaks, "Second opinion (<reviewer label>): …", with the
     code that shows it. Don't change its severity or the verdict yourself.
   - **New:** add it as a normal card (In plain words, Technical detail, Post to PR box) in
     a section `<h2 id="opinion-<engine>">Second opinion: <reviewer label> <span class="count">N</span></h2>`
     placed before "Dropped", with a sidebar link and count. A later opinion from the same
     reviewer replaces that section's cards.
4. Add one sentence to the verdict naming the opinion and what it changed ("A second opinion
   from Codex GPT-6-Luna agrees on 2 findings and adds 1 Medium"). If a new finding is
   blocking, say so there and set `data-blocking` again.
5. Save the page file, append `{"reviewer": "<id>", "at": "<UTC ISO time>", "new": N,
   "agreed": M}` to the entry's `"opinions"` list in `index.json`, and set `checked_at`.
   No video in this mode.
6. **Chat:** one line: agreed, disagreed and new counts, plus the page's inbox link.

## 12. Demo video (`demo` mode)

The inbox's **Record demo** starts this mode. Goal: prove the change works by running the
PR's code on this machine and recording it, as a second video under the walkthrough. It
needs an existing page; it doesn't review anything and doesn't rewrite the page.

Every run ends by writing `<reviews_dir>/<repo-name>-<n>.demo.json`, which the inbox shows
on the page:
`{"status": "recorded" | "failed" | "skipped", "commit": "<sha recorded>", "recorded_at":
"<UTC ISO time>", "title": "<what the video shows, one plain sentence>", "checks":
[{"text": "<a result the video proves, plain words>", "ok": true}], "left_out": "<what
couldn't be shown and why, or omit>", "reason": "<why there is no video, for skipped>"}`

1. Step 0, then read the page's `REVIEW.commit` and the PR's head. Record the head commit.
2. **Can it be shown?** Skip (status `skipped`, with the reason in one plain sentence) when
   the PR changes nothing a person can see or call (a refactor, a migration alone, CI), or
   when `demo_hint` from step 0 is empty and the repo's own agent instructions don't say
   how to run it in an isolated copy.
3. **Isolated copy, never my checkout.** I work in `repo_path`: don't switch its branch,
   don't start, stop or restart its app, and don't touch its database. Follow `demo_hint`
   and the repo's agent instructions to get a separate copy on the PR's head, with its own
   app and data, and check `git rev-parse HEAD` there equals the head sha. If it can't be
   started (no memory, a missing login, a failing boot) after one retry, skip with that
   reason.
4. **One flow, the main happy path**: a user doing what the PR is for, with valid input,
   ending in success, in 4 to 8 steps and under about 90 seconds. Add a second flow only
   for a clearly different screen or role. No error cases; the tests cover those.
5. **Made-up data only.** Create what the flow needs through the app's own screens or
   services in the copy, with obviously fake names. Never show or use a real person's
   data. Turn on any feature switch the flow needs in the copy only.
   **Never invent an id for an outside service** (a payment account, a bank account, a
   file in someone's storage): the app will call that service with it and fail. Create the
   outside record through the app's own flow in the service's test mode; if that isn't
   possible unattended, end the flow before the step that needs it and name that step in
   `left_out`.
6. **Record a real browser** driving the copy (Playwright in a scratch folder outside the
   repo; when the repo has its own demo-recording skill, use its helpers and layout, but
   stop before anything that posts to the PR or waits for me). Check every expected result
   in code and list each in `checks`. A check that fails is the point of the demo: keep
   recording, set its `ok` to false and the status to `failed`.
   **The last screen decides.** The flow's end result (the file, the saved record, the
   success state) is itself a check. If the video ends on an error, a "Failed" badge or a
   failure message, that check is `ok: false` and the status is `failed`, whatever the
   cause, even a limit of the local setup. Never call a flow verified when its last screen
   shows a failure. When you believe the local setup caused it, find the error in the
   copy's logs and quote it in `left_out`; without that evidence, say the cause is unknown.
7. **Nothing that needs me.** Never wait for a sign-in or an answer. Leave out any part
   that needs my login to another service and name it in `left_out`.
8. Save one H.264 MP4 (flows joined) as `<reviews_dir>/<repo-name>-<n>.demo.mp4`. Look at a
   middle and a last frame before finishing: no error page, no login screen, no real names.
9. **A failed check becomes a finding** unless the logs show the local setup caused it: add it as a card in the page's New findings group
   (step 6 markup, with a Post to PR box) and one sentence in the verdict. Otherwise leave
   the page file alone.
10. **Clean up:** stop what you started, as `demo_hint` says. Post nothing to GitHub. Set
    `checked_at` in `index.json`.
11. **Chat:** one line: recorded, failed (which check) or skipped (why), plus the page link.
