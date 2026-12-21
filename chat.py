"""The review page's chat: questions about a PR, answered read-only by a reviewer the user picks.

A conversation lives in the page's own data (reviews/<name>.db.json, collection "chat"), so the page
shows it through the same long poll as everything else. Each message is a doc keyed by a sortable id:
{"role": "user"|"assistant", "text", "at", "reviewer", "label", "state": "done"|"pending"|"failed"}.
Answers run one at a time per page, in a thread of the inbox, with the repo checkout as working dir. A question
asked while one is being answered waits as a user doc with "state": "queued" (and its reviewer and review
text), and is asked when the answer before it finishes.
"""

import html
import json
import re
import threading
import time

import page_db
import review_config
import review_page
import reviewers

COLLECTION = "chat"
MAX_QUESTION = 4000
HISTORY_TURNS = 10
HISTORY_CHARS = 2500
STACK_TURNS = 6
STACK_CHARS = 1200
REVIEW_TEXT_CHARS = 4000
DROP_HEADING = "Drop findings"
CARD_RE = re.compile(r'<article[^>]*\bdata-card="([^"]+)"[^>]*>.*?<h3[^>]*>(.*?)</h3>', re.S)
DROP_RE = re.compile(r"\n*\**" + DROP_HEADING + r"\**:?\s*\n+```[^\n]*\n(.*?)```\s*", re.S | re.I)


class ChatError(Exception):
    pass


def page_names():
    return [path.name[:-len(".db.json")] for path in review_config.REVIEWS_DIR.glob("*.db.json")]


def review_index():
    try:
        return json.loads((review_config.REVIEWS_DIR / "index.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def messages(name):
    docs = page_db.load(name)["collections"].get(COLLECTION, {})
    return [{"id": key, **docs[key]} for key in sorted(docs)]


def cards(page_file):
    """The page's finding cards, card id -> title, as Ignore keys them."""
    found = {}
    for card, title in CARD_RE.findall(page_file.read_text()):
        found.setdefault(card, html.unescape(re.sub(r"<[^>]+>", "", title)).strip())
    return found


def drop_findings(name, text):
    """Ignores the cards an answer lists under "Drop findings", the same doc the Ignore button writes,
    and swaps that block for a line saying what was ignored."""
    match = DROP_RE.search(text)
    if not match:
        return text
    known = cards(review_page.source(name))
    dropped = [card for card in dict.fromkeys(match.group(1).split()) if card in known]
    for card in dropped:
        page_db.set_doc(name, "ignored", card, {"title": known[card], "at": page_db.now()})
    note = ("Ignored on the page: " + "; ".join(known[card] for card in dropped) + "."
            if dropped else "No finding on the page matched, so nothing was ignored.")
    return (text[:match.start()].rstrip() + "\n\n_" + note + "_\n" + text[match.end():]).strip()


def prompt_for(repo, number, commit, page_file, history, question, review_text="", stack_chats=()):
    lines = [
        f"You are answering my questions about GitHub pull request https://github.com/{repo}/pull/{number}.",
        f"The working directory is a checkout of {repo}. I reviewed commit {commit}: read the code as it is there "
        f"(`git show {commit}:<path>`, `gh pr diff {number} -R {repo}`, `gh pr view {number} -R {repo}`), "
        "not the checkout's current files, which may be on another branch.",
        f"My review of this PR (findings, verdict, architecture) is the HTML file {page_file}; read it when the "
        "question is about a finding or the verdict.",
        "Never edit files, run tests, check out branches or post anything to GitHub yourself.",
        "Answer briefly and directly in Markdown, lead with the answer, and point at code as `path:line` "
        "with a short snippet when it helps. Say so when you aren't sure.",
    ]
    style = review_config.STYLE_FILE
    if style.is_file() and style.read_text().strip():
        lines.append(f"My review preferences are in {style}; read it and match its voice and what I care about.")
    if review_text:
        lines.append("\nThe review comment I'm about to submit on GitHub with my verdict is, between the lines:\n---\n"
                     f"{review_text[:REVIEW_TEXT_CHARS]}\n---")
        lines.append("If what you find changes what that comment should say (a finding turns out wrong, more or less "
                     "serious, already handled, or there is a new one), end your answer with the heading "
                     "**Updated review comment** followed by one fenced code block holding the full new comment: my "
                     "voice, the same format, no em dashes. If nothing in it needs to change, leave that section out.")
    if history:
        lines.append("\nThe conversation so far:")
        for message in history[-HISTORY_TURNS:]:
            who = "Me" if message["role"] == "user" else "You"
            lines.append(f"{who}: {message['text'][:HISTORY_CHARS]}")
    if stack_chats:
        lines.append("\nThis PR is in a stack. What I said in the chats of the other PRs in it; my decisions there "
                     "(what's deprecated, what I dropped and why) hold here too unless this PR is different:")
        for other, chat in stack_chats:
            lines.append(f"On #{other}:")
            for message in chat[-STACK_TURNS:]:
                who = "Me" if message["role"] == "user" else "You"
                lines.append(f"{who}: {message['text'][:STACK_CHARS]}")
    findings = cards(page_file)
    if findings:
        lines.append("\nThe findings on the page, as card id: title:\n" +
                     "\n".join(f"- {card}: {title}" for card, title in findings.items()))
        lines.append(f"Answer format rule: when I ask to drop, ignore or dismiss findings, or agree that one is "
                     f"wrong, end your answer with the heading **{DROP_HEADING}** followed by one fenced code block "
                     "listing their card ids, one per line. This block is only text in your answer, not an edit, so "
                     "plan or read-only mode allows it: the page that shows your answer reads the block and ignores "
                     "those cards itself. So say the findings are dropped, and don't tell me to click Ignore, edit the "
                     "HTML or use another session, even if earlier answers did. Never list a finding I didn't ask to "
                     "drop.")
    lines.append(f"\nMy question: {question}")
    return "\n".join(lines)


class Chat:
    def __init__(self, account_for, env_for, stack_mates):
        self.account_for = account_for
        self.env_for = env_for
        self.stack_mates = stack_mates
        self.lock = threading.Lock()

    def recover(self):
        """Marks answers that were running when the inbox stopped as failed, so the page doesn't wait forever,
        then asks the questions that were waiting behind them."""
        for name in page_names():
            for message in messages(name):
                if message.get("state") == "pending":
                    page_db.set_doc(name, COLLECTION, message["id"], {
                        **{k: v for k, v in message.items() if k != "id"}, "state": "failed",
                        "text": "The inbox restarted before this answer finished. Ask again."})
            self.ask_next(name)

    def stack_chats(self, repo, number):
        """The finished chats of the other PRs in this PR's stack, bottom to tip, as (number, messages)."""
        mates = self.stack_mates(f"{repo}#{number}")
        if not mates:
            return []
        names = {}
        for name in page_names():
            try:
                names[review_page.meta(name)] = name
            except review_page.UnknownPageError:
                continue
        found = []
        for key in mates:
            other_repo, _, other = key.rpartition("#")
            name = names.get((other_repo, int(other)))
            chat = [m for m in messages(name) if m["role"] == "user" or m.get("state") == "done"] if name else []
            if chat:
                found.append((int(other), chat))
        return found

    def checkout_for(self, name):
        repo, number = review_page.meta(name)
        account = self.account_for(repo)
        checkout = account.repos.get(repo) if account else None
        if not checkout:
            raise ChatError(f"no local checkout configured for {repo}")
        return repo, number, account, checkout

    def ask(self, name, question, reviewer, review_text=""):
        question = question.strip()
        if not question or len(question) > MAX_QUESTION:
            raise ChatError(f"a question must be 1 to {MAX_QUESTION} characters")
        if reviewer not in {choice["id"] for choice in reviewers.choices()["enabled"]}:
            raise ChatError("that reviewer isn't enabled in settings")
        self.checkout_for(name)
        with self.lock:
            history = messages(name)
            stamp = time.time_ns()
            question_doc = {"role": "user", "text": question, "at": page_db.now()}
            if any(m.get("state") in ("pending", "queued") for m in history):
                page_db.set_doc(name, COLLECTION, f"{stamp}-1q", {**question_doc, "state": "queued",
                                                                  "reviewer": reviewer, "review_text": review_text})
                return
            page_db.set_doc(name, COLLECTION, f"{stamp}-1q", question_doc)
            self.start(name, stamp, history, question, reviewer, review_text)

    def start(self, name, stamp, history, question, reviewer, review_text):
        """Starts answering a question already in the conversation. Called with the lock held."""
        repo, number, account, checkout = self.checkout_for(name)
        commit = review_index().get(f"{repo}#{number}", {}).get("commit") or "the PR head"
        answer_id = f"{stamp}-2a"
        stack_chats = self.stack_chats(repo, number)
        pending = {"role": "assistant", "text": "", "at": page_db.now(), "reviewer": reviewer,
                   "label": reviewers.label_for(reviewer), "state": "pending",
                   "stack": [other for other, _ in stack_chats]}
        page_db.set_doc(name, COLLECTION, answer_id, pending)
        prompt = prompt_for(repo, number, commit, review_page.source(name), history, question, review_text.strip(),
                            stack_chats)
        threading.Thread(target=self.answer, args=(name, answer_id, pending, reviewer, prompt, checkout,
                                                   self.env_for(account)), daemon=True).start()

    def ask_next(self, name):
        with self.lock:
            history = messages(name)
            if any(m.get("state") == "pending" for m in history):
                return
            queued = next((m for m in history if m.get("state") == "queued"), None)
            if not queued:
                return
            page_db.set_doc(name, COLLECTION, queued["id"], {"role": "user", "text": queued["text"], "at": queued["at"]})
            stamp = queued["id"].partition("-")[0]
            earlier = [m for m in history if m["id"] < queued["id"]]
            try:
                self.start(name, stamp, earlier, queued["text"], queued["reviewer"], queued.get("review_text", ""))
            except ChatError as error:
                page_db.set_doc(name, COLLECTION, f"{stamp}-2a", {"role": "assistant", "text": str(error),
                                                                 "at": page_db.now(), "state": "failed"})
                failed = True
            else:
                failed = False
        if failed:
            self.ask_next(name)

    def answer(self, name, answer_id, pending, reviewer, prompt, checkout, env):
        started = time.monotonic()
        try:
            text = reviewers.ask(reviewer, prompt, checkout, env)
            text = drop_findings(name, text)
            state = "done"
        except reviewers.ReviewerError as error:
            text, state = str(error), "failed"
        page_db.set_doc(name, COLLECTION, answer_id, {**pending, "text": text, "state": state,
                                                      "seconds": round(time.monotonic() - started)})
        self.ask_next(name)

    def rewind(self, name, message_id):
        """Removes one of your questions and everything after it, so the next question sees only what came before."""
        with self.lock:
            history = messages(name)
            if any(m.get("state") in ("pending", "queued") for m in history):
                raise ChatError("wait for the answers before rewinding")
            if not any(m["id"] == message_id and m.get("role") == "user" for m in history):
                raise ChatError("that question is no longer in the conversation")
            docs = [m["id"] for m in history if m["id"] >= message_id]
            page_db.mutate(name, lambda collections: [collections.get(COLLECTION, {}).pop(doc, None) for doc in docs])

    def clear(self, name):
        with self.lock:
            if any(m.get("state") in ("pending", "queued") for m in messages(name)):
                raise ChatError("wait for the answers before clearing")
            page_db.mutate(name, lambda collections: collections.pop(COLLECTION, None))
