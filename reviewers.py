"""Who can run a review: Claude Code, Grok Build or Codex, each with a model, and which are switched on.

A reviewer id is "<engine>:<model>", e.g. "grok:gemini-4-neon-high". The catalog comes from each tool
(cached a day in state/models-<engine>.json); state/settings.json holds the default and the enabled ids.

launch() starts a background run of the skill inside the repo checkout and returns what the inbox
records about it: Claude runs go through `claude --bg` (follow with `claude attach <id>`); Grok and
Codex runs are child processes whose output goes to state/runs/<id>.log.
"""

import datetime
import json
import os
import re
import secrets
import subprocess
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE_DIR = HERE / "state"
RUNS_DIR = STATE_DIR / "runs"
SETTINGS_FILE = STATE_DIR / "settings.json"
SKILL_DIR = HERE / ".agents" / "skills" / "custom-code-review"
CATALOG_TTL = 24 * 3600
LOCK = threading.Lock()
BG_ID_RE = re.compile(r"backgrounded · ([0-9a-f]+)")
MODEL_RE = re.compile(r"^[A-Za-z0-9_.:\-\[\]=, ]{1,80}$")

ENGINES = {
    "grok": "Grok",
    "claude": "Claude Code",
    "codex": "Codex",
}
CLAUDE_MODELS = [
    {"model": "opus", "label": "Opus"},
    {"model": "sonnet", "label": "Sonnet"},
    {"model": "fable", "label": "Fable"},
    {"model": "haiku", "label": "Haiku"},
]
DEFAULT_SETTINGS = {
    "default": "grok:gemini-4-neon-high",
    "enabled": ["grok:gemini-4-neon-high", "claude:opus", "codex:gpt-6-luna"],
    "auto_generate": False,
    "auto_interval_minutes": 5,
    "auto_since": None,
    "chat_connectors": [],
    "people": {},
    "explainer_skills": {},
}
PERSON_RE = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?|[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100})$")
MAX_PEOPLE = 30
AUTO_INTERVALS = (2, 5, 10, 15, 30)
GROK_LINE_RE = re.compile(r"^[-*] (\S+)(?: \(default\))?$")
PROCESSES = {}


class ReviewerError(Exception):
    pass


def split(reviewer_id):
    engine, _, model = str(reviewer_id).partition(":")
    if engine not in ENGINES or not model or not MODEL_RE.match(model):
        raise ReviewerError(f"unknown reviewer {reviewer_id!r}")
    return engine, model


def cached(engine, fetch):
    path = STATE_DIR / f"models-{engine}.json"
    try:
        if time.time() - path.stat().st_mtime < CATALOG_TTL:
            return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    try:
        models = fetch()
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError) as error:
        print(f"[pr-review] couldn't list {engine} models: {error}")
        return json.loads(path.read_text()) if path.exists() else []
    STATE_DIR.mkdir(exist_ok=True)
    path.write_text(json.dumps(models, indent=1))
    return models


def grok_models():
    out = subprocess.run(["grok", "models"], capture_output=True, text=True, timeout=60, check=True).stdout
    _, found, listing = out.partition("Available models:")
    models = []
    for line in listing.splitlines():
        match = GROK_LINE_RE.match(line.strip())
        if match and not match.group(1).startswith("auto"):
            models.append({"model": match.group(1), "label": match.group(1)})
    if not found or not models:
        raise ValueError("grok listed no models")
    return models


def codex_models():
    out = subprocess.run(["codex", "debug", "models"], capture_output=True, text=True, timeout=60, check=True).stdout
    data = json.loads(out)
    entries = data.get("models", []) if isinstance(data, dict) else data
    return [{"model": m["slug"], "label": m.get("display_name") or m["slug"]}
            for m in entries if isinstance(m, dict) and m.get("slug") and m.get("visibility") == "list"]


def saved_variants(engine, listed):
    """Saved ids the tool accepts but doesn't list, such as grok's effort variants (gemini-4-neon-high)."""
    if engine != "grok":
        return []
    settings = load_settings()
    names = {item["model"] for item in listed}
    saved = [r.partition(":")[2] for r in dict.fromkeys([settings["default"], *settings["enabled"]])
             if r.startswith("grok:")]
    return [{"model": model, "label": model} for model in saved if model not in names]


def catalog():
    """Every reviewer the installed tools offer: [{id, engine, engine_label, model, label}]."""
    sources = {"grok": lambda: cached("grok", grok_models), "claude": lambda: CLAUDE_MODELS,
               "codex": lambda: cached("codex", codex_models)}
    entries = []
    for engine, models in sources.items():
        for item in [*models(), *saved_variants(engine, models())]:
            entries.append({"id": f"{engine}:{item['model']}", "engine": engine, "engine_label": ENGINES[engine],
                            "model": item["model"], "model_label": item["label"],
                            "label": f"{ENGINES[engine]} {item['label']}"})
    return entries


def load_settings():
    try:
        saved = json.loads(SETTINGS_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        saved = {}
    settings = {**DEFAULT_SETTINGS, **saved}
    if not isinstance(settings["people"], dict):
        settings["people"] = {}
    if not isinstance(settings["explainer_skills"], dict):
        settings["explainer_skills"] = {}
    if settings["default"] not in settings["enabled"]:
        settings["enabled"] = [settings["default"], *settings["enabled"]]
    return settings


def save_settings(default, enabled, auto_generate=None, auto_interval_minutes=None):
    """Saves the reviewers and, when given, the automatic-review switch and how often it checks.

    Switching it on stamps auto_since: only PRs with activity after that moment are generated
    automatically, so the requests already waiting don't all start at once."""
    known = {entry["id"] for entry in catalog()}
    enabled = [reviewer for reviewer in dict.fromkeys(enabled) if reviewer in known]
    if default not in known:
        raise ReviewerError(f"unknown reviewer {default!r}")
    if default not in enabled:
        enabled.insert(0, default)
    if auto_interval_minutes is not None and auto_interval_minutes not in AUTO_INTERVALS:
        raise ReviewerError(f"check every {', '.join(map(str, AUTO_INTERVALS))} minutes")
    with LOCK:
        settings = {**load_settings(), "default": default, "enabled": enabled}
        if auto_interval_minutes is not None:
            settings["auto_interval_minutes"] = auto_interval_minutes
        if auto_generate is not None:
            if auto_generate and not settings["auto_generate"]:
                settings["auto_since"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
            settings["auto_generate"] = auto_generate
        STATE_DIR.mkdir(exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(settings, indent=1))
    return load_settings()


def save_people(account, people):
    """Saves the GitHub logins (or org/team slugs) asked to review one account's PRs, without a leading @."""
    cleaned = list(dict.fromkeys(str(person).strip().lstrip("@") for person in people))
    bad = [person for person in cleaned if not PERSON_RE.match(person)]
    if bad:
        raise ReviewerError(f"{bad[0]!r} isn't a GitHub login or org/team")
    if len(cleaned) > MAX_PEOPLE:
        raise ReviewerError(f"at most {MAX_PEOPLE} people")
    with LOCK:
        settings = load_settings()
        settings["people"] = {**settings["people"], account: cleaned}
        STATE_DIR.mkdir(exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(settings, indent=1))
    return load_settings()


def save_explainer_skill(account, folder):
    """Saves the pr-explainer skill folder for one account's repos; blank means each repo's own copy."""
    folder = str(folder).strip()
    if folder and not (Path(folder).expanduser() / "SKILL.md").is_file():
        raise ReviewerError(f"no SKILL.md in {folder}")
    with LOCK:
        settings = load_settings()
        skills = {**settings["explainer_skills"], account: folder}
        settings["explainer_skills"] = {name: path for name, path in skills.items() if path}
        STATE_DIR.mkdir(exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(settings, indent=1))
    return load_settings()


def label_for(reviewer_id):
    entry = next((e for e in catalog() if e["id"] == reviewer_id), None)
    if entry:
        return entry["label"]
    engine, model = split(reviewer_id)
    return f"{ENGINES[engine]} {model}"


def model_label_for(reviewer_id):
    """The model part of a reviewer's label, "Opus" for "Claude Code Opus"."""
    entry = next((e for e in catalog() if e["id"] == reviewer_id), None)
    return entry["model_label"] if entry else split(reviewer_id)[1]


def logo_url(reviewer_id):
    """Where the inbox serves the logo of a reviewer's engine, or None when there is none."""
    engine = str(reviewer_id or "").partition(":")[0]
    return f"/logos/{engine}.png" if engine and (HERE / "logos" / f"{engine}.png").is_file() else None


def choices():
    """The enabled reviewers with labels, the default first."""
    settings = load_settings()
    entries = {entry["id"]: entry for entry in catalog()}
    ordered = [settings["default"], *[r for r in settings["enabled"] if r != settings["default"]]]
    return {"default": settings["default"], "logos": {engine: logo_url(engine) for engine in ENGINES if logo_url(engine)},
            "enabled": [{"id": r, "label": entries[r]["label"] if r in entries else r,
                         "model": entries[r]["model_label"] if r in entries else r}
                        for r in ordered if r in entries or r == settings["default"]]}


def prompt_for(engine, mode_args, reviewer_id, pr_url):
    arguments = f"{mode_args} reviewer={reviewer_id} {pr_url}".strip()
    if engine == "claude":
        return f"/custom-code-review {arguments}"
    return (f"Run my custom-code-review skill. First read {SKILL_DIR}/SKILL.md in full; its <skill dir> is "
            f"{SKILL_DIR}. Then follow it exactly with these arguments: {arguments}\n"
            f"You are {label_for(reviewer_id)}, running unattended from my review inbox, not in Claude Code: "
            f"follow the skill's notes for Grok and Codex, never ask questions, and finish the whole run.")


def grok_dirs(cwd, dirs):
    """--add-dir arguments for grok, which refuses a session whose folders sit inside one another."""
    paths = list(dict.fromkeys(Path(d).resolve() for d in dirs))
    outer = [Path(cwd).resolve(), *paths]
    kept = [p for p in paths if not any(o != p and o in p.parents for o in outer) and p != outer[0]]
    return [arg for p in kept for arg in ("--add-dir", str(p))]


def launch(reviewer_id, mode_args, pr_url, label, cwd, claude_env):
    """Starts a background run. Returns {"engine", "model", "reviewer", "id", "pid"?, "log"?}."""
    engine, model = split(reviewer_id)
    prompt = prompt_for(engine, mode_args, reviewer_id, pr_url)
    if engine == "claude":
        env = {**claude_env, "PR_REVIEW_ENGINE": "claude"}
        result = subprocess.run(["claude", "--bg", "-n", label, "--model", model, prompt],
                                capture_output=True, text=True, timeout=60, cwd=cwd, env=env)
        match = BG_ID_RE.search(result.stdout)
        if not match:
            raise ReviewerError(f"claude did not start: {(result.stdout + result.stderr).strip()[:300]}")
        return {"engine": engine, "model": model, "reviewer": reviewer_id, "id": match.group(1)}
    reviews = str(HERE / "reviews")
    if engine == "grok":
        args = ["grok", "--always-approve", "--trust", "--output-format", "plain", "--model", model,
                "--cwd", cwd, *grok_dirs(cwd, [reviews, HERE]), "--single", prompt]
    else:
        args = ["codex", "exec", "-m", model, "-s", "workspace-write", "--add-dir", reviews, "--add-dir", str(HERE),
                "-c", "sandbox_workspace_write.network_access=true", "--skip-git-repo-check", "-C", cwd, prompt]
    run_id = f"{engine}-{secrets.token_hex(4)}"
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    log = RUNS_DIR / f"{run_id}.log"
    env = {**os.environ, "PR_REVIEW_ENGINE": engine}
    with open(log, "w") as out:
        out.write(f"$ {engine} {model} ({label})\n\n")
        out.flush()
        try:
            process = subprocess.Popen(args, cwd=cwd, env=env, stdout=out, stderr=subprocess.STDOUT,
                                       stdin=subprocess.DEVNULL, start_new_session=True)
        except OSError as error:
            raise ReviewerError(f"{engine} did not start: {error}") from error
    PROCESSES[process.pid] = process
    return {"engine": engine, "model": model, "reviewer": reviewer_id, "id": run_id, "pid": process.pid,
            "log": log.name}


def alive(pid):
    """Whether a run's process is still going; reaps it when the inbox started it."""
    process = PROCESSES.get(pid)
    if process is not None:
        if process.poll() is None:
            return True
        PROCESSES.pop(pid, None)
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def log_path(name):
    if not re.fullmatch(r"(grok|codex)-[0-9a-f]{8}\.log", name or ""):
        return None
    path = RUNS_DIR / name
    return path if path.is_file() else None


ASK_TIMEOUT = 15 * 60
GROK_CHAT_SANDBOX = "review-chat"
CLAUDE_READ_TOOLS = ["Read", "Grep", "Glob", "Bash(git show:*)", "Bash(git diff:*)", "Bash(git log:*)",
                     "Bash(git grep:*)", "Bash(gh pr view:*)", "Bash(gh pr diff:*)", "Bash(gh api:*)"]


CONNECTORS_FILE = STATE_DIR / "connectors.json"
CONNECTOR_LINE_RE = re.compile(r"^(?P<name>[^:\n]+): .* - (?P<state>.+)$")


def list_connectors(envs, refresh=False):
    """The MCP servers `claude mcp list` reports across the accounts' Claude configs, connected ones first:
    [{"name", "connected"}]. Saved to disk, since the command checks every server and takes a while."""
    if not refresh and CONNECTORS_FILE.exists():
        return json.loads(CONNECTORS_FILE.read_text())
    found = {}
    for env in envs:
        out = subprocess.run(["claude", "mcp", "list"], env=env, capture_output=True, text=True, timeout=180,
                             check=True).stdout
        for line in out.splitlines():
            match = CONNECTOR_LINE_RE.match(line.strip())
            if match:
                connected = "Connected" in match["state"]
                found[match["name"]] = found.get(match["name"], False) or connected
    connectors = sorted(({"name": name, "connected": up} for name, up in found.items()),
                        key=lambda c: (not c["connected"], c["name"].lower()))
    STATE_DIR.mkdir(exist_ok=True)
    CONNECTORS_FILE.write_text(json.dumps(connectors, indent=1))
    return connectors


def connector_rule(name):
    """Claude's permission rule for every tool of one MCP server: "claude.ai Slack" -> "mcp__claude_ai_Slack"."""
    return "mcp__" + re.sub(r"[^A-Za-z0-9_-]", "_", name)


def save_chat_connectors(names):
    """Saves which MCP servers a Claude chat answer may use, all of each server's tools."""
    with LOCK:
        settings = {**load_settings(), "chat_connectors": list(dict.fromkeys(str(n) for n in names))}
        STATE_DIR.mkdir(exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(settings, indent=1))
    return load_settings()


def ask(reviewer_id, prompt, cwd, env):
    """Answers one question read-only and returns the answer text. Raises ReviewerError."""
    engine, model = split(reviewer_id)
    env = {**env, "PR_REVIEW_ENGINE": engine}
    with tempfile.TemporaryDirectory() as tmp:
        if engine == "claude":
            connectors = [connector_rule(name) for name in load_settings()["chat_connectors"]]
            args = ["claude", "-p", "--model", model, "--allowedTools", *CLAUDE_READ_TOOLS, *connectors,
                    "--disallowedTools", "Edit", "Write", "NotebookEdit", "--", prompt]
        elif engine == "grok":
            # Headless plan mode ends the run with no answer at the first command it can't approve.
            args = ["grok", "--sandbox", GROK_CHAT_SANDBOX, "--always-approve", "--trust", "--output-format", "plain",
                    "--model", model, "--cwd", cwd, "--single", prompt]
        else:
            answer_file = Path(tmp) / "answer.md"
            args = ["codex", "exec", "-m", model, "-s", "read-only", "--skip-git-repo-check", "-C", cwd,
                    "-o", str(answer_file), prompt]
        try:
            result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=ASK_TIMEOUT,
                                    stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as error:
            raise ReviewerError(f"{ENGINES[engine]} didn't answer within {ASK_TIMEOUT // 60} minutes") from error
        except OSError as error:
            raise ReviewerError(f"{ENGINES[engine]} did not start: {error}") from error
        if result.returncode != 0:
            raise ReviewerError(f"{ENGINES[engine]} failed: {(result.stderr or result.stdout).strip()[-400:]}")
        answer = answer_file.read_text() if engine == "codex" and answer_file.exists() else result.stdout
    if not answer.strip():
        raise ReviewerError(f"{ENGINES[engine]} gave an empty answer")
    return answer.strip()
