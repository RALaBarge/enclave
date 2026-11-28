#!/bin/sh
# sbx-fetch-keys: write the OpenRouter key from Bitwarden into the core-side desk tools that call OpenRouter
# (/opt/deskbox/tools/<tool>/keys.json: fanout and orcat). Installed as /usr/local/sbin/sbx-fetch-keys; run as root after
# `sync.py --deploy`, and whenever the key changes in Bitwarden.
#
# The key is the Bitwarden secret OPENROUTER_API_KEY in the project /etc/sbx/bws.env names, the same one Pi uses, so there
# is one copy to rotate. Only the "openrouter" entry of each keys.json is written; other entries (a second provider, the
# Claude CLI token fanout can use) are kept. The file is deskbox:deskbox 0600: the desk's account reads it, the
# harness and the sandbox never do, and the caller of a tool can name a key but never choose where it is sent.
#
# No Bitwarden token, or no OPENROUTER_API_KEY secret: the files are left as they are and this exits 0 with a note.
# Bitwarden unreachable or the answer malformed: files left as they are, exit 1.
#
# Test hooks (all default to the real paths): SBX_TOKEN_FILE, SBX_BWS_ENV, SBX_DESK_TOOLS, SBX_KEYS_OWNER ("" skips chown).
set -eu
umask 077
TOKEN_FILE=${SBX_TOKEN_FILE:-/etc/sbx/bws-token}
BWS_ENV=${SBX_BWS_ENV:-/etc/sbx/bws.env}
TOOLS=${SBX_DESK_TOOLS:-/opt/deskbox/tools}
OWNER=${SBX_KEYS_OWNER-deskbox:deskbox}
[ -n "$OWNER" ] && [ "$(id -u)" != 0 ] && { echo "sbx-fetch-keys: run as root" >&2; exit 1; }

token=$(grep -sv '^[[:space:]]*#' "$TOKEN_FILE" | tr -d '[:space:]' || true)
[ -n "$token" ] || { echo "sbx-fetch-keys: no $TOKEN_FILE; keys.json left as it is" >&2; exit 0; }
# shellcheck disable=SC1090
. "$BWS_ENV"
list=$(BWS_ACCESS_TOKEN=$token bws secret list "${BWS_PROJECT_ID:?BWS_PROJECT_ID missing in $BWS_ENV}" --output json) \
  || { echo "sbx-fetch-keys: Bitwarden failed; keys.json unchanged" >&2; exit 1; }

key=$(printf '%s' "$list" | python3 -c '
import json, re, sys
try:
    items = json.load(sys.stdin)
except ValueError:
    sys.exit("malformed answer from bws")
if not isinstance(items, list):
    sys.exit("unexpected answer from bws")
v = [s.get("value", "") for s in items if isinstance(s, dict) and s.get("key") == "OPENROUTER_API_KEY"]
if len(v) > 1:
    sys.exit("OPENROUTER_API_KEY appears twice in the project")
if v:
    k = v[0].strip()
    if not re.fullmatch(r"[\x21-\x7e]{16,300}", k):      # printable, no spaces or newlines
        sys.exit("OPENROUTER_API_KEY does not look like a key")
    print(k)
') || { echo "sbx-fetch-keys: could not read OPENROUTER_API_KEY; keys.json unchanged" >&2; exit 1; }
[ -n "$key" ] || { echo "sbx-fetch-keys: no OPENROUTER_API_KEY secret in the project; keys.json left as it is" >&2; exit 0; }

n=0
for t in fanout orcat; do
  [ -d "$TOOLS/$t" ] || continue
  tmp=$(mktemp "$TOOLS/$t/.keys.XXXXXX")
  OR_KEY=$key python3 - "$TOOLS/$t/keys.json" >"$tmp" <<'PY'
import json, os, sys
try:
    with open(sys.argv[1], encoding="utf-8") as f:
        doc = json.load(f)
    if not isinstance(doc, dict):
        doc = {}
except (OSError, ValueError):
    doc = {}
doc["openrouter"] = {"base_url": "https://openrouter.ai/api/v1",
                     "headers": {"Authorization": "Bearer " + os.environ["OR_KEY"]}}
json.dump(doc, sys.stdout, indent=2)
print()
PY
  if [ -n "$OWNER" ]; then chown "$OWNER" "$tmp"; fi
  chmod 600 "$tmp"
  mv -f "$tmp" "$TOOLS/$t/keys.json"
  n=$((n + 1))
done
echo "sbx-fetch-keys: openrouter key written for $n tool(s)"
