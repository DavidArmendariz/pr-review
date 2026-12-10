"""Serves a review page from the inbox and answers its buttons, with no Claude session in between.

The page file in reviews/ is the one the skill publishes to claude.ai. Served from here it
gets a small script that stands in for claude.ai's page services (`window.claude`): the
page's db calls read and write reviews/<name>.db.json through this server. A press arrives
as requests/<id>; its outcome goes back as acks/<id>, which the page is watching.
  Post to PR                         post_comment.py, then the thread is followed and synced
  Approve / Comment / Request changes  submit_review.py
  Sync GitHub threads                sync_threads.py
  Go deeper                          a background Claude session in the skill's requests mode
"""

import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL_DIR = HERE / ".agents" / "skills" / "custom-code-review"
sys.path.insert(0, str(SKILL_DIR))
import page_db  # noqa: E402
import post_comment  # noqa: E402
import review_config  # noqa: E402

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REVIEW_BLOCK_RE = re.compile(r"const REVIEW = \{(.*?)\};", re.S)
FIELD_RE = re.compile(r"^(\w+): (.*)$", re.M)
EVENTS = ("APPROVE", "REQUEST_CHANGES", "COMMENT")
LONG_POLL_SECONDS = 20
SYNC_ON_OPEN_EVERY = 60
ASK_CHECK_SECONDS = 20
ASK_MAX_SESSIONS = 2
WORKER_ERRORS = (RuntimeError, OSError, ValueError, KeyError, subprocess.TimeoutExpired, post_comment.PostError,
                 review_config.UnknownRepoError)
RESTARTED = "The inbox restarted before this finished. Check the PR on GitHub, then press again if it isn't there."

WRAPPER = ('<!doctype html><html><head><meta charset="utf-8">'
           '<meta name="viewport" content="width=device-width,initial-scale=1">'
           "<style>body{margin:0}[hidden]:not([hidden=until-found i]){display:none!important}</style>")

SHIM = r"""<script>
// Stands in for claude.ai's page services: the same db and comments calls, answered by the inbox.
window.claude = (function () {
  const base = "/api/page/" + __NAME__;
  const subs = new Set();
  let state = null;
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  function failure(code, text) { const error = new Error(text); error.code = code; return error; }

  function adopt(next) {
    if (state && state.v === next.v) return;
    state = next;
    Array.from(subs).forEach(fire => { try { fire(); } catch (error) { console.error(error); } });
  }
  async function send(path, body) {
    let response;
    try {
      response = await fetch(base + path, { method: "POST", headers: { "Content-Type": "application/json", "X-PR-Review": "1" }, body: JSON.stringify(body) });
    } catch (error) {
      throw failure("inbox_down", "the inbox isn't running");
    }
    if (!response.ok) throw failure("inbox_" + response.status, "the inbox answered " + response.status);
    const next = await response.json();
    if (next.collections) adopt(next);
  }
  async function pull(wait) {
    const response = await fetch(base + "/db?since=" + (wait && state ? state.v : ""), { cache: "no-store" });
    if (!response.ok) throw failure("inbox_" + response.status, "the inbox answered " + response.status);
    adopt(await response.json());
  }
  // One waiting request per visible tab: a browser allows six connections to the inbox in all.
  async function follow() {
    for (;;) {
      if (document.hidden) {
        await new Promise(resolve => document.addEventListener("visibilitychange", resolve, { once: true }));
        continue;
      }
      try { await pull(true); } catch (error) { await sleep(3000); }
    }
  }
  const ready = pull(false)
    .catch(error => { console.error(error); state = { v: "", collections: {} }; })
    .then(() => { follow(); });

  function subscribe(read, callback) {
    let last;
    const fire = () => {
      const value = read();
      const seen = JSON.stringify(value);
      if (seen === last) return;
      last = seen;
      callback(value);
    };
    subs.add(fire);
    ready.then(() => { if (subs.has(fire)) fire(); });
    return () => subs.delete(fire);
  }
  const docs = name => (state.collections[name] || {});
  const docSnap = (id, data) => ({ id, exists: data !== undefined, data: () => data });

  function docRef(collection, id) {
    return {
      set: data => send("/set", { collection, id, data }),
      delete: () => send("/delete", { collection, id }),
      onSnapshot(callback) {
        return subscribe(() => docs(collection)[id], data => callback(docSnap(id, data)));
      },
    };
  }
  const db = {
    doc(path) { const cut = path.indexOf("/"); return docRef(path.slice(0, cut), path.slice(cut + 1)); },
    collection(collection) {
      return {
        doc: id => docRef(collection, id),
        onSnapshot(callback) {
          return subscribe(() => docs(collection), all => callback({
            docs: Object.keys(all).map(id => docSnap(id, all[id])),
            metadata: { fromCache: false },
          }));
        },
      };
    },
  };
  const comments = {
    canSendToClaude: async () => "available",
    anchorFor: async () => ({}),
    sendToClaude: ({ text }) => send("/message", { text }),
  };
  return {
    use: async name => {
      if (name === "db") return db;
      if (name === "comments") return comments;
      throw failure("unavailable", name + " isn't available on the inbox's copy");
    },
  };
})();
</script>"""


class UnknownPageError(Exception):
    pass


def source(name):
    if not page_db.NAME_RE.match(name):
        raise UnknownPageError(name)
    path = review_config.REVIEWS_DIR / f"{name}.html"
    if not path.is_file():
        raise UnknownPageError(name)
    return path


def meta(name):
    """repo and number from the page's own REVIEW block, so a request can't name another PR."""
    block = REVIEW_BLOCK_RE.search(source(name).read_text())
    repo = re.search(r'repo:\s*"([^"]+)"', block.group(1)) if block else None
    number = re.search(r"number:\s*(\d+)", block.group(1)) if block else None
    if not repo or not number:
        raise UnknownPageError(f"{name} has no REVIEW block")
    return repo.group(1), int(number.group(1))


TOOLS = r"""
<div id="inbox-tools" hidden>
  <style>
    #inbox-tools { display: flex; gap: 6px; align-items: center; justify-content: flex-end; flex-wrap: wrap;
      margin: 0 0 10px; font: 13px -apple-system, "Segoe UI", sans-serif; color: #dfe5e2; }
    #inbox-tools.loose { position: absolute; top: 14px; right: 24px; margin: 0; }
    #inbox-tools select, #inbox-tools button { font: inherit; font-size: 12.5px; border-radius: 6px; border: 1px solid #3d4642;
      background: #1d2220; color: #dfe5e2; padding: 3px 8px; }
    #inbox-tools button { cursor: pointer; }
    #inbox-tools button:hover { border-color: #62c29f; }
    #inbox-tools button:disabled { opacity: .5; cursor: default; }
    #inbox-tools .state { color: #e0a84a; }
    #inbox-tools a { color: #6fc2a6; }
  </style>
  <span class="state"></span>
  <select title="Who gives the second opinion"></select>
  <button data-mode="opinion" title="Another model reviews this commit and adds what it finds to this page">Second opinion</button>
  <button data-mode="rebuild" title="Build this page again from scratch">Rebuild</button>
</div>
<script>
(function () {
  const KEY = __KEY__;
  const box = document.getElementById("inbox-tools");
  const state = box.querySelector(".state");
  const select = box.querySelector("select");
  const title = document.querySelector("h1");
  if (title) title.before(box);
  else box.classList.add("loose");
  const REBUILD_WARNING = "Rebuild replaces this page's content with a fresh review.\n\n" +
    "Kept: the page link, your ignores, the GitHub threads it follows.\n" +
    "Lost: fixed/changed history, Go deeper explanations and corrections, edited Post to PR drafts.\n\nRebuild anyway?";
  const VERBS = { update: "Updating", rebuild: "Rebuilding", requests: "Going deeper", opinion: "Second opinion" };
  let wasRunning = false;
  let timer = null;

  function show(info) {
    const run = info.generating;
    box.hidden = false;
    box.querySelectorAll("button, select").forEach(el => { el.hidden = !!run; });
    if (run) {
      const mins = Math.max(0, Math.round((Date.now() - new Date(run.started)) / 60000));
      const follow = run.log ? ` · <a href="/runs/${run.log}" target="_blank" rel="noopener">log</a>` : "";
      state.innerHTML = `${VERBS[run.mode] || "Working"}… ${mins}m · ${run.label || ""}${follow}`;
    } else if (wasRunning) {
      state.innerHTML = 'Finished · <a href="">reload</a>';
    } else {
      state.textContent = "";
    }
    wasRunning = wasRunning || !!run;
    if (!select.options.length) {
      const taken = new Set([info.reviewer, ...(info.opinions || []).map(o => o.reviewer)]);
      const pick = (info.enabled.find(r => !taken.has(r.id)) || info.enabled[0] || {}).id;
      select.innerHTML = info.enabled.map(r => `<option value="${r.id}" ${r.id === pick ? "selected" : ""}>${r.label}</option>`).join("");
    }
    clearTimeout(timer);
    if (run) timer = setTimeout(refresh, 30000);
  }

  async function refresh() {
    try {
      const res = await fetch("/api/reviewers?key=" + encodeURIComponent(KEY));
      if (res.ok) show(await res.json());
    } catch (error) {
      console.error(error);
    }
  }

  box.addEventListener("click", async event => {
    const button = event.target.closest("button[data-mode]");
    if (!button) return;
    const mode = button.dataset.mode;
    if (mode === "rebuild" && !window.confirm(REBUILD_WARNING)) return;
    button.disabled = true;
    try {
      const res = await fetch("/api/generate", { method: "POST", headers: { "Content-Type": "application/json", "X-PR-Review": "1" },
        body: JSON.stringify({ key: KEY, mode, reviewer: mode === "opinion" ? select.value : undefined }) });
      const body = await res.json();
      if (!res.ok) throw new Error(body.error);
    } catch (error) {
      console.error(error);
      state.textContent = error.message;
    }
    button.disabled = false;
    refresh();
  });
  if (/^(127\.0\.0\.1|localhost)$/.test(location.hostname)) refresh();
})();
</script>
"""


def render(name):
    html = source(name).read_text()
    shim = SHIM.replace("__NAME__", json.dumps(name))
    try:
        page = meta(name)
    except UnknownPageError:
        page = None
    if page:
        tools = TOOLS.replace("__KEY__", json.dumps(f"{page[0]}#{page[1]}").replace("<", "\\u003c"))
        end = html.lower().rfind("</body>")
        html = html[:end] + tools + html[end:] if end >= 0 else html + tools
    if html.lstrip()[:9].lower() == "<!doctype":
        head = re.search(r"<head[^>]*>", html, re.I)
        cut = head.end() if head else 0
        return (html[:cut] + shim + html[cut:]).encode()
    return (WRAPPER + shim + "</head><body>\n" + html + "\n</body></html>").encode()


def snapshot(name):
    return {"v": str(page_db.version(name)), "collections": page_db.load(name)["collections"]}


def wait_for_change(name, since):
    deadline = time.monotonic() + LONG_POLL_SECONDS
    while str(page_db.version(name)) == since and time.monotonic() < deadline:
        time.sleep(0.3)
    return snapshot(name)


def parse(text):
    """A request's kind, its `name: value` header lines and the body after the --- line."""
    head, _, body = text.partition("\n---\n")
    kind = ("post" if head.startswith("Post this to GitHub PR ") else
            "review" if head.startswith("Submit a GitHub review on PR ") else
            "ask" if head.startswith("Go deeper on this finding ") else None)
    return kind, dict(FIELD_RE.findall(head)), body.strip()


class Buttons:
    """Runs each press once and records its outcome. start_session(repo, number) and
    session_running(repo, number) come from the inbox, which owns background sessions."""

    def __init__(self, start_session, session_running):
        self.start_session = start_session
        self.session_running = session_running
        self.asks = set()
        self.sessions = {}
        self.synced = {}
        self.lock = threading.Lock()
        self.wake = threading.Event()

    def start(self):
        self.recover()
        threading.Thread(target=self.watch_asks, daemon=True).start()

    def recover(self):
        """After a restart: a post or review that never got its outcome may or may not be on GitHub."""
        for path in review_config.REVIEWS_DIR.glob("*.db.json"):
            name = path.name[: -len(".db.json")]
            for request in page_db.pending(name):
                if str(request.get("key", "")).startswith("ask:"):
                    self.asks.add(name)
                else:
                    page_db.ack(name, request["id"], "failed", error=RESTARTED)
        if self.asks:
            self.wake.set()

    def opened(self, name):
        repo, number = meta(name)
        with self.lock:
            fresh = time.monotonic() - self.synced.get(name, -SYNC_ON_OPEN_EVERY) < SYNC_ON_OPEN_EVERY
            self.synced[name] = time.monotonic()
        if not fresh:
            threading.Thread(target=self.sync_quietly, args=(repo, number), daemon=True).start()

    def sync_quietly(self, repo, number):
        try:
            page_db.sync_threads(repo, number)
        except WORKER_ERRORS as error:
            print(f"[pr-review] thread sync failed for {repo}#{number}: {error}")

    def message(self, name, text):
        if text.startswith("Sync the GitHub review threads"):
            page_db.sync_threads(*meta(name))

    def pressed(self, name, request_id, doc):
        repo, number = meta(name)
        text = str(doc.get("text", ""))
        kind, fields, body = parse(text)
        if kind is None or f"{repo}#{number}" not in text.splitlines()[0]:
            return page_db.ack(name, request_id, "failed", error="The inbox didn't recognise this request.")
        page_db.ack(name, request_id, "working")
        if kind == "ask":
            self.asks.add(name)
            return self.wake.set()
        work = self.post if kind == "post" else self.review
        threading.Thread(target=self.run, args=(work, name, request_id, repo, number, fields, body), daemon=True).start()

    def run(self, work, name, request_id, repo, number, fields, body):
        try:
            url = work(repo, number, fields, body)
        except WORKER_ERRORS as error:
            return page_db.ack(name, request_id, "failed", error=str(error).strip().splitlines()[-1][:300])
        page_db.ack(name, request_id, "done", url=url)
        if work == self.post:
            self.sync_quietly(repo, number)

    def post(self, repo, number, fields, body):
        commit, line = fields.get("commit", ""), fields.get("line", "")
        if not SHA_RE.match(commit) or not line.isdigit() or not fields.get("path") or not fields.get("box") or not body:
            raise ValueError("The request is missing its commit, path, line, box or text.")
        start_line = int(fields["start_line"]) if fields.get("start_line", "").isdigit() else None
        posted = post_comment.post(repo, number, commit, fields["path"], int(line), start_line, body)
        page_db.follow_thread(repo, number, posted["id"], fields["box"])
        return posted["url"]

    def review(self, repo, number, fields, body):
        event, commit = fields.get("event"), fields.get("commit", "")
        if event not in EVENTS or not SHA_RE.match(commit):
            raise ValueError("The request is missing its event or commit.")
        result = subprocess.run([sys.executable, str(SKILL_DIR / "submit_review.py"), repo, str(number), event, commit],
                                input=body, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "submit_review.py failed")
        return result.stdout.strip().splitlines()[-1]

    def watch_asks(self):
        while True:
            self.wake.wait(ASK_CHECK_SECONDS if self.asks else None)
            self.wake.clear()
            for name in list(self.asks):
                try:
                    self.answer_asks(name)
                except (*WORKER_ERRORS, UnknownPageError) as error:
                    print(f"[pr-review] go deeper failed for {name}: {error}")
                    self.asks.discard(name)

    def answer_asks(self, name):
        waiting = [r for r in page_db.pending(name) if str(r.get("key", "")).startswith("ask:")]
        if not waiting:
            return self.asks.discard(name)
        repo, number = meta(name)
        if self.session_running(repo, number):
            return
        unanswered = [r for r in waiting if self.sessions.get(r["id"], 0) >= ASK_MAX_SESSIONS]
        for request in unanswered:
            page_db.ack(name, request["id"], "failed", error="Two Claude sessions ended without answering. Use Copy prompt.")
        fresh = [r for r in waiting if r not in unanswered]
        if not fresh:
            return
        try:
            self.start_session(repo, number)
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            for request in fresh:
                page_db.ack(name, request["id"], "failed", error=f"No Claude session started: {str(error)[:200]}")
            return
        for request in fresh:
            self.sessions[request["id"]] = self.sessions.get(request["id"], 0) + 1
