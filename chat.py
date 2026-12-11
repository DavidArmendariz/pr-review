"""The review page's chat: questions about a PR, answered read-only by a reviewer the user picks.

A conversation lives in the page's own data (reviews/<name>.db.json, collection "chat"), so the page
shows it through the same long poll as everything else. Each message is a doc keyed by a sortable id:
{"role": "user"|"assistant", "text", "at", "reviewer", "label", "state": "done"|"pending"|"failed"}.
Answers run one at a time per page, in a thread of the inbox, with the repo checkout as working dir.
"""

import json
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
REVIEW_TEXT_CHARS = 4000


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


def prompt_for(repo, number, commit, page_file, history, question, review_text=""):
    lines = [
        f"You are answering my questions about GitHub pull request https://github.com/{repo}/pull/{number}.",
        f"The working directory is a checkout of {repo}. I reviewed commit {commit}: read the code as it is there "
        f"(`git show {commit}:<path>`, `gh pr diff {number} -R {repo}`, `gh pr view {number} -R {repo}`), "
        "not the checkout's current files, which may be on another branch.",
        f"My review of this PR (findings, verdict, architecture) is the HTML file {page_file}; read it when the "
        "question is about a finding or the verdict.",
        "This is read-only: never edit files, run tests, check out branches or post anything to GitHub.",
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
    lines.append(f"\nMy question: {question}")
    return "\n".join(lines)


class Chat:
    def __init__(self, account_for, env_for):
        self.account_for = account_for
        self.env_for = env_for
        self.lock = threading.Lock()

    def recover(self):
        """Marks answers that were running when the inbox stopped as failed, so the page doesn't wait forever."""
        for name in page_names():
            for message in messages(name):
                if message.get("state") == "pending":
                    page_db.set_doc(name, COLLECTION, message["id"], {
                        **{k: v for k, v in message.items() if k != "id"}, "state": "failed",
                        "text": "The inbox restarted before this answer finished. Ask again."})

    def ask(self, name, question, reviewer, review_text=""):
        question = question.strip()
        if not question or len(question) > MAX_QUESTION:
            raise ChatError(f"a question must be 1 to {MAX_QUESTION} characters")
        if reviewer not in {choice["id"] for choice in reviewers.choices()["enabled"]}:
            raise ChatError("that reviewer isn't enabled in settings")
        repo, number = review_page.meta(name)
        account = self.account_for(repo)
        checkout = account.repos.get(repo) if account else None
        if not checkout:
            raise ChatError(f"no local checkout configured for {repo}")
        entry = review_index().get(f"{repo}#{number}", {})
        commit = entry.get("commit") or "the PR head"
        with self.lock:
            history = messages(name)
            if any(m.get("state") == "pending" for m in history):
                raise ChatError("still answering the last question")
            stamp = time.time_ns()
            now = page_db.now()
            label = reviewers.label_for(reviewer)
            page_db.set_doc(name, COLLECTION, f"{stamp}-1q", {"role": "user", "text": question, "at": now})
            answer_id = f"{stamp}-2a"
            pending = {"role": "assistant", "text": "", "at": now, "reviewer": reviewer, "label": label,
                       "state": "pending"}
            page_db.set_doc(name, COLLECTION, answer_id, pending)
        prompt = prompt_for(repo, number, commit, review_page.source(name), history, question, review_text.strip())
        env = self.env_for(account)
        threading.Thread(target=self.answer, args=(name, answer_id, pending, reviewer, prompt, checkout, env),
                         daemon=True).start()

    def answer(self, name, answer_id, pending, reviewer, prompt, checkout, env):
        started = time.monotonic()
        try:
            text = reviewers.ask(reviewer, prompt, checkout, env, extra_dirs=[review_config.REVIEWS_DIR, review_config.ROOT])
            state = "done"
        except reviewers.ReviewerError as error:
            text, state = str(error), "failed"
        page_db.set_doc(name, COLLECTION, answer_id, {**pending, "text": text, "state": state,
                                                      "seconds": round(time.monotonic() - started)})

    def clear(self, name):
        with self.lock:
            if any(m.get("state") == "pending" for m in messages(name)):
                raise ChatError("wait for the answer before clearing")
            page_db.mutate(name, lambda collections: collections.pop(COLLECTION, None))
