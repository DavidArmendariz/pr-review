#!/usr/bin/env bash
# Sets up (or repairs) this pr-review folder. Safe to run again, e.g. after moving the folder.
#   1. Creates config.json from config.example.json if it doesn't exist yet.
#   2. Links the custom-code-review skill into the skills folder of every Claude Code profile
#      named in config.json, so /custom-code-review works from any repo, and allows the
#      skill's submit_review.py in each profile's settings.json, so the review page's
#      Approve / Request changes / Comment buttons can submit while sessions run in auto mode.
#   3. Checks that gh is logged in to every account's GitHub user, and that claude is installed.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
SKILL="$ROOT/.claude/skills/custom-code-review"
CONFIG="$ROOT/config.json"
problems=0

if [[ ! -f "$CONFIG" ]]; then
  cp "$ROOT/config.example.json" "$CONFIG"
  echo "Created config.json from config.example.json. Fill in your accounts, then run ./setup.sh again."
  exit 0
fi

# One line per account: <name> <claude_config_dir> <github login>
accounts="$(python3 - "$CONFIG" <<'PY'
import json, os, sys
for account in json.load(open(sys.argv[1])).get("accounts", []):
    print(account["name"], os.path.expanduser(account["claude_config_dir"]), account["github"])
PY
)"

if [[ -z "$accounts" ]]; then
  echo "config.json has no accounts. Add at least one (see config.example.json)."
  exit 1
fi

linked=""
while read -r name config_dir login; do
  if [[ " $linked " != *" $config_dir "* ]]; then
    linked="$linked $config_dir"
    target="$config_dir/skills/custom-code-review"
    if [[ ! -d "$config_dir" ]]; then
      echo "[$name] $config_dir doesn't exist: start Claude Code with that profile once, then rerun."
      problems=$((problems + 1))
    elif [[ -e "$target" && ! -L "$target" ]]; then
      echo "[$name] $target is a real folder, not a link. Move it away, then rerun."
      problems=$((problems + 1))
    else
      mkdir -p "$config_dir/skills"
      ln -sfn "$SKILL" "$target"
      echo "[$name] linked $target -> $SKILL"
    fi
    if [[ -d "$config_dir" ]]; then
      python3 - "$config_dir/settings.json" "$target" "$SKILL" <<'PY'
import json, os, sys
path, link, real = sys.argv[1:]
settings = json.load(open(path)) if os.path.exists(path) else {}
allow = settings.setdefault("permissions", {}).setdefault("allow", [])
rules = [f"Bash(python3 {skill}/submit_review.py:*)" for skill in (link, real)]
missing = [rule for rule in rules if rule not in allow]
if missing:
    allow.extend(missing)
    with open(path, "w") as out:
        json.dump(settings, out, indent=2, ensure_ascii=False)
        out.write("\n")
print(f"allowed the review box's submit_review.py in {path}" + ("" if missing else " (already there)"))
PY
    fi
  fi

  if gh auth token --user "$login" >/dev/null 2>&1; then
    echo "[$name] gh is logged in as $login"
  else
    echo "[$name] gh isn't logged in as $login: run 'gh auth login' and pick that account."
    problems=$((problems + 1))
  fi
done <<< "$accounts"

if ! command -v claude >/dev/null 2>&1; then
  echo "claude isn't on PATH: install Claude Code."
  problems=$((problems + 1))
fi

if (( problems )); then
  echo "Done, with $problems thing(s) to fix above."
  exit 1
fi
echo "All set. Start the inbox with: python3 \"$ROOT/server.py\""
