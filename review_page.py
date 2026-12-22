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

import base64
import datetime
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
import reviewers  # noqa: E402

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
APPROVED_FILE = HERE / "state" / "approved.json"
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
    #inbox-tools { display: flex; gap: 8px; align-items: center; justify-content: flex-end; flex-wrap: wrap; margin: 0 0 14px;
      font: 13px -apple-system, "Segoe UI", sans-serif; color: var(--fg, #e4e8e5); }
    #inbox-tools.loose { position: absolute; top: 14px; right: 24px; margin: 0; }
    #inbox-tools .tools-title { display: none; }
    #inbox-tools select, #inbox-tools button { font: inherit; font-size: 13px; height: 34px; border-radius: 8px;
      border: 1px solid var(--line, #2c3330); background-color: var(--surface, #1a1e1c); color: var(--fg, #e4e8e5); padding: 0 12px; }
    #inbox-tools select { cursor: pointer; appearance: none; -webkit-appearance: none; padding-right: 30px;
      background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%2398a39d' stroke-width='2.5' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E");
      background-repeat: no-repeat; background-position: right 10px center; }
    #inbox-tools button { cursor: pointer; font-weight: 500; transition: border-color .15s, background-color .15s; }
    #inbox-tools button:hover { border-color: var(--accent, #6cc4ad); }
    #inbox-tools button.primary { border-color: var(--accent, #6cc4ad); color: var(--accent, #6cc4ad); }
    #inbox-tools button.primary:hover { background-color: var(--accent, #6cc4ad); color: var(--bg, #121514); }
    #inbox-tools button:disabled { opacity: .5; cursor: default; }
    #inbox-tools .state { color: #e0a84a; font-size: 12.5px; line-height: 1.45; }
    #inbox-tools .state:empty { display: none; }
    #inbox-tools .state-actions { display: flex; flex-wrap: wrap; gap: 4px 14px; margin-top: 6px; }
    #inbox-tools .state-actions:empty { display: none; }
    #inbox-tools .state-actions a { padding: 0; margin: 0; background: none; }
    #inbox-tools a { color: var(--accent, #6cc4ad); }
    @media (min-width: 1180px) {
      .layout:has(#inbox-tools.in-side) { grid-template-columns: 250px minmax(0, 920px); max-width: 1250px; }
    }
    #inbox-tools.in-side { flex-direction: column; align-items: stretch; justify-content: flex-start; gap: 10px; margin: 26px 8px 0; }
    #inbox-tools.in-side select, #inbox-tools.in-side button { height: 38px; font-size: 14px; border-radius: 9px; padding: 0 14px; }
    #inbox-tools.in-side select { padding-right: 34px; background-position: right 12px center; }
    #inbox-tools select.with-logo { padding-left: 38px; background-size: 18px 18px, auto;
      background-position: left 12px center, right 12px center; }
    #inbox-tools.in-side .tools-title { display: block; font-size: 11.5px; text-transform: uppercase; letter-spacing: .06em;
      color: var(--muted, #98a39d); font-weight: 600; margin-bottom: 0; }
    #inbox-tools.in-side select, #inbox-tools.in-side button { width: 100%; }
    #inbox-tools.in-side button { text-align: left; }
  </style>
  <div class="tools-title">Review tools</div>
  <span class="state"></span>
  <select title="Who gives the second opinion"></select>
  <button class="primary" data-mode="opinion" title="The model above reviews this commit too and adds what it finds to this page">Second opinion</button>
  <button data-mode="demo" title="Runs this PR's code in an isolated copy of the app on this machine and records it working. Takes a while.">Record demo</button>
  <button data-mode="rebuild" title="Build this page again from scratch">Rebuild</button>
</div>
<style>
  .review-box.locked .post-actions button { opacity: .4; pointer-events: none; }
  .review-box .lock-note { margin: 0 0 10px; font-size: 13px; color: #e0a84a; }
  .review-box .lock-note a { color: inherit; }
</style>
<script>
(function () {
  const KEY = __KEY__;
  const LOGOS = __LOGOS__;
  const box = document.getElementById("inbox-tools");
  const state = box.querySelector(".state");
  const select = box.querySelector("select");
  const chevron = getComputedStyle(select).backgroundImage;
  const showLogo = () => {
    const logo = LOGOS[select.value.split(":")[0]];
    select.classList.toggle("with-logo", !!logo);
    select.style.backgroundImage = logo ? `url("${logo}"), ${chevron}` : "";
  };
  select.addEventListener("change", showLogo);
  const side = document.querySelector("nav.side");
  const title = document.querySelector("h1");
  if (side && getComputedStyle(side).display !== "none") { side.append(box); box.classList.add("in-side"); }
  else if (title) title.before(box);
  else box.classList.add("loose");
  const REBUILD_WARNING = "Rebuild replaces this page's content with a fresh review.\n\n" +
    "Kept: the page link, your ignores, the GitHub threads it follows.\n" +
    "Lost: fixed/changed history, Go deeper explanations and corrections, edited Post to PR drafts.\n\nRebuild anyway?";
  const VERBS = { update: "Updating", rebuild: "Rebuilding", requests: "Going deeper", opinion: "Second opinion", demo: "Recording demo" };
  // What a run is, as the subject of a sentence: "The second opinion by Claude Code Opus is taking longer than usual."
  const RUNS = { review: "The review", update: "The update", rebuild: "The rebuild", requests: "The deeper look",
    opinion: "The second opinion", demo: "The demo recording" };
  let wasRunning = false;
  let timer = null;
  // An update or rebuild replaces this review, so submitting from it would judge the old one: hold the buttons until reload.
  const REWRITES = new Set(["update", "rebuild"]);
  const reviewBox = document.querySelector(".review-box");
  const lockNote = document.createElement("div");
  lockNote.className = "lock-note";
  lockNote.hidden = true;
  reviewBox?.querySelector(".post-actions")?.before(lockNote);
  let rewritten = false;
  reviewBox?.addEventListener("click", event => {
    if (reviewBox.classList.contains("locked") && event.target.closest(".post-actions button")) {
      event.stopImmediatePropagation();
      event.preventDefault();
    }
  }, true);
  function lockReview(run) {
    if (!reviewBox) return;
    rewritten = rewritten || (run && REWRITES.has(run.mode));
    const locked = rewritten;
    reviewBox.classList.toggle("locked", locked);
    lockNote.hidden = !locked;
    if (!locked) return;
    lockNote.innerHTML = run && REWRITES.has(run.mode)
      ? `${VERBS[run.mode]} this review. You can submit once it's done and you've read it.`
      : 'The review was updated. <a href="">Reload</a> to read it before you submit.';
  }

  function show(info) {
    const run = info.generating;
    box.hidden = false;
    box.querySelectorAll("button[data-mode], select").forEach(el => { el.hidden = !!run; });
    if (run) {
      const mins = Math.max(0, Math.round((Date.now() - new Date(run.started)) / 60000));
      const what = `${RUNS[run.mode] || "The run"} by ${run.label || ""}`;
      // The desktop app opens /agents as its Agents tab, which shows every run's terminal, Claude's included.
      const logs = navigator.userAgent.includes("Electron") ? '<a href="/agents" target="_blank">See what it is doing</a>'
        : run.log ? `<a href="/runs/${run.log}" target="_blank" rel="noopener">See what it is doing</a>` : "";
      const actions = links => `<span class="state-actions">${links.filter(Boolean).join("")}</span>`;
      state.innerHTML = run.slow
        ? `${what} is taking longer than usual.` +
          actions([logs, '<a href="" data-retry>Start it again</a>', '<a href="" data-stop>Stop it</a>'])
        : `${what} has been running for ${mins} ${mins === 1 ? "minute" : "minutes"}.` + actions([logs]);
    } else if (wasRunning) {
      state.innerHTML = 'It finished. <a href="">Reload</a> to see what changed.';
    } else {
      state.textContent = "";
    }
    wasRunning = wasRunning || !!run;
    lockReview(run);
    if (!select.options.length) {
      const model = id => String(id || "").replace(/-(low|medium|high|xhigh|max)$/, "");
      const taken = new Set([info.reviewer, ...(info.opinions || []).map(o => o.reviewer)].map(model));
      const pick = (info.enabled.find(r => !taken.has(model(r.id))) || info.enabled[0] || {}).id;
      const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
      const short = box.classList.contains("in-side");
      select.innerHTML = info.enabled.map(r => `<option value="${esc(r.id)}" title="${esc(r.label)}" ${r.id === pick ? "selected" : ""}>${esc(short ? r.model : r.label)}</option>`).join("");
      select.title = "Who gives the second opinion";
      showLogo();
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

  state.addEventListener("click", async event => {
    const retry = !!event.target.closest("[data-retry]");
    if (!retry && !event.target.closest("[data-stop]")) return;
    event.preventDefault();
    const ask = retry ? "Stop this run and start it again from the beginning?"
      : "Stop this run? Nothing it hasn't written to the page yet is kept.";
    if (!window.confirm(ask)) return;
    const res = await fetch(retry ? "/api/retry" : "/api/stop", { method: "POST",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ key: KEY }) });
    if (!res.ok) {
      state.textContent = (await res.json()).error || "Failed: " + res.status;
      return;
    }
    clearTimeout(timer);
    if (retry) return refresh();
    state.innerHTML = 'Stopped. <a href="">Reload</a> to use the tools again.';
  });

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
  if (/^(127\.0\.0\.1|localhost)$/.test(location.hostname)) { refresh(); watchApproval(); }

  function watchApproval() {
    const reviewBox = document.querySelector(".review-box");
    const approve = reviewBox && reviewBox.querySelector('[data-event="APPROVE"]:not([data-bare])');
    const bareApprove = reviewBox && reviewBox.querySelector('[data-event="APPROVE"][data-bare]');
    if (!approve) return;
    const note = document.createElement("div");
    note.className = "approved-note";
    note.style.cssText = "margin: 0 0 10px; font-size: 13px; color: var(--ok, #6fc285);";
    note.hidden = true;
    reviewBox.querySelector(".post-actions")?.before(note);
    let approved = null;
    const ago = at => {
      const minutes = Math.max(0, Math.round((Date.now() - new Date(at)) / 60000));
      return minutes < 60 ? `${minutes}m ago` : minutes < 2880 ? `${Math.round(minutes / 60)}h ago` : `${Math.round(minutes / 1440)}d ago`;
    };
    // The page's own "Submitted on GitHub from this browser" line repeats what GitHub already says here.
    const echoes = [...reviewBox.querySelectorAll('[role="status"]')];
    const hideEcho = () => echoes.forEach(el => {
      const echo = /from this browser/.test(el.textContent);
      el.style.display = approved && echo ? "none" : "";
      el.querySelectorAll("a").forEach(a => { a.style.display = approved && echo ? "none" : ""; });
    });
    echoes.forEach(el => new MutationObserver(hideEcho).observe(el, { childList: true, characterData: true, subtree: true }));
    function apply() {
      hideEcho();
      approve.textContent = approved ? "Approved ✓" : "Approve";
      approve.style.opacity = approved ? ".6" : "";
      if (bareApprove) bareApprove.hidden = !!approved;
      note.hidden = !approved;
      if (approved) {
        note.innerHTML = `You approved this on GitHub ${ago(approved.at)}.` + (approved.url ? ` <a href="${approved.url}" target="_blank" rel="noopener">See it on GitHub</a>.` : "");
      }
    }
    approve.addEventListener("click", event => {
      if (approved && !window.confirm("You already approved this PR on GitHub. Approve it again?")) {
        event.stopImmediatePropagation();
        event.preventDefault();
      }
    }, true);
    const inbox = window.BroadcastChannel ? new BroadcastChannel("pr-review") : null;
    async function check(justSubmitted = false) {
      try {
        const res = await fetch("/api/my-review?key=" + encodeURIComponent(KEY), { cache: "no-store" });
        if (!res.ok) return;
        const review = (await res.json()).review;
        approved = review && review.state === "APPROVED" && /^https:\/\/github\.com\//.test(review.url || "") ? review
          : review && review.state === "APPROVED" ? { ...review, url: "" } : null;
        apply();
        if (justSubmitted && approved && inbox) inbox.postMessage({ approved: KEY });
      } catch (error) {
        console.error(error);
      }
    }
    check();
    new MutationObserver(() => { if (/Approved|submitted|Submitted/.test(reviewBox.querySelector(".post-status")?.textContent || "")) check(true); })
      .observe(reviewBox, { subtree: true, childList: true, characterData: true });
    document.addEventListener("visibilitychange", () => { if (!document.hidden) check(); });
  }
})();
</script>
"""


CHAT_WIDGET = r"""
<div id="pr-chat">
  <style>
    #pr-chat { --c-bg: #111418; --c-panel: #1a1e24; --c-line: #2a3039; --c-text: #e6e9ee; --c-muted: #93a0b0;
      --c-accent: #6c9cf0; --c-me: #1f3355; --c-bad: #f0706a; font: 14px/1.5 -apple-system, "Segoe UI", sans-serif; }
    #pr-chat .fab { position: fixed; right: 22px; bottom: 22px; z-index: 60; width: 54px; height: 54px; border-radius: 50%;
      border: none; background: var(--c-accent); color: #0d1320; cursor: pointer; box-shadow: 0 8px 24px rgba(0,0,0,.4);
      display: grid; place-items: center; }
    #pr-chat .fab:hover { filter: brightness(1.08); }
    #pr-chat .fab .dot { position: absolute; top: 4px; right: 4px; width: 12px; height: 12px; border-radius: 50%;
      background: #e0a84a; border: 2px solid var(--c-bg); display: none; }
    #pr-chat.busy .fab .dot { display: block; }
    #pr-chat .panel { position: fixed; right: 22px; bottom: 88px; z-index: 60; width: min(720px, calc(100vw - 32px));
      height: min(600px, calc(100vh - 120px)); display: flex; flex-direction: column; background: var(--c-panel);
      color: var(--c-text); border: 1px solid var(--c-line); border-radius: 14px; box-shadow: 0 16px 48px rgba(0,0,0,.5); overflow: hidden; }
    /* Closing shrinks the panel into the chat button; opening grows it back out. */
    #pr-chat .panel { transform-origin: calc(100% - 27px) calc(100% + 39px); opacity: 0; transform: scale(.15); visibility: hidden;
      pointer-events: none; transition: transform .22s cubic-bezier(.4, 0, 1, 1), opacity .2s ease-in, visibility 0s linear .22s; }
    #pr-chat.open .panel { opacity: 1; transform: none; visibility: visible; pointer-events: auto;
      transition: transform .28s cubic-bezier(.2, .9, .3, 1.08), opacity .16s ease-out, visibility 0s; }
    /* Docked, the chat fills the right edge and the page makes room for it. */
    #pr-chat.docked .panel { top: 0; right: 0; bottom: 0; height: auto; max-width: calc(100vw - 360px); border: none;
      border-left: 1px solid var(--c-line); border-radius: 0; box-shadow: none; transform: translateX(100%); transform-origin: center; }
    #pr-chat.docked.open .panel { transform: none; }
    #pr-chat.docked.open .fab { display: none; }
    html.pr-chat-docked body { margin-right: var(--pr-chat-dock); }
    @media (prefers-reduced-motion: reduce) { #pr-chat .panel, #pr-chat.open .panel { transition: none; } }
    #pr-chat .icon.dock { display: inline-flex; padding: 4px; border-radius: 6px; position: relative; }
    #pr-chat .icon.dock svg { width: 16px; height: 16px; }
    #pr-chat .icon.dock[data-tip]:hover::after { content: attr(data-tip); position: absolute; top: calc(100% + 6px); right: 0;
      white-space: nowrap; font-size: 11.5px; padding: 3px 7px; border-radius: 5px; background: var(--c-text); color: var(--c-bg); pointer-events: none; z-index: 2; }
    #pr-chat .grip { position: absolute; left: 0; top: 0; bottom: 0; width: 6px; cursor: ew-resize; z-index: 1; }
    #pr-chat .grip:hover, #pr-chat .grip.dragging { background: color-mix(in srgb, var(--c-accent) 35%, transparent); }
    #pr-chat .head { display: flex; align-items: center; gap: 8px; padding: 10px 12px; border-bottom: 1px solid var(--c-line); }
    #pr-chat .head strong { flex: 1; font-size: 14px; }
    #pr-chat select { font: inherit; font-size: 12px; max-width: 240px; background-color: var(--c-bg); color: var(--c-text);
      border: 1px solid var(--c-line); border-radius: 6px; padding: 2px 6px; cursor: pointer; appearance: none; -webkit-appearance: none; background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%2393a0b0' stroke-width='2.5' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E"); background-repeat: no-repeat; background-position: right 7px center; padding-right: 22px; }
    #pr-chat select.with-logo { padding-left: 28px; background-size: 15px 15px, auto; background-position: left 7px center, right 7px center; }
    #pr-chat .msg.bot .who img { width: 13px; height: 13px; border-radius: 3px; vertical-align: -2px; margin-right: 5px; }
    #pr-chat .icon { background: none; border: none; color: var(--c-muted); cursor: pointer; font-size: 12.5px; padding: 2px 4px; }
    #pr-chat .icon:hover { color: var(--c-text); }
    #pr-chat [data-close] { display: inline-flex; margin-left: 8px; padding-left: 12px; border-left: 1px solid var(--c-line); border-radius: 0; }
    #pr-chat .log { flex: 1; overflow-y: auto; overscroll-behavior: contain; padding: 18px 18px; display: flex; flex-direction: column; gap: 22px; }
    #pr-chat .hello { color: var(--c-muted); font-size: 13px; margin: auto 8px; text-align: center; }
    #pr-chat .msg { max-width: 92%; overflow-wrap: anywhere; }
    #pr-chat .msg.me { align-self: flex-end; background: var(--c-me); padding: 10px 14px; border-radius: 12px 12px 2px 12px; white-space: pre-wrap; }
    #pr-chat .msg.me.queued { opacity: .6; border: 1px dashed var(--c-accent); }
    #pr-chat .msg.me .queued-tag { display: block; font-size: 11.5px; color: var(--c-muted); margin-top: 2px; }
    #pr-chat .msg.bot { align-self: flex-start; }
    #pr-chat .turn { display: flex; flex-direction: column; max-width: 92%; }
    #pr-chat .turn.me { align-self: flex-end; align-items: flex-end; }
    #pr-chat .turn.bot { align-self: flex-start; }
    #pr-chat .turn > .msg { max-width: 100%; }
    #pr-chat .acts { display: flex; gap: 2px; margin-top: 4px; visibility: hidden; }
    #pr-chat .turn:hover .acts, #pr-chat .acts:focus-within { visibility: visible; }
    #pr-chat .acts button { position: relative; display: inline-flex; background: none; border: none; padding: 5px; border-radius: 6px; color: var(--c-muted); cursor: pointer; }
    #pr-chat .acts button:hover:not(:disabled) { color: var(--c-text); background: color-mix(in srgb, var(--c-text) 10%, transparent); }
    #pr-chat .acts svg { width: 15px; height: 15px; }
    #pr-chat .acts button[data-tip]:hover::after { content: attr(data-tip); position: absolute; bottom: calc(100% + 4px); left: 50%; transform: translateX(-50%);
      white-space: nowrap; font-size: 11.5px; padding: 3px 7px; border-radius: 5px; background: var(--c-text); color: var(--c-bg); pointer-events: none; }
    #pr-chat .turn.me .acts button:last-child[data-tip]:hover::after { left: auto; right: 0; transform: none; }
    #pr-chat .acts button:disabled { opacity: .45; cursor: default; }
    #pr-chat .msg.bot .who { color: var(--c-muted); font-size: 11.5px; margin-bottom: 8px; }
    #pr-chat .msg.bot .body > :first-child { margin-top: 0; } #pr-chat .msg.bot .body > :last-child { margin-bottom: 0; }
    #pr-chat .msg.bot .body { line-height: 1.6; }
    #pr-chat .msg.bot .body p, #pr-chat .msg.bot .body ul, #pr-chat .msg.bot .body ol, #pr-chat .msg.bot pre { margin: 0 0 14px; }
    #pr-chat .msg.bot .body li + li { margin-top: 6px; }
    #pr-chat .msg.bot .body ul, #pr-chat .msg.bot .body ol { padding-left: 20px; }
    #pr-chat .msg.bot code { font-size: 12.5px; background: var(--c-bg); border-radius: 4px; padding: 0 4px; }
    #pr-chat .msg.bot pre { background: var(--c-bg); border: 1px solid var(--c-line); border-radius: 8px; padding: 12px 14px; overflow-x: auto; line-height: 1.5; }
    #pr-chat .msg.bot pre code { padding: 0; background: none; }
    #pr-chat .msg.bot a { color: var(--c-accent); }
    #pr-chat .msg.bot h1, #pr-chat .msg.bot h2, #pr-chat .msg.bot h3, #pr-chat .msg.bot h4 { font-size: 13.5px; margin: 22px 0 8px; }
    #pr-chat .msg.bot .body p:has(> strong:only-child) { margin-top: 22px; }
    #pr-chat .msg.failed .body { color: var(--c-bad); }
    #pr-chat .thinking { color: #e0a84a; font-size: 13px; }
    #pr-chat .foot { border-top: 1px solid var(--c-line); padding: 10px; display: flex; gap: 8px; align-items: flex-end; }
    #pr-chat textarea { flex: 1; resize: none; font: inherit; font-size: 13.5px; line-height: 1.45; max-height: 140px; min-height: 38px;
      background: var(--c-bg); color: var(--c-text); border: 1px solid var(--c-line); border-radius: 10px; padding: 8px 10px; }
    #pr-chat textarea:focus { outline: 2px solid var(--c-accent); outline-offset: -1px; }
    #pr-chat .send { border: none; border-radius: 10px; background: var(--c-accent); color: #0d1714; font-weight: 600;
      padding: 0 14px; height: 38px; cursor: pointer; }
    #pr-chat .send:disabled { opacity: .45; cursor: default; }
    #pr-chat .error { color: var(--c-bad); font-size: 12.5px; padding: 0 12px 8px; }
  </style>
  <button class="fab" type="button" title="Ask about this PR" aria-label="Ask about this PR">
    <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z"/></svg>
    <span class="dot"></span>
  </button>
  <div class="panel" role="dialog" aria-label="Ask about this PR">
    <div class="grip" title="Drag to resize"></div>
    <div class="head"><strong>Ask about this PR</strong><select title="Who answers"></select>
      <button class="icon" type="button" data-clear title="Start a new conversation">Clear</button>
      <button class="icon dock" type="button" data-dock aria-label="Dock to the side"></button>
      <button class="icon" type="button" data-close title="Close" aria-label="Close">✕</button></div>
    <div class="log"></div>
    <div class="error" hidden></div>
    <div class="foot"><textarea rows="1" placeholder="Ask anything about this PR… (Enter to send)"></textarea>
      <button class="send" type="button">Send</button></div>
  </div>
</div>
<script>
(function () {
  if (!/^(127\.0\.0\.1|localhost)$/.test(location.hostname)) return;
  const NAME = __NAME__;
  const KEY = __KEY__;
  const PAGE_BUILT = __PAGE_BUILT__;
  const root = document.getElementById("pr-chat");
  const log = root.querySelector(".log");
  const input = root.querySelector("textarea");
  const send = root.querySelector(".send");
  const select = root.querySelector("select");
  const LOGOS = __LOGOS__;
  const logoFor = id => LOGOS[String(id || "").split(":")[0]];
  const chevron = getComputedStyle(select).backgroundImage;
  const showLogo = () => {
    const logo = logoFor(select.value);
    select.classList.toggle("with-logo", !!logo);
    select.style.backgroundImage = logo ? `url("${logo}"), ${chevron}` : "";
  };
  select.addEventListener("change", showLogo);
  const errorBox = root.querySelector(".error");
  const OPEN_KEY = "pr-chat-open:" + NAME;
  const WIDTH_KEY = "pr-chat-width";
  const panel = root.querySelector(".panel");
  const grip = root.querySelector(".grip");
  const DOCK_KEY = "pr-chat-docked";
  const DOCK_WIDTH_KEY = "pr-chat-dock-width";
  const dockButton = root.querySelector("[data-dock]");
  const docked = () => root.classList.contains("docked");
  const DOCK_ICONS = {
    dock: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M15 3v18"/></svg>',
    float: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"/><rect x="12" y="12" width="6" height="5" rx="1"/></svg>',
  };
  // Dragging the left edge sets the width, kept for every review page, one width floating and one docked.
  const setWidth = px => {
    if (docked()) {
      const width = Math.round(Math.min(Math.max(320, px), window.innerWidth - 360));
      panel.style.width = width + "px";
      document.documentElement.style.setProperty("--pr-chat-dock", width + "px");
      return;
    }
    panel.style.width = `min(${Math.max(360, Math.round(px))}px, calc(100vw - 32px))`;
  };
  const savedWidth = () => Number(localStorage.getItem(docked() ? DOCK_WIDTH_KEY : WIDTH_KEY));
  function applyDock(dock) {
    root.classList.toggle("docked", dock);
    document.documentElement.classList.toggle("pr-chat-docked", dock && root.classList.contains("open"));
    dockButton.innerHTML = dock ? DOCK_ICONS.float : DOCK_ICONS.dock;
    dockButton.dataset.tip = dock ? "Float the chat" : "Dock to the side";
    dockButton.setAttribute("aria-label", dockButton.dataset.tip);
    panel.style.width = "";
    setWidth(savedWidth() || (dock ? 520 : 720));
  }
  applyDock(localStorage.getItem(DOCK_KEY) === "1");
  dockButton.addEventListener("click", () => {
    localStorage.setItem(DOCK_KEY, docked() ? "" : "1");
    applyDock(!docked());
  });
  window.addEventListener("resize", () => { if (docked()) setWidth(savedWidth() || 520); });
  grip.addEventListener("pointerdown", event => {
    event.preventDefault();
    grip.setPointerCapture(event.pointerId);
    grip.classList.add("dragging");
    const right = panel.getBoundingClientRect().right;
    const move = e => setWidth(right - e.clientX);
    grip.addEventListener("pointermove", move);
    grip.addEventListener("pointerup", () => {
      grip.removeEventListener("pointermove", move);
      grip.classList.remove("dragging");
      localStorage.setItem(docked() ? DOCK_WIDTH_KEY : WIDTH_KEY, String(Math.round(panel.getBoundingClientRect().width)));
    }, { once: true });
  });
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  let messages = [];
  let ticker = null;
  let sending = false;

  function markdown(text) {
    if (!window.marked) return `<p style="white-space: pre-wrap">${esc(text)}</p>`;
    if (!window.marked.escapesHtml) {
      window.marked.use({ renderer: { html: token => esc(typeof token === "string" ? token : token.text) } });
      window.marked.escapesHtml = true;
    }
    const holder = new DOMParser().parseFromString(`<div>${window.marked.parse(text)}</div>`, "text/html").body.firstChild;
    holder.querySelectorAll("a").forEach(a => {
      if (!/^https?:/i.test(a.getAttribute("href") || "")) a.replaceWith(...a.childNodes);
      else { a.target = "_blank"; a.rel = "noopener"; }
    });
    holder.querySelectorAll("img, iframe, object, embed, form, input, button, style, link, meta").forEach(el => el.remove());
    holder.querySelectorAll("*").forEach(el => [...el.attributes].forEach(attr => {
      if (/^on/i.test(attr.name) || attr.name === "style") el.removeAttribute(attr.name);
    }));
    return holder.innerHTML;
  }

  function elapsed(at) {
    const seconds = Math.max(0, Math.round((Date.now() - new Date(at)) / 1000));
    return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  }

  const icon = path => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${path}</svg>`;
  const ICONS = {
    copy: icon('<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>'),
    check: icon('<path d="M20 6 9 17l-5-5"/>'),
    edit: icon('<path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z"/>'),
    rewind: icon('<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/>'),
  };

  function render() {
    const pending = messages.find(m => m.state === "pending");
    const busy = messages.some(m => m.state === "pending" || m.state === "queued");
    root.classList.toggle("busy", !!pending);
    send.disabled = sending;
    // While an answer runs, a new question waits its turn on the server.
    send.textContent = pending ? "Queue" : "Send";
    input.placeholder = pending ? "Ask another question… it's asked when this answer finishes" : "Ask anything about this PR… (Enter to send)";
    const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
    log.innerHTML = messages.length ? messages.map(m => {
      if (m.role === "user" && m.state === "queued") return `<div class="msg me queued">${esc(m.text)}<span class="queued-tag">Queued</span></div>`;
      if (m.role === "user") return `<div class="turn me"><div class="msg me">${esc(m.text)}</div><div class="acts">
        <button type="button" data-copy="${esc(m.id)}" data-tip="Copy" aria-label="Copy">${ICONS.copy}</button>
        <button type="button" data-edit="${esc(m.id)}" data-tip="Edit" aria-label="Edit" ${busy ? "disabled" : ""}>${ICONS.edit}</button>
        <button type="button" data-rewind="${esc(m.id)}" data-tip="Rewind to here" aria-label="Rewind to here" ${busy ? "disabled" : ""}>${ICONS.rewind}</button></div></div>`;
      const who = (logoFor(m.reviewer) ? `<img src="${logoFor(m.reviewer)}" alt="">` : "") + esc(m.label || "") + (m.seconds ? `, answered in ${m.seconds}s` : "");
      const mates = (m.stack || []).map(n => `<a href="https://github.com/${REVIEW.repo}/pull/${n}" target="_blank" rel="noopener">#${n}</a>`);
      const read = mates.length ? `. It also read your chat on ${mates.length > 1 ? mates.slice(0, -1).join(", ") + " and " + mates.at(-1) : mates[0]} in this stack` : "";
      const body = m.state === "pending" ? `<span class="thinking">Thinking… <span class="clock" data-at="${esc(m.at)}">${elapsed(m.at)}</span></span>`
        : m.state === "failed" ? esc(m.text) : markdown(m.text);
      const acts = m.state === "done" ? `<div class="acts"><button type="button" data-copy="${esc(m.id)}" data-tip="Copy" aria-label="Copy">${ICONS.copy}</button></div>` : "";
      return `<div class="turn bot"><div class="msg bot ${m.state === "failed" ? "failed" : ""}"><div class="who">${who}${read}</div><div class="body">${body}</div></div>${acts}</div>`;
    }).join("") : '<div class="hello">Ask anything about this PR: why a change was made, what a finding means, what could break. The answer reads the code at the reviewed commit.</div>';
    if (atBottom || pending) log.scrollTop = log.scrollHeight;
    clearInterval(ticker);
    if (pending) ticker = setInterval(() => log.querySelectorAll(".clock").forEach(c => { c.textContent = elapsed(c.dataset.at); }), 1000);
  }

  function showError(text) {
    errorBox.textContent = text || "";
    errorBox.hidden = !text;
  }

  async function post(action, body) {
    const res = await fetch(`/api/page/${encodeURIComponent(NAME)}/${action}`, { method: "POST",
      headers: { "Content-Type": "application/json", "X-PR-Review": "1" }, body: JSON.stringify(body) });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error);
    return data;
  }

  async function ask() {
    const question = input.value.trim();
    if (!question || sending) return;
    showError("");
    sending = true;
    send.disabled = true;
    try {
      const reviewArea = document.getElementById("review-body");
      await post("ask", { question, reviewer: select.value, review_text: reviewArea ? reviewArea.value : "" });
      input.value = "";
      input.style.height = "";
    } catch (error) {
      console.error(error);
      showError(error.message);
    } finally {
      sending = false;
      send.disabled = false;
    }
  }

  // The fenced block that follows a heading in an answer, e.g. "Draft reply" or "Updated review comment".
  function blockAfter(text, heading) {
    const match = String(text || "").match(new RegExp(heading + "[^\\n]*\\n+\\s*```[a-z]*\\n([\\s\\S]*?)```", "i"));
    return match ? match[1].trim() : "";
  }

  // An answer that changes the picture also rewrites the review comment under the verdict, with an undo.
  const DRAFT_KEY = "review-draft:" + NAME + ":" + (typeof REVIEW !== "undefined" ? REVIEW.commit : "");
  // A rebuilt page already has the newest comment: a chat suggestion from before the rebuild is stale.
  const afterBuild = at => !PAGE_BUILT || (at && Date.parse(at) > Date.parse(PAGE_BUILT));
  function reviewNote(html) {
    const box = document.querySelector(".review-box");
    if (!box) return null;
    let note = box.querySelector(".chat-update");
    if (!note) {
      note = document.createElement("div");
      note.className = "chat-update";
      note.style.cssText = "font-size:13px;margin:6px 0;color:var(--med,#e0a84a)";
      const area = box.querySelector("textarea");
      area ? area.after(note) : box.prepend(note);
    }
    note.innerHTML = html;
    note.hidden = !html;
    return note;
  }
  function applyReviewDraft(draft, announce) {
    const area = document.getElementById("review-body");
    if (!area || !draft || draft.undone) return;
    if (area.value !== draft.text) area.value = draft.text;
    const note = reviewNote('Updated from the chat. Read it before you submit. <a href="#" data-undo>Undo</a>');
    note.querySelector("[data-undo]").addEventListener("click", event => {
      event.preventDefault();
      area.value = draft.previous;
      localStorage.setItem(DRAFT_KEY, JSON.stringify({ ...draft, undone: true }));
      reviewNote("");
    });
    if (announce) area.scrollIntoView({ block: "center", behavior: "smooth" });
  }
  let loadedOnce = false;
  function watchReviewDraft() {
    const area = document.getElementById("review-body");
    if (!area) return;
    let stored = null;
    try { stored = JSON.parse(localStorage.getItem(DRAFT_KEY) || "null"); } catch (error) { console.error(error); }
    const answered = messages.filter(m => m.role !== "user" && m.state !== "pending" && m.state !== "failed");
    const latest = answered.reverse().find(m => afterBuild(m.at) && blockAfter(m.text, "Updated review comment"));
    if (stored && !afterBuild(stored.at)) stored = null;
    if (latest && (!stored || stored.id !== latest.id)) {
      const first = !loadedOnce;
      stored = { id: latest.id, at: latest.at, text: blockAfter(latest.text, "Updated review comment"), previous: area.value };
      try { localStorage.setItem(DRAFT_KEY, JSON.stringify(stored)); } catch (error) { console.error(error); }
      applyReviewDraft(stored, !first);
    } else if (stored && !stored.undone && !loadedOnce && (area.value === stored.previous || area.value === stored.text)) {
      // A reload shows the page's original text again: put the accepted update back. Later edits of mine are kept.
      applyReviewDraft(stored, false);
    }
    loadedOnce = true;
  }

  // Go deeper answers in the chat instead of starting a background session.
  document.addEventListener("click", event => {
    const button = event.target.closest('[data-ask="send"]');
    if (!button) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    const card = button.closest("article.finding");
    const text = el => (el ? el.textContent.trim().replace(/\s+/g, " ") : "");
    const status = card.querySelector("header .post-status");
    const tags = [...card.querySelectorAll("header .pill, header .tag")].map(text).join(", ");
    const where = card.querySelector("a.path");
    const thread = [...card.querySelectorAll(".gh-comment")].map(c =>
      "- " + (text(c.querySelector(".gh-meta b")) === "you" ? "Me" : text(c.querySelector(".gh-meta b")) || "Someone") + ": " + text(c.querySelector(".gh-body")));
    const question = [
      'Go deeper on the finding "' + text(card.querySelector("h3")) + '"' + (tags ? " (" + tags + ")" : "") + ".",
      where ? "Where: " + text(where) : "",
      "Summary on the page: " + [...card.querySelectorAll(".field.plain li")].map(text).join(" "),
      thread.length ? "The GitHub thread on it so far:\n" + thread.join("\n") + "\nWeigh these replies: if the author says it's intentional or explains why it can't happen, check that claim against the code and say whether it holds." : "",
      "Verify it against the code at the reviewed commit and on the base branch before explaining. Then, in plain words with short sections: how this part works today, what the PR changes, a step-by-step example of it going wrong, whether the finding is real and how serious, and the fix with code.",
    ].filter(Boolean).join("\n");
    window.prChat.ask(question).then(() => {
      if (status) { status.textContent = "Answering in the chat."; status.className = "post-status ok"; }
    }).catch(error => {
      console.error(error);
      if (status) { status.textContent = "Not asked: " + error.message; status.className = "post-status err"; }
    });
  }, true);

  // For other widgets on the page (the thread reply box asks through the chat).
  window.prChat = {
    blockAfter,
    markdown: text => (window.marked ? markdown(text) : null),
    busy: () => messages.some(m => m.state === "pending"),
    messages: () => messages,
    async ask(question) {
      setOpen(true);
      input.value = question;
      await ask();
    },
  };

  function setOpen(open) {
    root.classList.toggle("open", open);
    document.documentElement.classList.toggle("pr-chat-docked", open && docked());
    sessionStorage.setItem(OPEN_KEY, open ? "1" : "");
    if (open) { input.focus(); log.scrollTop = log.scrollHeight; }
  }

  root.querySelector(".fab").addEventListener("click", () => setOpen(!root.classList.contains("open")));
  root.querySelector("[data-close]").addEventListener("click", () => setOpen(false));
  root.querySelector("[data-clear]").addEventListener("click", async () => {
    if (!messages.length || !window.confirm("Clear this conversation?")) return;
    try { await post("chat-clear", {}); showError(""); } catch (error) { console.error(error); showError(error.message); }
  });
  async function rewind(id) {
    await post("chat-rewind", { id });
    showError("");
  }
  log.addEventListener("click", async event => {
    const button = event.target.closest("[data-copy], [data-edit], [data-rewind]");
    if (!button || button.disabled) return;
    const id = button.dataset.copy || button.dataset.edit || button.dataset.rewind;
    const message = messages.find(m => m.id === id);
    if (!message) return;
    try {
      if (button.dataset.copy) {
        await navigator.clipboard.writeText(message.text);
        button.innerHTML = ICONS.check;
        button.dataset.tip = "Copied";
        setTimeout(() => { button.innerHTML = ICONS.copy; button.dataset.tip = "Copy"; }, 1500);
      } else if (button.dataset.rewind) {
        if (!window.confirm("Remove this question and everything after it?")) return;
        await rewind(id);
      } else {
        await rewind(id);
        input.value = message.text;
        input.dispatchEvent(new Event("input"));
        input.focus();
      }
    } catch (error) {
      console.error(error);
      showError(error.message);
    }
  });
  send.addEventListener("click", ask);
  input.addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); ask(); }
    if (event.key === "Escape") setOpen(false);
  });
  input.addEventListener("input", () => { input.style.height = ""; input.style.height = Math.min(input.scrollHeight, 140) + "px"; });

  fetch("/api/reviewers?key=" + encodeURIComponent(KEY)).then(r => r.json()).then(info => {
    select.innerHTML = info.enabled.map(r => `<option value="${esc(r.id)}" ${r.id === info.default ? "selected" : ""}>${esc(r.label)}</option>`).join("");
    showLogo();
  }).catch(error => console.error(error));

  if (!window.marked) {
    const script = document.createElement("script");
    script.src = "https://cdnjs.cloudflare.com/ajax/libs/marked/12.0.2/marked.min.js";
    script.onload = render;
    document.head.append(script);
  }
  window.claude.use("db").then(db => db.collection("chat").onSnapshot(snapshot => {
    messages = snapshot.docs.map(d => ({ id: d.id, ...d.data() })).sort((a, b) => a.id < b.id ? -1 : 1);
    render();
    watchReviewDraft();
  })).catch(error => console.error(error));
  render();
  if (sessionStorage.getItem(OPEN_KEY)) setOpen(true);
})();
</script>
"""


LEAN = r"""
<style>
  a.back-to-inbox { display: inline-block; margin: 0 0 16px; padding: 6px 12px; border: 1px solid var(--line, #2c3330); border-radius: 8px;
    color: var(--fg, #e4e8e5); text-decoration: none; font: 500 13.5px -apple-system, "Segoe UI", sans-serif; }
  a.back-to-inbox:hover { border-color: var(--accent, #6cc4ad); color: var(--accent, #6cc4ad); }
  .lean-summary { border: 1px solid var(--line, #2c3330); background: var(--surface, #1a1e1c); border-radius: 12px;
    padding: 16px 18px; margin: 18px 0 8px; display: grid; gap: 12px; }
  .bigger-picture { margin: 18px 0 0; }
  .bigger-picture .label { font-size: 11.5px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted, #98a39d); font-weight: 600; margin-bottom: 6px; }
  .bigger-picture p, .bigger-picture li { margin: 0; font-size: 15px; line-height: 1.6; max-width: none; }
  .bigger-picture > * + * { margin-top: 8px; }
  .bigger-picture ul { margin-bottom: 0; padding-left: 22px; }
  .bigger-picture li + li { margin-top: 2px; }
  .lean-summary .row { display: grid; grid-template-columns: 96px 1fr; gap: 12px; align-items: baseline; }
  .lean-summary .label { font-size: 11.5px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted, #98a39d); font-weight: 600; }
  .lean-summary .value { font-size: 15px; line-height: 1.5; }
  .lean-summary .verdict-word { font-weight: 700; }
  .lean-summary.blocking .verdict-word { color: var(--high, #f0706a); }
  .lean-summary.nits .verdict-word { color: var(--med, #e0a84a); }
  .lean-summary.ok .verdict-word { color: var(--ok, #6fc285); }
  .lean-summary ul { margin: 0; padding: 0; list-style: none; display: grid; gap: 4px; }
  .lean-summary li a { color: var(--fg, #e4e8e5); text-decoration: none; }
  .lean-summary li a:hover { color: var(--accent, #6cc4ad); }
  .lean-summary li .pill { margin-right: 6px; }
  .lean-summary .none { color: var(--muted, #98a39d); }
  .lean-summary .none a { color: var(--accent, #6cc4ad); }
  details.lean-background { border: 1px solid var(--line, #2c3330); border-radius: 12px; padding: 0 18px; margin: 22px 0; }
  details.lean-background > summary { cursor: pointer; padding: 14px 0; font-weight: 600; list-style: none; color: var(--fg, #e4e8e5); }
  details.lean-background > summary::-webkit-details-marker { display: none; }
  details.lean-background > summary::before { content: "▸  "; color: var(--muted, #98a39d); }
  details.lean-background[open] > summary::before { content: "▾  "; }
  details.lean-background > summary .hint { color: var(--muted, #98a39d); font-weight: 400; margin-left: 6px; }
  details.lean-background[open] { padding-bottom: 14px; }
  article.finding.waiting[data-source="bugbot"] header .pill + .tag { display: inline; }
  article.finding.folded:not(.waiting):not(.ignored) > :not(header) { display: none; }
  article.finding.folded:not(.waiting):not(.ignored) header .ask { display: none; }
  article.finding.folded:not(.waiting):not(.ignored) { padding-block: 12px; }
  article.finding:not(.waiting):not(.ignored) header h3 { cursor: pointer; }
  article.finding:not(.waiting):not(.ignored) header h3::after { content: "  ▾"; color: var(--muted, #98a39d); font-weight: 400; }
  article.finding.folded:not(.waiting):not(.ignored) header h3::after { content: "  ▸"; }
  article.finding [data-expand] { display: none !important; }
</style>
<script>
(function () {
  const wrap = document.querySelector(".wrap") || document.body;
  const OPEN_KEY = "lean-open:" + location.pathname;
  const opened = new Set(JSON.parse(sessionStorage.getItem(OPEN_KEY) || "[]"));
  const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  // The desktop app's tab bar has the inbox, so only a browser tab gets the back link.
  if (/^(127\.0\.0\.1|localhost)$/.test(location.hostname) && !navigator.userAgent.includes("Electron") && !document.querySelector(".back-to-inbox")) {
    const back = document.createElement("a");
    back.className = "back-to-inbox";
    back.href = "/";
    back.textContent = "← Inbox";
    const nav = document.querySelector("nav.side");
    if (nav && getComputedStyle(nav).display !== "none") nav.prepend(back);
    else (document.querySelector("h1") || wrap.firstElementChild || wrap).before(back);
  }
  const cards = [...document.querySelectorAll("article.finding")];
  const cardKey = card => card.dataset.card || card.querySelector("h3")?.textContent.trim();

  function saveOpen() { sessionStorage.setItem(OPEN_KEY, JSON.stringify([...opened])); }
  function setOpen(card, open) {
    card.classList.toggle("folded", !open);
    open ? opened.add(cardKey(card)) : opened.delete(cardKey(card));
    saveOpen();
  }
  cards.forEach(card => {
    card.classList.toggle("folded", !opened.has(cardKey(card)));
    card.querySelector("header h3")?.addEventListener("click", () => {
      if (card.classList.contains("waiting") || card.classList.contains("ignored")) return;
      setOpen(card, card.classList.contains("folded"));
    });
  });

  // A BugBot or fixed card whose thread went quiet gets the same fold as every other card, with the thread's
  // state ("resolved", "fixed in 1a2b3c4") as a tag, in place of the template's one-line "waiting" row.
  function threadState(card) {
    // Only touch the class when it's there: a no-op remove still writes the attribute and would wake the observer.
    if (card.classList.contains("waiting")) card.classList.remove("waiting");
    const quiet = card.querySelector("[data-expand]") && !card.querySelector("[data-expand]").hidden;
    const label = quiet ? (card.querySelector("h3")?.dataset.waitLabel || "") : "";
    const text = label === "BugBot" ? "" : label.charAt(0).toLowerCase() + label.slice(1);
    const header = card.querySelector("header");
    let tag = header.querySelector(".thread-state");
    // The page was written while the thread was open; the live state replaces that tag.
    header.querySelectorAll(".tag:not(.thread-state)").forEach(t => {
      const stale = t.textContent.trim().toLowerCase() === "open" && text !== "";
      if (t.hidden !== stale) t.hidden = stale;
    });
    const shown = [...header.querySelectorAll(".tag:not(.thread-state)")].map(t => t.textContent.trim().toLowerCase());
    const fixed = shown.some(t => /^fixed (later )?in /.test(t));
    if (!text || fixed || shown.some(t => t.startsWith(text.toLowerCase()))) return tag?.remove();
    if (!tag) {
      tag = Object.assign(document.createElement("span"), { className: "tag thread-state" });
      (header.querySelector(".tag:last-of-type") || header.querySelector(".pill") || header.firstElementChild).after(tag);
    }
    if (tag.textContent !== text) tag.textContent = text;
  }
  cards.forEach(threadState);
  new MutationObserver(changes => new Set(changes.map(c => c.target.closest("article.finding"))).forEach(card => card && threadState(card)))
    .observe(wrap, { subtree: true, attributes: true, attributeFilter: ["class", "hidden", "data-wait-label"] });

  const background = ["start", "what", "architecture"].map(id => document.getElementById(id)).filter(Boolean);
  if (background.length) {
    const details = document.createElement("details");
    details.className = "lean-background";
    details.innerHTML = '<summary>Background<span class="hint">a worked example, the code before this PR, the diagram</span></summary>';
    const first = background[0];
    const stopIds = new Set(["start", "what", "architecture"]);
    first.before(details);
    let node = first;
    while (node && !(node.tagName === "H2" && !stopIds.has(node.id))) {
      const next = node.nextElementSibling;
      if (node.classList?.contains("sync-bar")) { node = next; continue; }
      details.append(node);
      node = next;
    }
  }

  document.querySelectorAll("h2").forEach(h2 => {
    const count = h2.querySelector(".count");
    if (!count || count.textContent.trim() !== "0" || !h2.id) return;
    const hide = [h2];
    let node = h2.nextElementSibling;
    while (node && node.tagName !== "H2" && !node.matches(".sync-bar, .review-box, .verdict, article, section, figure, details")) {
      hide.push(node);
      node = node.nextElementSibling;
    }
    hide.forEach(el => { el.hidden = true; });
    document.querySelectorAll(`nav.side a[href="#${CSS.escape(h2.id)}"]`).forEach(link => { link.hidden = true; });
  });

  function openTarget(id) {
    const target = id && document.getElementById(id);
    if (!target) return;
    const inBackground = target.closest("details.lean-background");
    if (inBackground) inBackground.open = true;
    const card = target.closest("article.finding");
    if (card) setOpen(card, true);
  }
  document.addEventListener("click", event => {
    const link = event.target.closest('a[href^="#"]');
    if (link) openTarget(link.getAttribute("href").slice(1));
  });
  // #thread=<box key>: a notification's link to one GitHub thread on this page.
  function openThread() {
    const match = location.hash.match(/^#thread=(.+)$/);
    if (!match) return false;
    const key = decodeURIComponent(match[1]);
    const holder = [...document.querySelectorAll("[data-thread]")].find(el => el.dataset.thread === key) || document.getElementById(key);
    const card = holder && holder.closest("article.finding");
    if (!card) return false;
    const inBackground = card.closest("details.lean-background");
    if (inBackground) inBackground.open = true;
    const reveal = () => {
      setOpen(card, true);
      const show = card.querySelector("[data-expand]");
      if (card.classList.contains("waiting") && show) show.click();
      (card.querySelector(".gh-thread:not([hidden])") || card).scrollIntoView({ block: "start", behavior: "smooth" });
    };
    reveal();
    setTimeout(reveal, 1500);
    return true;
  }
  window.addEventListener("hashchange", openThread);
  if (location.hash && !openThread()) openTarget(location.hash.slice(1));

  if (document.querySelector(".lean-summary")) return;
  const verdictBox = document.querySelector(".verdict");
  const verdictText = (verdictBox?.innerText || "").trim();
  const word = (verdictBox?.querySelector("strong")?.innerText || verdictText.split(/[.:]/)[0] || "").trim().replace(/\.$/, "");
  const rest = verdictText.slice(verdictText.indexOf(word) + word.length).replace(/^[.:]\s*/, "");
  const firstSentence = rest.split(/(?<=\.)\s/)[0] || "";
  const outcome = verdictBox?.classList.contains("ok") ? "ok" : verdictBox?.classList.contains("nits") ? "nits" : "blocking";
  const open = cards.filter(card => !card.classList.contains("waiting") && !card.classList.contains("ignored") && card.dataset.status !== "fixed");
  const sev = card => (card.querySelector(".pill")?.className.match(/sev-(\w+)/) || [, "low"])[1];
  const order = { high: 0, medium: 1, med: 1, low: 2, nit: 3 };
  open.sort((a, b) => (order[sev(a)] ?? 2) - (order[sev(b)] ?? 2));
  cards.forEach((card, i) => { if (!card.id) card.id = "finding-" + (card.dataset.card || i); });
  const summaryText = typeof REVIEW !== "undefined" && REVIEW.summary ? REVIEW.summary : "";
  const needs = open.slice(0, 3).map(card => {
    const pill = card.querySelector(".pill");
    const num = card.querySelector("header .num");
    const ref = num ? `<a class="ref-num" href="#${esc(card.id)}" style="--ref: ${getComputedStyle(num).backgroundColor}">${esc(num.textContent.trim())}</a> ` : "";
    return `<li>${ref}<a href="#${esc(card.id)}">${pill ? pill.outerHTML : ""}${esc(card.querySelector("h3")?.textContent.trim())}</a></li>`;
  }).join("") + (open.length > 3 ? `<li class="none">and ${open.length - 3} more below</li>` : "");
  const box = document.createElement("section");
  box.className = "lean-summary " + outcome;
  box.innerHTML = (summaryText ? `<div class="row"><span class="label">This PR</span><span class="value">${esc(summaryText)}</span></div>` : "")
    + (verdictBox ? `<div class="row"><span class="label">Verdict</span><span class="value"><span class="verdict-word">${esc(word)}.</span> ${esc(firstSentence)}</span></div>` : "")
    + `<div class="row"><span class="label">Needs you</span><span class="value">${open.length ? `<ul>${needs}</ul>`
      : '<span class="none">Nothing open. <a href="#verdict">Review it below</a>.</span>'}</span></div>`;
  const anchor = document.querySelector("section.video") || wrap.querySelector(".links")?.nextElementSibling || wrap.querySelector("h2");
  anchor ? anchor.before(box) : wrap.prepend(box);
  // Older pages' headings, renamed so each says whose state it shows: the code before the PR, or the PR's change.
  document.querySelectorAll("section.start h3").forEach(h => { if (/^how it works today in code$/i.test(h.textContent.trim())) h.textContent = "The code before this PR"; });
  document.querySelectorAll('h2#what, nav.side a[href="#what"]').forEach(el => {
    const text = [...el.childNodes].find(n => n.nodeType === 3 && /what it does/i.test(n.data));
    if (text) text.data = text.data.replace(/what it does/i, "What this PR changes");
  });
  // The effort this PR is one step of comes first: it's the context the verdict and findings assume.
  const bigHead = [...document.querySelectorAll("section.start h3")].find(h => /bigger picture/i.test(h.textContent));
  // A paragraph, or a paragraph, the list of earlier PRs and a paragraph on where this one fits.
  const bigParts = [];
  const first = bigHead?.nextElementSibling;
  if (first?.tagName === "P") {
    bigParts.push(first);
    const list = first.nextElementSibling;
    if (list && /^(UL|OL)$/.test(list.tagName)) {
      bigParts.push(list);
      if (list.nextElementSibling?.tagName === "P") bigParts.push(list.nextElementSibling);
    }
  }
  if (bigParts.length) {
    const big = document.createElement("section");
    big.className = "bigger-picture";
    big.innerHTML = '<div class="label">The bigger picture</div>';
    big.append(...bigParts);
    bigHead.remove();
    box.before(big);
  }
  // Top to bottom: the bigger picture, the folded background, the video, then the verdict and what needs you.
  const sections = [document.querySelector(".bigger-picture"), document.querySelector("details.lean-background"),
    document.querySelector("section.video"), box].filter(Boolean);
  sections.slice(1).forEach((el, i) => sections[i].after(el));
})();
</script>
"""


CODE = r"""
<style>
  /* A finding's number, wherever the verdict or the chat mentions it: the same circle as on its card, linked to it. */
  a.ref-num { display: inline-grid; place-items: center; min-width: 1.45em; height: 1.45em; padding: 0 .3em; box-sizing: border-box;
    border-radius: 999px; background: var(--ref, var(--med, #e0a84a)); color: #fff !important; text-decoration: none !important;
    font: 700 .74em/1 ui-monospace, SFMono-Regular, Menlo, monospace; vertical-align: .12em; margin: 0 .12em; position: relative; cursor: pointer; }
  a.ref-num:hover { filter: brightness(1.15); }
  a.ref-num[data-tip]:hover::after { content: attr(data-tip); position: absolute; bottom: calc(100% + 6px); left: 50%; transform: translateX(-50%);
    width: max-content; max-width: 320px; white-space: normal; text-align: left; padding: 6px 9px; border-radius: 7px; z-index: 20;
    background: var(--fg, #e6e9ee); color: var(--bg, #111418); font: 500 12.5px/1.4 var(--sans, -apple-system, sans-serif); pointer-events: none; }
  #pr-chat a.ref-num[data-tip]:hover::after { left: 0; transform: none; }
  article.finding header .tag.status-resolved { color: var(--ok, #6fc285); border-color: var(--ok, #6fc285); }
  article.finding header .tag[data-gh] { cursor: pointer; position: relative; }
  article.finding header .tag[data-gh]:hover { filter: brightness(1.25); text-decoration: underline; }
  article.finding header .tag[data-gh]:hover::after { content: attr(data-gh); position: absolute; bottom: calc(100% + 6px); left: 0;
    width: max-content; padding: 6px 9px; border-radius: 7px; z-index: 20; background: var(--fg, #e6e9ee); color: var(--bg, #111418);
    font: 500 12.5px/1.4 var(--sans, -apple-system, sans-serif); text-transform: none; letter-spacing: normal; pointer-events: none; }
  /* A finding's parts look like what they are: plain words to read (blue), a comment you send to GitHub (violet). */
  article.finding .field.plain { background: color-mix(in srgb, var(--accent, #6c9cf0) 9%, var(--surface, #1a1e24)); border-left: 3px solid var(--accent, #6c9cf0);
    border-radius: 0 8px 8px 0; padding: 12px 14px; }
  article.finding .field.plain > b { display: flex; align-items: center; gap: 7px; color: var(--accent, #6c9cf0); }
  article.finding .field.plain > b::before, article.finding .post > label::before, .review-box > label::before { content: ""; width: 14px; height: 14px; flex: none; background: currentColor;
    -webkit-mask: var(--icon) center / contain no-repeat; mask: var(--icon) center / contain no-repeat; }
  article.finding .field.plain > b::before { --icon: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M15 14c.2-1 .7-1.7 1.5-2.5 1-.9 1.5-2.2 1.5-3.5A6 6 0 0 0 6 8c0 1 .2 2.2 1.5 3.5.7.7 1.3 1.5 1.5 2.5'/%3E%3Cpath d='M9 18h6'/%3E%3Cpath d='M10 22h4'/%3E%3C/svg%3E"); }
  article.finding .post, .review-box { margin-top: 16px; padding: 12px 14px 14px; border: 1px solid color-mix(in srgb, var(--violet, #a371f7) 45%, var(--line, #2a3039));
    border-radius: 10px; background: color-mix(in srgb, var(--violet, #a371f7) 7%, var(--surface, #1a1e24)); }
  article.finding .post > label, .review-box > label { display: flex; align-items: center; gap: 7px; color: var(--violet, #a371f7); }
  article.finding .post > label::before, .review-box > label::before { --icon: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M15 22v-4a4.8 4.8 0 0 0-1-3.5c3 0 6-2 6-5.5.08-1.25-.27-2.48-1-3.5.28-1.15.28-2.35 0-3.5 0 0-1 0-3 1.5-2.64-.5-5.36-.5-8 0C6 2 5 2 5 2c-.3 1.15-.3 2.35 0 3.5A5.403 5.403 0 0 0 4 9c0 3.5 3 5.5 6 5.5-.39.49-.68 1.05-.85 1.65-.17.6-.22 1.23-.15 1.85v4'/%3E%3Cpath d='M9 18c-4.51 2-5-2-7-2'/%3E%3C/svg%3E"); }
  article.finding .post textarea, .review-box textarea { background: var(--bg, #111418); border-color: color-mix(in srgb, var(--violet, #a371f7) 35%, var(--line, #2a3039));
    font: 14px/1.55 var(--sans, -apple-system, sans-serif); padding: 10px 12px; }
  article.finding .post textarea:focus-visible, .review-box textarea:focus-visible { outline-color: var(--violet, #a371f7); }
  /* GitHub's comment box: a rendered preview first, the raw Markdown one click away. */
  .md-tabs { display: flex; gap: 2px; margin: 0 0 8px; }
  .md-tabs button { font: 500 12.5px var(--sans, -apple-system, sans-serif); padding: 4px 10px; border-radius: 6px; border: 1px solid transparent;
    background: none; color: var(--muted, #93a0b0); cursor: pointer; }
  .md-tabs button:hover { color: var(--fg, #e6e9ee); }
  .md-tabs button.on { background: var(--bg, #111418); border-color: color-mix(in srgb, var(--violet, #a371f7) 35%, var(--line, #2a3039)); color: var(--fg, #e6e9ee); }
  .md-preview { background: var(--bg, #111418); border: 1px solid color-mix(in srgb, var(--violet, #a371f7) 35%, var(--line, #2a3039)); border-radius: 8px;
    padding: 10px 14px; font: 14px/1.6 var(--sans, -apple-system, sans-serif); color: var(--fg, #e6e9ee); min-height: 3lh; overflow-wrap: anywhere; }
  .md-preview[hidden] { display: none; }
  .md-preview p, .md-preview li { max-width: none; }
  .md-preview > :first-child { margin-top: 0; }
  .md-preview > :last-child { margin-bottom: 0; }
  .md-preview code { background: var(--code-bg, #20252d); padding: 1px 5px; border-radius: 4px; font-size: 12.5px; }
  .md-preview pre { background: var(--code-bg, #20252d); padding: 10px 12px; border-radius: 6px; overflow-x: auto; }
  .md-preview pre code { background: none; padding: 0; }
  .md-preview .empty { color: var(--muted, #93a0b0); }
  /* Text boxes are as tall as their text, so nothing needs resizing by hand. */
  textarea:not(#pr-chat textarea) { field-sizing: content; height: auto; min-height: 3lh; max-height: none; resize: none; overflow: hidden; }
  .code-when { font-size: 12.5px; font-weight: 600; margin: 10px 0 -2px; }
  .code-when.before { color: var(--muted, #98a39d); }
  .code-when.after { color: var(--ok, #6fc285); }
  .before-after { display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 14px; margin: 8px 0 14px; }
  .before-after > div { min-width: 0; }
  .before-after a.path { display: block; font-size: 12.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .before-after pre, .before-after pre code { margin: 4px 0 0; white-space: pre-wrap; overflow-wrap: anywhere; }
  .code-when.fix { color: var(--accent, #6c9cf0); }
  article.finding.ref-flash { animation: ref-flash 1.4s ease-out; }
  @keyframes ref-flash { 0%, 40% { box-shadow: 0 0 0 3px var(--accent, #6c9cf0); } 100% { box-shadow: 0 0 0 3px transparent; } }
  .hljs-keyword, .hljs-selector-tag, .hljs-meta .hljs-keyword { color: var(--hl-keyword); }
  .hljs-string, .hljs-regexp, .hljs-addition, .hljs-meta .hljs-string { color: var(--hl-string); }
  .hljs-number, .hljs-literal, .hljs-symbol, .hljs-attr, .hljs-attribute, .hljs-variable.constant_, .hljs-selector-attr { color: var(--hl-number); }
  .hljs-comment, .hljs-quote, .hljs-meta { color: var(--hl-comment); font-style: italic; }
  .hljs-title, .hljs-title.function_, .hljs-section, .hljs-selector-id, .hljs-selector-class { color: var(--hl-title); }
  .hljs-built_in, .hljs-type, .hljs-title.class_, .hljs-variable, .hljs-template-variable, .hljs-params .hljs-variable, .hljs-name, .hljs-tag { color: var(--hl-type); }
  .hljs-deletion { color: var(--hl-keyword); }
</style>
<script>
(function () {
  // Finding numbers: "(1, 4)" or "#2" in prose becomes the card's own numbered circle, linked to the card.
  function numbered() {
    const map = new Map();
    document.querySelectorAll("article.finding").forEach((card, i) => {
      const num = card.querySelector("header .num");
      if (!num) return;
      if (!card.id) card.id = "finding-" + (card.dataset.card || i);
      map.set(num.textContent.trim(), { card, color: getComputedStyle(num).backgroundColor, title: card.querySelector("h3")?.textContent.replace(/[▸▾]/g, "").trim() || "" });
    });
    return map;
  }
  function badge(n, info) {
    const a = document.createElement("a");
    a.className = "ref-num";
    a.href = "#" + info.card.id;
    a.textContent = n;
    a.dataset.tip = info.title;
    a.style.setProperty("--ref", info.color);
    return a;
  }
  const REF = /\((\d+(?:\s*,\s*\d+)*)\)|#(\d+)\b/g;
  const HAS_REF = new RegExp(REF.source);
  function linkNumbers(root, map) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode: node => node.parentElement.closest("code, pre, a, .num, textarea, script, style") ? NodeFilter.FILTER_REJECT
        : HAS_REF.test(node.data) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP,
    });
    // An answer often writes the number as code: `#2`.
    root.querySelectorAll("code").forEach(code => {
      const n = (code.textContent.trim().match(/^#(\d+)$/) || [])[1];
      if (n && map.has(n) && !code.closest("pre")) code.replaceWith(badge(n, map.get(n)));
    });
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    nodes.forEach(node => {
      const parts = [];
      let last = 0;
      node.data.replace(REF, (match, list, single, at) => {
        const nums = (list || single).split(/\s*,\s*/);
        if (!nums.every(n => map.has(n))) return match;
        parts.push(document.createTextNode(node.data.slice(last, at)), ...nums.map(n => badge(n, map.get(n))));
        last = at + match.length;
        return match;
      });
      if (!parts.length) return;
      parts.push(document.createTextNode(node.data.slice(last)));
      node.replaceWith(...parts);
    });
  }
  // "#24466" in prose is a PR in this repo: link it to GitHub. Finding numbers were already turned into badges.
  const PR_REF = /#(\d{3,})\b/g;
  function linkPullRequests(root) {
    if (typeof REVIEW === "undefined") return;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode: node => node.parentElement.closest("code, pre, a, .num, textarea, script, style, button, .md-tabs") ? NodeFilter.FILTER_REJECT
        : /#\d{3,}\b/.test(node.data) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP,
    });
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    nodes.forEach(node => {
      const parts = [];
      let last = 0;
      node.data.replace(PR_REF, (match, n, at) => {
        const a = document.createElement("a");
        a.href = `https://github.com/${REVIEW.repo}/pull/${n}`;
        a.target = "_blank";
        a.rel = "noopener";
        a.textContent = match;
        parts.push(document.createTextNode(node.data.slice(last, at)), a);
        last = at + match.length;
        return match;
      });
      parts.push(document.createTextNode(node.data.slice(last)));
      node.replaceWith(...parts);
    });
  }
  document.addEventListener("click", event => {
    const ref = event.target.closest("a.ref-num");
    if (!ref) return;
    const card = document.getElementById(ref.getAttribute("href").slice(1));
    if (!card) return;
    event.preventDefault();
    card.scrollIntoView({ block: "start", behavior: "smooth" });
    card.classList.remove("ref-flash");
    void card.offsetWidth;
    card.classList.add("ref-flash");
  });

  // Syntax colors: a fenced block's language when it names one, the file's extension for a GitHub diff,
  // otherwise highlight.js's best guess among the languages these PRs use (left plain when it can't tell).
  const GUESS = ["ruby", "python", "typescript", "javascript", "sql", "yaml", "bash", "json", "xml", "css", "go"];
  function colorBlock(el, lang) {
    const text = el.textContent;
    const result = lang && hljs.getLanguage(lang) ? hljs.highlight(text, { language: lang, ignoreIllegals: true })
      : hljs.highlightAuto(text, GUESS);
    if (!lang && result.relevance < 5) return;
    el.innerHTML = result.value;
  }
  function colorCode(root) {
    root.querySelectorAll("pre:not([data-hl])").forEach(pre => {
      pre.dataset.hl = "1";
      const code = pre.querySelector("code") || pre;
      colorBlock(code, (code.className.match(/language-([\w+-]+)/) || [])[1] || pre.dataset.lang);
    });
    root.querySelectorAll(".gh-hunk-code:not([data-hl])").forEach(block => {
      block.dataset.hl = "1";
      const ext = (block.closest(".gh-hunk")?.querySelector(".gh-hunk-path code")?.textContent.match(/\.(\w+)$/) || [])[1];
      if (!ext || !hljs.getLanguage(ext)) return;
      block.querySelectorAll(".gh-src").forEach(src => { src.innerHTML = hljs.highlight(src.textContent, { language: ext, ignoreIllegals: true }).value; });
    });
  }

  // "fixed in 1a2b3c4" opens that commit on GitHub, "resolved" opens the card's thread.
  const threadLink = tag => tag.closest("article.finding")?.querySelector(".gh-thread .gh-head a[href]")?.href || "";
  document.addEventListener("click", event => {
    const tag = event.target.closest("article.finding header .tag[data-gh]");
    if (!tag) return;
    event.stopPropagation();
    const sha = (tag.textContent.trim().match(/^fixed in ([0-9a-f]{7,40})$/i) || [])[1];
    const url = sha && typeof REVIEW !== "undefined" ? `https://github.com/${REVIEW.repo}/commit/${sha}` : threadLink(tag);
    if (url) window.open(url, "_blank", "noopener");
  });

  // Every snippet says whose code it is, from the commit its file link points at: Start here links the
  // base branch (before this PR), the rest link the reviewed commit (with this PR).
  const shaOf = a => ((a?.getAttribute("href") || "").match(/\/blob\/([0-9a-f]{7,40})\//) || [])[1];
  function shortenPairPaths() {
    document.querySelectorAll(".before-after a.path:not([data-full])").forEach(a => {
      a.dataset.full = a.textContent;
      a.title = a.textContent;
      a.textContent = a.textContent.split("/").pop();
    });
  }

  function labelSnippets() {
    const base = new Set([...document.querySelectorAll("section.start a.path, .before-after > div:first-child:not(:last-child) a.path")].map(shaOf).filter(Boolean));
    const head = typeof REVIEW !== "undefined" ? REVIEW.commit : "";
    document.querySelectorAll("pre:not([data-when])").forEach(pre => {
      pre.dataset.when = "";
      if (pre.closest("#pr-chat, .gh-thread, .md-preview")) return;
      let link = null;
      for (let el = pre.previousElementSibling, i = 0; el && i < 3 && !link; el = el.previousElementSibling, i++) {
        if (el.tagName === "PRE") break;
        link = el.matches("a.path") ? el : el.querySelector("a.path:last-of-type");
      }
      const sha = shaOf(link);
      const nearest = link || [...(pre.closest("article, section, details") || document).querySelectorAll("a.path")]
        .filter(a => a.compareDocumentPosition(pre) & Node.DOCUMENT_POSITION_FOLLOWING).pop();
      const ext = (nearest?.textContent.match(/\.(\w+)(?::\d+)?\s*$/) || [])[1];
      if (ext) pre.dataset.lang = ext;
      if (!sha) {
        let el = pre.previousElementSibling;
        while (el && !/^possible fix$/i.test(el.textContent.trim())) el = el.previousElementSibling;
        if (!el) return;
        const label = Object.assign(document.createElement("div"), { className: "code-when fix", textContent: "Suggested fix, not in this PR" });
        pre.dataset.when = "fix";
        return pre.before(label);
      }
      const before = base.has(sha) && sha !== head;
      const label = document.createElement("div");
      label.className = "code-when " + (before ? "before" : "after");
      label.textContent = before ? "Before this PR" : `With this PR, at commit ${sha.slice(0, 7)}`;
      pre.dataset.when = before ? "before" : "after";
      (pre.closest(".before-after") ? link : pre).before(label);
    });
  }

  // Comment boxes open on a preview of what GitHub will show; Write shows the Markdown.
  function previewTabs() {
    document.querySelectorAll("article.finding .post textarea, .review-box textarea").forEach(area => {
      if (area.dataset.md) return;
      area.dataset.md = "1";
      const tabs = document.createElement("div");
      tabs.className = "md-tabs";
      tabs.innerHTML = '<button type="button" data-tab="preview">Preview</button><button type="button" data-tab="write">Write</button>';
      const view = document.createElement("div");
      view.className = "md-preview";
      area.before(tabs, view);
      let shown = null;
      const paint = () => {
        if (!area.hidden || shown === area.value) return;
        const html = window.prChat?.markdown(area.value);
        if (html == null) return;
        view.innerHTML = area.value.trim() ? html : '<p class="empty">Nothing to preview yet.</p>';
        shown = area.value;
      };
      const show = tab => {
        const preview = tab === "preview";
        area.hidden = preview;
        view.hidden = !preview;
        tabs.querySelectorAll("button").forEach(b => b.classList.toggle("on", b.dataset.tab === tab));
        if (preview) { shown = null; paint(); } else area.focus();
      };
      tabs.addEventListener("click", event => { const b = event.target.closest("[data-tab]"); if (b) show(b.dataset.tab); });
      // The chat rewrites drafts in place, and the renderer loads after the page: repaint when either changes.
      setInterval(paint, 1000);
      show("preview");
    });
  }

  let queued = false;
  function decorate() {
    queued = false;
    const map = numbered();
    if (map.size) document.querySelectorAll(".lean-summary .value, .verdict, article.finding header h3, #pr-chat .msg.bot .body").forEach(el => linkNumbers(el, map));
    // A fixed card says so once. "fixed in <sha>" makes a "Fixed" or "resolved" tag redundant; a fix that
    // lives in a later PR of the stack reads "fixed later in #N", which also says it's still broken here.
    document.querySelectorAll("article.finding header .tag").forEach(tag => {
      const pr = tag.textContent.trim().match(/^fixed in (#\d+)$/i);
      if (pr) tag.textContent = `fixed later in ${pr[1]}`;
    });
    document.querySelectorAll("article.finding header").forEach(header => {
      const tags = [...header.querySelectorAll(".tag")];
      if (!tags.some(t => /^fixed (later )?in /i.test(t.textContent.trim()))) return;
      tags.forEach(tag => {
        if (/^(fixed|resolved|resolved on github|still valid|still valid at head)$/i.test(tag.textContent.trim())) tag.remove();
      });
    });
    document.querySelectorAll("article.finding header .tag").forEach(tag => {
      const text = tag.textContent.trim().toLowerCase();
      const resolved = text === "resolved";
      if (tag.classList.contains("status-resolved") !== resolved) tag.classList.toggle("status-resolved", resolved);
      const sha = (text.match(/^fixed in ([0-9a-f]{7,40})$/) || [])[1];
      const tip = sha ? `Open commit ${sha} on GitHub` : resolved && threadLink(tag) ? "Open the thread on GitHub" : "";
      if ((tag.dataset.gh || "") !== tip) tip ? tag.dataset.gh = tip : delete tag.dataset.gh;
    });
    previewTabs();
    shortenPairPaths();
    document.querySelectorAll(".wrap, #pr-chat .msg.bot .body").forEach(linkPullRequests);
    labelSnippets();
    if (window.hljs) colorCode(document.body);
  }
  const soon = () => { if (!queued) { queued = true; requestAnimationFrame(decorate); } };
  new MutationObserver(soon).observe(document.body, { childList: true, subtree: true });
  if (!window.hljs) {
    const script = document.createElement("script");
    script.src = "https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/highlight.min.js";
    script.onload = soon;
    document.head.append(script);
  }
  soon();
})();
</script>
"""


SIDEBAR = r"""
<style>
  nav.side a:not([hidden]) { display: flex; align-items: center; gap: 10px; }
  /* The sticky sidebar scrolls on its own once an open glossary makes it taller than the window. */
  @media (min-width: 1180px) { nav.side { max-height: calc(100vh - 48px); overflow-y: auto; overscroll-behavior: contain; scrollbar-width: none; } }
  nav.side a svg, #inbox-tools button svg { flex: none; width: 16px; height: 16px; color: var(--muted, #98a39d); }
  nav.side a:hover svg { color: currentColor; }
  #inbox-tools button:not([hidden]) { display: inline-flex; align-items: center; gap: 8px; }
  #inbox-tools.in-side button:not([hidden]) { display: flex; gap: 10px; }
  #inbox-tools button.primary svg { color: currentColor; }
  #inbox-tools .glossary { border: 1px solid var(--line, #2c3330); border-radius: 9px; background: var(--surface, #1a1e1c);
    padding: 10px 12px; max-height: 50vh; overflow-y: auto; }
  #inbox-tools .glossary dt { font-weight: 600; font-size: 13px; color: var(--fg, #e4e8e5); }
  #inbox-tools .glossary dd { margin: 2px 0 10px; font-size: 12.5px; line-height: 1.45; color: var(--muted, #98a39d); }
  #inbox-tools .glossary dd:last-child { margin-bottom: 0; }
  #inbox-tools button[data-glossary][aria-expanded="true"] { border-color: var(--accent, #6cc4ad); }
</style>
<script>
(function () {
  const svg = path => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${path}</svg>`;
  const ICONS = {
    pr: '<circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><path d="M13 6h3a2 2 0 0 1 2 2v7"/><path d="M6 9v12"/>',
    diff: '<path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"/><path d="M9 10h6"/><path d="M12 13V7"/><path d="M9 17h6"/>',
    ticket: '<path d="M2 9a3 3 0 0 1 0 6v2a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-2a3 3 0 0 1 0-6V7a2 2 0 0 0-2-2H4a2 2 0 0 0-2 2Z"/><path d="M13 5v2"/><path d="M13 17v2"/><path d="M13 11v2"/>',
    video: '<circle cx="12" cy="12" r="10"/><path d="m10 8 6 4-6 4Z"/>',
    start: '<circle cx="12" cy="12" r="10"/><path d="m16.24 7.76-2.12 6.36-6.36 2.12 2.12-6.36Z"/>',
    what: '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>',
    architecture: '<rect x="16" y="16" width="6" height="6" rx="1"/><rect x="2" y="16" width="6" height="6" rx="1"/><rect x="9" y="2" width="6" height="6" rx="1"/><path d="M5 16v-3a1 1 0 0 1 1-1h12a1 1 0 0 1 1 1v3"/><path d="M12 12V8"/>',
    bugbot: '<path d="m8 2 1.88 1.88"/><path d="M14.12 3.88 16 2"/><path d="M9 7.13v-1a3 3 0 1 1 6 0v1"/><path d="M12 20c-3.3 0-6-2.7-6-6v-3a4 4 0 0 1 4-4h4a4 4 0 0 1 4 4v3c0 3.3-2.7 6-6 6"/><path d="M12 20v-9"/><path d="M6.53 9C4.6 8.8 3 7.1 3 5"/><path d="M6 13H2"/><path d="M3 21c0-2.1 1.7-3.9 3.8-4"/><path d="M20.97 5c0 2.1-1.6 3.8-3.5 4"/><path d="M22 13h-4"/><path d="M17.2 17c2.1.1 3.8 1.9 3.8 4"/>',
    new: '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
    people: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
    dropped: '<circle cx="12" cy="12" r="10"/><path d="m15 9-6 6"/>',
    verdict: '<path d="m14 13-7.5 7.5a2.12 2.12 0 0 1-3-3L11 10"/><path d="m16 16 6-6"/><path d="m8 8 6-6"/><path d="m9 7 8 8"/><path d="m21 11-8-8"/>',
    opinion: '<path d="M14 9a2 2 0 0 1-2 2H6l-4 4V4a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2z"/><path d="M18 9h2a2 2 0 0 1 2 2v11l-4-4h-6a2 2 0 0 1-2-2v-1"/>',
    demo: '<path d="m16 13 5.22 3.48a.5.5 0 0 0 .78-.42V7.87a.5.5 0 0 0-.75-.43L16 10.5"/><rect x="2" y="6" width="14" height="12" rx="2"/>',
    rebuild: '<path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"/><path d="M8 16H3v5"/>',
    glossary: '<path d="M2 3h6a4 4 0 0 1 4 4v14a3 3 0 0 0-3-3H2z"/><path d="M22 3h-6a4 4 0 0 0-4 4v14a3 3 0 0 1 3-3h7z"/>',
  };
  const kindOf = href => /\/pull\/\d+\/files/.test(href) ? "diff" : /\/pull\/\d+\/?$/.test(href) ? "pr"
    : /linear\.app|atlassian|jira/.test(href) ? "ticket" : (href.match(/^#(\w+)/) || [])[1];
  document.querySelectorAll("nav.side > a").forEach(a => {
    const kind = kindOf(a.getAttribute("href") || "");
    if (ICONS[kind] && !a.querySelector("svg")) a.insertAdjacentHTML("afterbegin", svg(ICONS[kind]));
  });
  // The page reads background first, then the video: the sidebar follows.
  const videoLink = document.querySelector('nav.side a[href="#video"]');
  const startLink = document.querySelector('nav.side a[href="#start"]');
  if (videoLink && startLink && videoLink.compareDocumentPosition(startLink) & Node.DOCUMENT_POSITION_FOLLOWING) startLink.after(videoLink);
  const tools = document.getElementById("inbox-tools");
  if (!tools) return;
  tools.querySelectorAll("button[data-mode]").forEach(b => {
    if (ICONS[b.dataset.mode] && !b.querySelector("svg")) b.insertAdjacentHTML("afterbegin", svg(ICONS[b.dataset.mode]));
  });

  // The concepts table from Start here: the first table before its worked example, as a glossary in the sidebar.
  const start = document.querySelector("section.start");
  let table = null;
  for (const el of start ? start.children : []) {
    if (el.tagName === "H3" && /example/i.test(el.textContent)) break;
    if (el.querySelector?.("table") || el.tagName === "TABLE") { table = el; break; }
  }
  const rows = table ? [...table.querySelectorAll("tr")].filter(tr => tr.querySelectorAll("td").length >= 2) : [];
  if (!rows.length) return;
  const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const button = document.createElement("button");
  button.type = "button";
  button.dataset.glossary = "";
  button.setAttribute("aria-expanded", "false");
  button.innerHTML = svg(ICONS.glossary) + "Glossary";
  const panel = document.createElement("dl");
  panel.className = "glossary";
  panel.hidden = true;
  panel.innerHTML = rows.map(tr => { const [term, meaning] = tr.querySelectorAll("td"); return `<dt>${term.innerHTML}</dt><dd>${meaning.innerHTML}</dd>`; }).join("");
  tools.append(button, panel);
  table.remove();
  button.addEventListener("click", () => {
    panel.hidden = !panel.hidden;
    button.setAttribute("aria-expanded", String(!panel.hidden));
  });
})();
</script>
"""


DEMO = r"""
<style>
  section.demo { margin: 22px 0; }
  section.demo video { width: 100%; border-radius: 12px; border: 1px solid var(--line, #2c3330); background: #000; display: block; }
  section.demo .demo-note { color: var(--muted, #98a39d); font-size: 13.5px; margin: 8px 0 0; }
  section.demo .demo-note.stale { color: var(--med, #e0a84a); }
  section.demo ul { margin: 10px 0 0; padding: 0; list-style: none; display: grid; gap: 4px; font-size: 14px; }
  section.demo li::before { content: "✓  "; color: var(--ok, #6fc285); }
  section.demo li.bad::before { content: "✗  "; color: var(--high, #f0706a); }
</style>
<script>
(function () {
  const info = __DEMO__;
  if (!info) return;
  const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const section = document.createElement("section");
  section.className = "demo";
  const recorded = info.status === "recorded" || info.status === "failed";
  const reviewed = typeof REVIEW !== "undefined" ? String(REVIEW.commit || "") : "";
  const stale = recorded && info.commit && reviewed && !reviewed.startsWith(String(info.commit).slice(0, 7)) && !String(info.commit).startsWith(reviewed.slice(0, 7));
  const checks = (info.checks || []).map(c => `<li class="${c.ok === false ? "bad" : ""}">${esc(c.text)}</li>`).join("");
  section.innerHTML = `<h2 id="demo">Demo: the change running on this machine</h2>`
    + (recorded && info.has_video ? `<video controls preload="metadata" playsinline src="${location.pathname.replace(/\/$/, "")}/demo.mp4"></video>` : "")
    + (info.title ? `<p class="demo-note">${esc(info.title)}</p>` : "")
    + (checks ? `<ul>${checks}</ul>` : "")
    + (stale ? `<p class="demo-note stale">Recorded on an older commit (${esc(String(info.commit).slice(0, 7))}). Record demo again to show the current one.</p>` : "")
    + (info.left_out ? `<p class="demo-note">Not shown: ${esc(info.left_out)}</p>` : "")
    + (!recorded ? `<p class="demo-note">No demo video: ${esc(info.reason || "it couldn't be recorded.")}</p>` : "");
  const after = document.querySelector("section.video") || document.querySelector(".lean-summary");
  const wrap = document.querySelector(".wrap") || document.body;
  after ? after.after(section) : wrap.prepend(section);
  const links = document.querySelector('nav.side a[href="#video"]') || document.querySelector('nav.side a[href="#start"]');
  if (links && recorded) {
    const link = links.cloneNode(false);
    link.hidden = false; link.href = "#demo"; link.textContent = "Demo";
    links.getAttribute("href") === "#video" ? links.after(link) : links.before(link);
  }
})();
</script>
"""


THREAD_REPLY = r"""
<style>
  .gh-comment .gh-body.md { white-space: normal; }
  .gh-body.md > :first-child { margin-top: 0; } .gh-body.md > :last-child { margin-bottom: 0; }
  .gh-body.md p, .gh-body.md ul, .gh-body.md ol, .gh-body.md pre, .gh-body.md blockquote { margin: 0 0 8px; }
  .gh-body.md ul, .gh-body.md ol { padding-left: 22px; }
  .gh-body.md p, .gh-body.md li { max-width: none; }
  .gh-body.md code { font: 12.5px var(--mono, ui-monospace, Menlo, monospace); background: var(--code-bg, #20252d); padding: 1px 5px; border-radius: 5px; }
  .gh-body.md pre { background: var(--code-bg, #20252d); padding: 10px 12px; border-radius: 8px; overflow-x: auto; }
  .gh-body.md pre code { background: none; padding: 0; }
  .gh-body.md blockquote { border-left: 3px solid var(--line, #2a3039); padding-left: 10px; color: var(--muted, #93a0b0); }
  .gh-body.md h1, .gh-body.md h2, .gh-body.md h3 { font-size: 14px; margin: 0 0 6px; text-transform: none; letter-spacing: 0; color: var(--fg, #e6e9ee); }
  .gh-body.md a { color: var(--accent, #6c9cf0); }
  .thread-reply { margin-top: 8px; display: grid; gap: 8px; }
  .thread-reply textarea { width: 100%; box-sizing: border-box; min-height: 160px; max-height: 60vh; field-sizing: content; resize: vertical; border-radius: 8px;
    border: 1px solid var(--line, #2c3330); background: var(--bg, #121514); color: var(--fg, #e4e8e5);
    font: 13.5px/1.5 -apple-system, "Segoe UI", sans-serif; padding: 9px 11px; }
  .thread-reply textarea:focus-visible { outline: 2px solid var(--accent, #6cc4ad); outline-offset: 1px; }
  .thread-reply .bar { display: flex; align-items: center; gap: 10px; }
  .thread-reply button { font: 500 13px -apple-system, "Segoe UI", sans-serif; border-radius: 8px; padding: 6px 14px; cursor: pointer;
    border: 1px solid var(--accent, #6cc4ad); background: var(--accent, #6cc4ad); color: var(--bg, #121514); }
  .thread-reply button:disabled { opacity: .5; cursor: default; }
  .thread-reply button.quiet { background: transparent; color: var(--fg, #e4e8e5); border-color: var(--line, #2c3330); }
  .thread-reply button.quiet:hover { border-color: var(--accent, #6cc4ad); color: var(--accent, #6cc4ad); }
  .thread-reply .note { font-size: 13px; color: var(--muted, #98a39d); }
  .thread-reply .note.err { color: var(--high, #f0706a); } .thread-reply .note.ok { color: var(--ok, #6fc285); }
  .thread-reply .note a { color: inherit; }
</style>
<script>
(function () {
  if (!/^(127\.0\.0\.1|localhost)$/.test(location.hostname)) return;
  const NAME = __NAME__;
  const idOf = container => {
    const link = container.querySelector('a[href*="#discussion_r"]');
    const match = link && link.href.match(/#discussion_r(\d+)/);
    return match ? "c" + match[1] : null;
  };

  function attach(container) {
    const thread = idOf(container);
    const existing = container.nextElementSibling && container.nextElementSibling.classList.contains("thread-reply") ? container.nextElementSibling : null;
    // The review's drafted reply for this thread moves into the thread's own box, so there's one box to edit and send.
    const draftBox = container.closest("article")?.querySelector('.post[data-reply-to="' + (thread || "").slice(1) + '"]');
    if (!thread || container.hidden) { if (existing) existing.hidden = true; if (draftBox) draftBox.hidden = false; return; }
    if (draftBox) draftBox.hidden = true;
    if (existing) { existing.hidden = false; existing.dataset.thread = thread; return; }
    const form = document.createElement("div");
    form.className = "thread-reply";
    form.dataset.thread = thread;
    form.innerHTML = '<textarea maxlength="6000" placeholder="Reply in this thread…" aria-label="Reply in this GitHub thread"></textarea>'
      + '<div class="bar"><button type="button" data-send>Reply</button><button type="button" class="quiet" data-check title="The AI reads this thread and the code, says who is right, and drafts your reply here">Check with AI</button><span class="note" role="status">Posts on GitHub as you. ⌘↵ to send.</span></div>';
    const area = form.querySelector("textarea");
    const replied = [...container.querySelectorAll(".gh-meta b")].some(b => b.textContent === "you");
    if (draftBox && !replied) area.value = draftBox.querySelector("textarea")?.value || "";
    const button = form.querySelector("[data-send]");
    const check = form.querySelector("[data-check]");
    check.addEventListener("click", async () => {
      if (!window.prChat) { say("The chat isn't available on this page.", "err"); return; }
      const comments = [...container.querySelectorAll(".gh-comment")].map(c =>
        (c.querySelector(".gh-meta b")?.textContent === "you" ? "Me" : c.querySelector(".gh-meta b")?.textContent || "Someone") + ": " + (c.querySelector(".gh-body")?.textContent || "").trim());
      const link = container.querySelector('a[href*="#discussion_r"]');
      const card = container.closest("article.finding");
      const question = [
        "Review this GitHub review thread" + (card ? ' on the finding "' + card.querySelector("h3").textContent.trim() + '"' : "") + " (" + (link ? link.href : "") + ").",
        "Check every claim in the last comment against the code at the reviewed commit; don't take either side on trust.",
        "", "The thread:", ...comments, "",
        "Answer in this order: 1) **Who is right**, in one or two sentences, with the code that shows it. 2) **What I should do**: insist, accept, or a middle ground, and why. 3) Under the heading **Draft reply**, the reply I could post, in one fenced code block: 2 to 5 sentences, polite and direct, no em dashes.",
      ].join("\n");
      const before = window.prChat.messages().length;
      check.disabled = true;
      say("Asking the AI. The answer appears in the chat, and its draft lands here.");
      try {
        await window.prChat.ask(question);
      } catch (error) {
        console.error(error);
        say("Not asked: " + error.message, "err");
        check.disabled = false;
        return;
      }
      const timer = setInterval(() => {
        const all = window.prChat.messages();
        const last = all[all.length - 1];
        if (all.length <= before || !last || last.role === "user" || last.state === "pending") return;
        clearInterval(timer);
        check.disabled = false;
        if (last.state === "failed") { say("The AI couldn't answer. See the chat.", "err"); return; }
        const draft = window.prChat.blockAfter(last.text, "Draft reply");
        if (draft && !area.value.trim()) { area.value = draft; say("Draft from the AI. Read its reasoning in the chat and edit before you send.", "ok"); }
        else say(draft ? "The AI answered in the chat. Your text here was kept." : "The AI answered in the chat.", "ok");
      }, 1500);
    });
    const note = form.querySelector(".note");
    const say = (text, kind, url) => {
      note.className = "note" + (kind ? " " + kind : "");
      note.textContent = text;
      if (url) { const a = document.createElement("a"); a.href = url; a.target = "_blank"; a.rel = "noopener"; a.textContent = " See it"; note.append(a); }
    };
    async function send() {
      const text = area.value.trim();
      if (!text) { say("Write the reply first.", "err"); return; }
      button.disabled = true;
      say("Posting…");
      try {
        const res = await fetch("/api/page/" + encodeURIComponent(NAME) + "/reply", { method: "POST",
          headers: { "Content-Type": "application/json", "X-PR-Review": "1" }, body: JSON.stringify({ thread: form.dataset.thread, text }) });
        const body = await res.json();
        if (!res.ok) throw new Error(body.error || "it couldn't be posted");
        area.value = "";
        say("Replied.", "ok", body.url);
      } catch (error) {
        console.error(error);
        say("Not posted: " + error.message, "err");
      }
      button.disabled = false;
    }
    button.addEventListener("click", send);
    area.addEventListener("keydown", event => { if ((event.metaKey || event.ctrlKey) && event.key === "Enter") send(); });
    container.after(form);
  }

  // GitHub comments are Markdown: show them rendered, through the chat's sanitizing renderer.
  function renderBodies() {
    if (!window.prChat) return;
    document.querySelectorAll(".gh-thread .gh-body:not([data-md])").forEach(body => {
      const html = window.prChat.markdown(body.textContent);
      if (html === null) return;
      body.dataset.md = "1";
      body.classList.add("md");
      body.innerHTML = html;
    });
  }
  const scan = () => { document.querySelectorAll(".gh-thread").forEach(attach); renderBodies(); };
  scan();
  setInterval(scan, 1500);
})();
</script>
"""


SUBTITLES = r"""
<style>
  section.video video::cue { font: 500 19px/1.35 -apple-system, "Segoe UI", sans-serif; background: rgba(12, 14, 13, .85); color: #f4f6f5; }
</style>
<script>
(() => {
  // Subtitles, not captions drawn into the frames, so the player keeps them above its controls.
  const video = document.querySelector("section.video video");
  if (!video) return;
  const track = document.createElement("track");
  Object.assign(track, { kind: "captions", srclang: "en", label: "Captions", default: true,
    src: location.pathname.replace(/\/$/, "") + "/video.vtt" });
  track.addEventListener("load", () => { track.track.mode = "showing"; });
  video.append(track);
})();
</script>
"""


HEADER = r"""
<style>
  .meta .author { display: inline-flex; align-items: center; gap: 6px; }
  .meta .author img { width: 20px; height: 20px; border-radius: 50%; background: rgba(255, 255, 255, .08); }
  .meta .reviewed { display: inline-flex; align-items: center; gap: 6px; }
  .meta .reviewed img { width: 16px; height: 16px; border-radius: 4px; box-shadow: 0 0 0 1px rgba(255, 255, 255, .18); }
  article.finding.waiting header h3::before { content: attr(data-wait-label) ": "; }
  article.finding.replied header h3::after { content: " (new reply)"; }
  article.finding.ignored header h3::before { content: "Ignored: "; }
  .meta .added { color: #3fb950; } .meta .removed { color: #f85149; }
</style>
<script>
(() => {
  const spans = [...document.querySelectorAll(".meta > span")];
  // "+475 −16 in 23 files": additions green, deletions red, like GitHub. Older pages wrote "· 23 files".
  const size = spans.find(s => /^\+\d/.test(s.textContent.trim()));
  if (size) size.innerHTML = size.innerHTML.replace(/^(\s*)(\+[\d,]+)\s+([−-][\d,]+)/, '$1<span class="added">$2</span> <span class="removed">$3</span>')
    .replace(/\s*·\s*(\d[\d,]* files?)/, " in $1");
  // "Reviewed 3h ago" from when the last run finished; the commit stays in the tooltip.
  const reviewed = document.querySelector(".meta .reviewed");
  const info = __REVIEWED__;
  const LOGOS = __LOGOS__;
  const at = info.at;
  if (reviewed && at) {
    const sha = reviewed.querySelector("code")?.textContent || "";
    reviewed.title = "Reviewed commit " + sha + " on " + new Date(at).toLocaleString();
    const ago = () => {
      const minutes = Math.round((Date.now() - Date.parse(at)) / 60000);
      const when = (minutes < 1 ? "just now" : minutes < 60 ? minutes + "m ago"
        : minutes < 1440 ? Math.round(minutes / 60) + "h ago" : Math.round(minutes / 1440) + "d ago");
      const logo = LOGOS[String(info.reviewer || "").split(":")[0]];
      reviewed.replaceChildren(info.label ? "Reviewed by" : "Reviewed");
      if (info.label && logo) reviewed.append(Object.assign(document.createElement("img"), { src: logo, alt: "" }));
      reviewed.append((info.label ? info.label + " " : "") + when);
    };
    ago();
    setInterval(ago, 60000);
  }
  const span = spans.find(s => /^by \S+$/.test(s.textContent.trim()));
  if (!span) return;
  const login = span.textContent.trim().slice(3);
  const img = Object.assign(document.createElement("img"), { alt: "", loading: "lazy",
    src: "https://github.com/" + encodeURIComponent(login) + ".png?size=40" });
  span.classList.add("author");
  span.replaceChildren("by", img, login);
})();
(() => {
  // Older pages list the review facts separated by dots; rewrite them as sentences.
  function footerSentences(html) {
    if (!html.includes(" · ")) return null;
    const parts = html.split(" · ").map(p => p.trim());
    let sha = "", date = "", who = "", effort = "", update = "", tail = "";
    const DATE = /^\d{1,2} [A-Z][a-z]{2} \d{4}$/;
    for (let i = 0; i < parts.length; i++) {
      const part = parts[i];
      let m;
      if ((m = part.match(/^Reviewed head (<code>[^<]+<\/code>)(?: → (Updated to .+))?$/))) { sha = m[1]; if (m[2]) update = m[2]; }
      else if ((m = part.match(/^Updated to (<code>[^<]+<\/code>) on (.+)$/))) {
        if (sha) update = part; else { sha = m[1]; date = m[2]; }
      }
      else if ((m = part.match(/^Reviewed by (.+)$/))) {
        const model = parts[i + 1] || "";
        const mm = model.match(/^(.+), (\w+)$/);
        who = m[1] + " " + (mm ? mm[1] : model);
        effort = mm ? mm[2] : "";
        i++;
      }
      else if ((m = part.match(/^\/code-review (\w+)$/))) { who = "Claude Code's /code-review"; effort = m[1]; }
      else if (DATE.test(part)) date = part;
      else if (/^Nothing goes/.test(part)) tail = part;
      else return null;
    }
    if (!sha || !who) return null;
    let text = `${who} reviewed commit ${sha}${effort ? ` at ${effort} effort` : ""}${date ? ` on ${date}` : ""}.`;
    if (update) {
      const um = update.match(/^Updated to (<code>[^<]+<\/code>) on (.+?)( \(rebase, same patch\))?$/);
      if (!um) return null;
      text += ` It was updated to ${um[1]} on ${um[2]}${um[3] ? ", a rebase with the same patch" : ""}.`;
    }
    return text + (tail ? " " + tail : "");
  }
  const footer = document.querySelector("footer");
  const text = footer && footerSentences(footer.innerHTML);
  if (text) footer.innerHTML = text;
})();
</script>
"""


THEME = r"""
<script>(() => { const l = document.createElement("link"); l.rel = "icon"; l.type = "image/svg+xml"; l.href = "/favicon.svg"; document.head.append(l); })();</script>
<style>
  /* The inbox's look, so review pages and the inbox read as one tool. */
  :root:root:root {
    --bg: #f6f7f9; --surface: #ffffff; --fg: #1b1f24; --muted: #5f6b7a; --line: #e2e6eb;
    --accent: #2f6fde; --code-bg: #eef1f5;
    --core: #e3ecf8; --core-line: #4a6fa5; --new: #e3ecfb; --new-line: #2f6fde; --host: #eef1f5;
    --high: #c8352b; --high-bg: #fbe9e7; --med: #b8740b; --med-bg: #fdf1dc; --low: #5f6b7a; --low-bg: #eef1f5;
    --ok: #3c7a4a;
    --hl-keyword: #cf222e; --hl-string: #0a3069; --hl-number: #0550ae; --hl-comment: #6e7781; --hl-title: #8250df; --hl-type: #953800; --violet: #8250df;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif;
  }
  @media (prefers-color-scheme: dark) { :root:root:root:not([data-theme="light"]) {
    --bg: #111418; --surface: #1a1e24; --fg: #e6e9ee; --muted: #93a0b0; --line: #2a3039;
    --accent: #6c9cf0; --code-bg: #20252d;
    --core: #1d2a3d; --core-line: #7fa3d9; --new: #16283f; --new-line: #6c9cf0; --host: #222831;
    --high: #f0706a; --high-bg: #3a2020; --med: #e0a84a; --med-bg: #352a16; --low: #a3adba; --low-bg: #242a33;
    --ok: #6fc285;
    --hl-keyword: #ff7b72; --hl-string: #a5d6ff; --hl-number: #79c0ff; --hl-comment: #8b949e; --hl-title: #d2a8ff; --hl-type: #ffa657; --violet: #a371f7; } }
  :root:root:root[data-theme="dark"] {
    --bg: #111418; --surface: #1a1e24; --fg: #e6e9ee; --muted: #93a0b0; --line: #2a3039;
    --accent: #6c9cf0; --code-bg: #20252d;
    --core: #1d2a3d; --core-line: #7fa3d9; --new: #16283f; --new-line: #6c9cf0; --host: #222831;
    --high: #f0706a; --high-bg: #3a2020; --med: #e0a84a; --med-bg: #352a16; --low: #a3adba; --low-bg: #242a33;
    --ok: #6fc285;
    --hl-keyword: #ff7b72; --hl-string: #a5d6ff; --hl-number: #79c0ff; --hl-comment: #8b949e; --hl-title: #d2a8ff; --hl-type: #ffa657; --violet: #a371f7; }
  /* A fixed card's tag already names the commit; older pages also put it before the title. */
  article.finding.waiting[data-status="fixed"] header h3::before { content: none; }
  article.finding.waiting header .pill, article.finding.folded header .pill { display: inline; margin-right: 8px; }
  article.finding.waiting header .tag.status-fixed, article.finding.folded header .tag.status-fixed { display: inline-flex; margin-right: 8px; }
  .tag { white-space: nowrap; }
</style>
"""


def logos():
    """Each engine's logo as a data URI, keyed like a reviewer id's engine ("claude" for "claude:opus")."""
    return {path.stem: "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode()
            for path in sorted((HERE / "logos").glob("*.png"))}


def review_info(repo, number):
    """Who ran the last review on this PR and when it finished (the skill stamps checked_at)."""
    path = review_config.REVIEWS_DIR / "index.json"
    entry = json.loads(path.read_text()).get(f"{repo}#{number}") if path.is_file() else None
    if not isinstance(entry, dict):
        return {}
    reviewer = entry.get("reviewer")
    return {"at": entry.get("checked_at"), "reviewer": reviewer,
            "label": reviewers.model_label_for(reviewer) if reviewer else None}


def page_built(name):
    """When the page file was last written, as an ISO time."""
    stamp = source(name).stat().st_mtime
    return datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).isoformat(timespec="seconds")


def demo_info(name):
    """What the demo run left for this page, or None."""
    path = review_config.REVIEWS_DIR / f"{name}.demo.json"
    try:
        info = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict):
        return None
    info["has_video"] = (review_config.REVIEWS_DIR / f"{name}.demo.mp4").is_file()
    return info


def reference_styles():
    """The reference page's fonts and stylesheet, for a page whose reviewer left them out."""
    text = (SKILL_DIR / "reference-page.html").read_text()
    fonts = re.search(r'<link rel="stylesheet"[^>]*>', text)
    style = re.search(r"^<style>$.*?^</style>$", text, re.S | re.M)
    return (fonts.group(0) if fonts else "") + (style.group(0) if style else "")


def render(name):
    html = source(name).read_text()
    if "--surface:" not in html:
        # After the page's own reset styles, or their plain white body would win.
        cut = html.lower().rfind("</style>")
        cut = cut + len("</style>") if cut >= 0 else 0
        html = html[:cut] + reference_styles() + html[cut:]
    shim = SHIM.replace("__NAME__", json.dumps(name))
    try:
        page = meta(name)
    except UnknownPageError:
        page = None
    if page:
        key = json.dumps(f"{page[0]}#{page[1]}").replace("<", "\\u003c")
        # The PR's own title, so a tab or window list says which PR it is.
        heading = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S | re.I)
        title = re.sub(r"<[^>]+>", "", heading.group(1)).strip() if heading else f"PR {page[1]} review"
        html, titled = re.subn(r"<title[^>]*>.*?</title>", lambda _: f"<title>{title}</title>", html, count=1, flags=re.S | re.I)
        if not titled:
            html = html.replace("</style>", f"</style><title>{title}</title>", 1)
        tools = THEME + SUBTITLES + HEADER.replace("__REVIEWED__", json.dumps(review_info(*page))).replace("__LOGOS__", json.dumps(logos())) + LEAN + CODE + DEMO.replace("__DEMO__", json.dumps(demo_info(name)).replace("</", "<\\/")) + TOOLS.replace("__KEY__", key).replace("__LOGOS__", json.dumps(logos())) + SIDEBAR + THREAD_REPLY.replace("__NAME__", json.dumps(name)) + CHAT_WIDGET.replace("__KEY__", key).replace("__LOGOS__", json.dumps(logos())).replace("__NAME__", json.dumps(name)).replace("__PAGE_BUILT__", json.dumps(page_built(name)))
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

    def __init__(self, start_session, session_running, wrote_to_github=lambda: None):
        self.start_session = start_session
        self.session_running = session_running
        self.wrote_to_github = wrote_to_github
        self.asks = set()
        # Approvals made here that GitHub's list hasn't caught up with yet (key -> commit), kept across restarts.
        self.approved = json.loads(APPROVED_FILE.read_text()) if APPROVED_FILE.exists() else {}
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
        # An approval leaves the cached list alone, so its row stays (marked approved) until the next GitHub update.
        if not (work == self.review and fields.get("event") == "APPROVE"):
            self.wrote_to_github()
        page_db.ack(name, request_id, "done", url=url)
        if work == self.post:
            self.sync_quietly(repo, number)

    def post(self, repo, number, fields, body):
        reply_to = fields.get("reply_to", "")
        if reply_to:
            if not reply_to.isdigit() or not body:
                raise ValueError("The reply is missing its thread or text.")
            return post_comment.reply(repo, number, reply_to, body)["url"]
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
        if event == "APPROVE":
            with self.lock:
                self.approved[f"{repo}#{number}"] = commit
                self.save_approved()
        return result.stdout.strip().splitlines()[-1]

    def approved_since_update(self, key, head):
        """Whether I approved this PR here at this commit since the last GitHub update, which hasn't seen it yet."""
        with self.lock:
            return self.approved.get(key) == head

    def github_updated(self):
        with self.lock:
            if self.approved:
                self.approved = {}
                self.save_approved()

    def save_approved(self):
        temp = APPROVED_FILE.with_suffix(".tmp")
        temp.write_text(json.dumps(self.approved))
        temp.replace(APPROVED_FILE)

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
