#!/bin/sh
# sbx-fetch-gate: write browserbox's gate address and token into the page and fetch tools (/opt/sbx/tools/<t>/gate).
# Installed as /usr/local/sbin/sbx-fetch-gate. sbx-push-tools runs it before every push (full mode: the box gets the
# current token) and pi-bridge.service runs it after sbx-fetch-secrets (sbx-push-tools sends them to the box).
# It comes from the Bitwarden secret SBX_GATE ("http://HOST:9011 TOKEN") in the same project as the model keys;
# sbx-fetch-secrets leaves SBX_GATE* out of Pi's environment, so only these two tools ever hold it.
#
# The file is 0640 root:sbx. On the core that is a staging copy only: the group has no member here, so root (sbx-push-tools)
# is the only reader and pibridge cannot read it. On the box the same group holds the jobs' account, and each job's bwrap
# binds only its own tool's directory. What it unlocks is the gate's host allowlist (job sites), not the browser.
# No Bitwarden token, or no valid SBX_GATE secret: the gate files are removed, so page and fetch fail loudly, and this
# exits 0. Bitwarden unreachable: the files are left as they are and this exits 1.
set -eu
umask 077
TOKEN_FILE=${SBX_TOKEN_FILE:-/etc/sbx/bws-token}
BWS_ENV=${SBX_BWS_ENV:-/etc/sbx/bws.env}
TOOLS=${SBX_TOOLS:-/opt/sbx/tools}
OWNER=${SBX_GATE_OWNER-root:sbx}                 # empty only in tests (image/test_fetch_gate.py): no chown, no root
if [ -n "$OWNER" ]; then
  [ "$(id -u)" = 0 ] || { echo "sbx-fetch-gate: run as root" >&2; exit 1; }
  getent group sbx >/dev/null || { echo "sbx-fetch-gate: no sbx group; refusing to write a file only root could read" >&2; exit 1; }
fi

clear_gate() {
  rm -f "$TOOLS/page/gate" "$TOOLS/fetch/gate"
  echo "sbx-fetch-gate: $1; gate files removed, page and fetch will fail until SBX_GATE is set" >&2
  exit 0
}

token=$(grep -sv '^[[:space:]]*#' "$TOKEN_FILE" | tr -d '[:space:]' || true)
[ -n "$token" ] || clear_gate "no $TOKEN_FILE"
# shellcheck disable=SC1090
. "$BWS_ENV"
list=$(BWS_ACCESS_TOKEN=$token bws secret list "${BWS_PROJECT_ID:?}" --output json) \
  || { echo "sbx-fetch-gate: Bitwarden failed, gate files unchanged" >&2; exit 1; }
val=$(printf '%s' "$list" | python3 -c '
import json, re, sys
v = [s.get("value", "") for s in json.load(sys.stdin) if s.get("key") == "SBX_GATE"]
if len(v) == 1 and re.fullmatch(r"http://[A-Za-z0-9.-]+:[0-9]{1,5} \S{32,128}", v[0].strip()):
    print(v[0].strip())') || true
[ -n "$val" ] || clear_gate "SBX_GATE missing, duplicated, or not \"http://HOST:PORT TOKEN\""
for t in page fetch; do
  [ -d "$TOOLS/$t" ] || continue
  tmp=$(mktemp "$TOOLS/$t/.gate.XXXXXX")
  printf '%s\n' "$val" >"$tmp"
  [ -z "$OWNER" ] || chown "$OWNER" "$tmp"
  chmod 640 "$tmp"
  mv -f "$tmp" "$TOOLS/$t/gate"
done
echo "sbx-fetch-gate: gate file written for page and fetch"
