#!/usr/bin/env python3
"""sbx-console: local control panel for the deskbox sandbox bridge.

Tabs: Firewall (nftables allowlist), Tools (tools.list health, enable/disable, timeouts; network is shown, never
set: `net` is granted only by editing tools.list), Settings.
Tools are deliberately NOT installable from the UI: adding one means writing sandbox code, a
contract and a pinned stub by hand (see sync.py).
Stdlib only. Binds 127.0.0.1; every /api call needs the bearer token in
$SBXC_ETC/token. Runs as an unprivileged user with CAP_NET_ADMIN (see the unit).

Firewall: this host is the sandbox's gateway. Traffic arriving on a sandbox interface
(policy "sbx_ifaces") is forwarded only if it matches the allowlist (host:port rules, plus
DNS, which is redirected to the first named resolver so the sandbox only needs to know this
host's address) and is masqueraded out. Everything else from the sandbox is dropped and
logged. This host's own output is open; its input is default-deny except management sources.
Rules live in two profiles, "session" (what the agent may reach while it works) and "build" (wider, for
installing things). Exactly one is active. Each has an allow list and a block list; blocks are checked first.
A build profile can carry a timer after which the console switches back to session on its own.
A second, narrow credential (`tighten-token`) may call only POST /api/fw/lockdown, which makes sure the session
profile is active and can never loosen anything. The pi-bridge holds it, so an agent session always starts tight.
Changing sandbox rules or the active profile is INSTANT: it cannot lock anyone out, because it only affects traffic
the sandbox sends through this host. Changing management access or the sandbox interface is two-phase: it goes
live, then reverts after REVERT_S seconds unless confirmed. Everything applied is saved to $SBXC_ETC/ruleset.nft,
which Debian's nftables.service loads at boot. (Forwarding is switched on by the image's nftables.service drop-in, only
once that load succeeded: console/nftables-sbx-forward.conf.)
"""
import errno
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_here = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.environ.get("SBX_COMMON", os.path.join(_here, "..", "common"))]
import toollist  # noqa: E402

E = os.environ.get
ETC = E("SBXC_ETC", "/etc/sbxfw")
TOOLLIST = E("SBX_TOOLLIST", "/etc/sbx/tools.list")
BROKER_ENV = E("SBXC_BROKER_ENV", "/etc/sbx/broker.env")
SBX_TOOLS = E("SBXC_SBX_TOOLS", "/opt/sbx/tools")              # sandbox-side tools
HARNESS_TOOLS = E("SBXC_HARNESS_TOOLS", "/opt/deskbox/tools")  # where agent-desk finds <name>-sbx
LISTEN = E("SBXC_LISTEN", "127.0.0.1")
PORT = int(E("SBXC_PORT", "8787"))
REVERT_S = int(E("SBXC_REVERT_S", "60"))
NFT = E("SBXC_NFT", "nft")
CONNTRACK = E("SBXC_CONNTRACK", "conntrack")
SBX_ADDR = "10.77.0.2"      # the sandbox's address on the bridge; its tracked connections are dropped on every apply

NAME_RE = toollist.TOOL_RE
HOST_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
COMMENT_RE = re.compile(r"^[A-Za-z0-9 ._:/-]{0,80}$")
MAX_BODY = 256 * 1024

_fw_lock = threading.Lock()
_pending = {"timer": None, "prev": None, "text": None, "deadline": 0}


class Bad(Exception):
    """User-visible validation error (HTTP 400)."""


class Conflict(Exception):
    """The firewall is busy (HTTP 409)."""


# ------------------------------------------------------------------ firewall

LOCKDOWN_PATH = "/api/fw/lockdown"
IFACE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,15}$")
SBX_MARK = "0x5b50"      # tags sandbox traffic in prerouting so postrouting can masquerade it


PROFILES = ("session", "build")
MAX_RULES = 500


def default_policy():
    return {"dns": [], "mgmt": [], "sbx_ifaces": [], "active": "session", "active_until": 0,
            "profiles": {n: {"allow": [], "block": []} for n in PROFILES}}


def _port(v):
    s = str(v).strip()
    m = re.fullmatch(r"(\d{1,5})(?:-(\d{1,5}))?", s)
    if not m:
        raise Bad(f"bad port: {s!r}")
    a, b = int(m.group(1)), int(m.group(2) or m.group(1))
    if not (1 <= a <= b <= 65535):
        raise Bad(f"bad port: {s!r}")
    return f"{a}-{b}" if a != b else str(a)


def _addr(v, allow_name):
    s = str(v).strip().lower()
    try:
        return ipaddress.ip_network(s, strict=False), None
    except ValueError:
        pass
    if allow_name and HOST_RE.fullmatch(s):
        return None, s
    raise Bad(f"bad host (IP, CIDR or hostname): {s!r}")


def _rules(items, block):
    """Validated allow or block rules. Block rules may omit the port (any port) or use proto "any" (any protocol)."""
    out = []
    for r in items or []:
        if not isinstance(r, dict):
            raise Bad("rule must be an object")
        net, name = _addr(r.get("host"), True)
        proto = r.get("proto", "tcp")
        if proto not in (("tcp", "udp", "any") if block else ("tcp", "udp")):
            raise Bad("proto must be " + ("tcp, udp or any" if block else "tcp or udp"))
        raw = str(r.get("port", "")).strip()
        if block and (proto == "any" or raw in ("", "*", "any")):
            port = "*"
            if proto == "any" and raw not in ("", "*", "any"):
                raise Bad("proto any blocks every port; leave the port empty")
        else:
            port = _port(raw)
        c = str(r.get("comment", ""))
        if not COMMENT_RE.fullmatch(c):
            raise Bad("comment: letters, digits, space and ._:/- only (max 80)")
        out.append({"host": name or str(net), "port": port, "proto": proto, "comment": c})
    if len(out) > MAX_RULES:
        raise Bad("too many rules")
    return out


def validate_policy(p):
    """Returns a normalized copy or raises Bad. Only validated values reach the ruleset text.
    Accepts the current shape (profiles) and the old one (top-level allow, which becomes the session profile)."""
    if not isinstance(p, dict):
        raise Bad("policy must be an object")
    out = default_policy()
    for i in p.get("sbx_ifaces", []):
        if not isinstance(i, str) or not IFACE_RE.fullmatch(i):
            raise Bad(f"bad interface name: {i!r}")
        out["sbx_ifaces"].append(i)
    if len(out["sbx_ifaces"]) > 4:
        raise Bad("too many sandbox interfaces")
    for r in p.get("dns", []):
        net, _ = _addr(r, False)
        if net.num_addresses != 1:
            raise Bad("resolvers must be single IPs")
        out["dns"].append(str(net.network_address))
    for r in p.get("mgmt", []):
        net, _ = _addr(r.get("cidr"), False)
        proto = r.get("proto", "tcp")
        if proto not in ("tcp", "udp"):
            raise Bad("proto must be tcp or udp")
        out["mgmt"].append({"cidr": str(net), "port": _port(r.get("port")), "proto": proto})
    if len(out["mgmt"]) > 50 or len(out["dns"]) > 8:
        raise Bad("too many rules")
    if "profiles" in p:
        if "allow" in p or "block" in p:
            raise Bad("give either profiles or top-level allow/block, not both")
        if not isinstance(p["profiles"], dict) or set(p["profiles"]) - set(PROFILES):
            raise Bad("profiles must be session and/or build")
        for n in PROFILES:
            pr = p["profiles"].get(n, {})
            out["profiles"][n] = {"allow": _rules(pr.get("allow"), False), "block": _rules(pr.get("block"), True)}
    else:
        out["profiles"]["session"] = {"allow": _rules(p.get("allow"), False), "block": _rules(p.get("block"), True)}
    active = p.get("active", "session")
    if active not in PROFILES:
        raise Bad("active must be session or build")
    out["active"] = active
    until = p.get("active_until", 0)
    if not isinstance(until, int) or isinstance(until, bool) or until < 0:
        raise Bad("active_until must be a non-negative integer (epoch seconds)")
    out["active_until"] = until if active == "build" else 0
    return out


def resolve(host):
    """Hostname -> sorted unique IPs (v4, v6). Raw IPs/CIDRs pass through."""
    net, name = _addr(host, True)
    if net is not None:
        return [str(net)], []
    v4, v6 = set(), set()
    try:
        for fam, _, _, _, sa in socket.getaddrinfo(name, None, proto=socket.IPPROTO_TCP):
            (v4 if fam == socket.AF_INET else v6).add(sa[0])
    except socket.gaierror:
        pass
    return sorted(v4), sorted(v6)


def _split(addrs):
    v4, v6 = [], []
    for a in addrs:
        (v6 if ":" in a else v4).append(a)
    return v4, v6


def _daddr_rules(addrs, proto, port, comment, direction="daddr", log=False):
    """Accept rules. With log, each is preceded by a rate-limited log rule (journald, prefix sbxfw-accept): an
    exfiltration goes to a host that is allowed, so the drop log alone would never show it. Only new connections
    reach these rules; established traffic is accepted earlier."""
    c = f' comment "{comment}"' if comment else ""
    lines = []
    for fam, a in zip(("ip", "ip6"), _split(addrs)):
        if a:
            m = f"{fam} {direction} {{ {', '.join(a)} }} {proto} dport {port}"
            if log:
                lines.append(f'{m} limit rate 10/second log prefix "sbxfw-accept: "')
            lines.append(f"{m} accept{c}")
    return lines


def _block_rules(addrs, proto, port, comment):
    """Drop rules for a block entry, preceded by a rate-limited log rule so the Blocked attempts table shows them.
    (The log is its own rule: a limit inside the drop rule would let over-rate packets fall through to the allow rules.)"""
    v4, v6 = _split(addrs)
    sel = "" if proto == "any" else (f" meta l4proto {proto}" if port == "*" else f" {proto} dport {port}")
    c = f' comment "{comment}"' if comment else ""
    lines = []
    for fam, a in (("ip", v4), ("ip6", v6)):
        if a:
            m = f"{fam} daddr {{ {', '.join(a)} }}{sel}"
            lines.append(f'{m} limit rate 10/second log prefix "sbxfw-drop: "')
            lines.append(f"{m} drop{c}")
    return lines


def _ifset(ifs):
    return "{ " + ", ".join(f'"{i}"' for i in ifs) + " }"


def render_ruleset(policy, resolver=resolve):
    """policy (validated) -> (nft text, warnings). Deterministic for a given resolution."""
    warns, fwd, in_rules, dnat = [], [], [], []
    ifs = policy.get("sbx_ifaces", [])
    prof = policy["profiles"][policy["active"]]
    sb = f"iifname {_ifset(ifs)} " if ifs else ""
    if not ifs:
        warns.append("no sandbox interface set: nothing is forwarded, so DNS and allow rules have no effect")
    else:
        for r in prof["block"]:                  # blocks first: they win over any allow
            v4, v6 = resolver(r["host"])
            if not v4 and not v6:
                raise Bad(f"block {r['host']}: did not resolve")
            fwd += [sb + ln for ln in _block_rules(v4 + v6, r["proto"], r["port"], r["comment"])]
        for ip in policy["dns"]:
            for proto in ("udp", "tcp"):
                fwd += [sb + ln for ln in _daddr_rules([ip], proto, 53, "dns", log=True)]
        for r in prof["allow"]:
            v4, v6 = resolver(r["host"])
            if not v4 and not v6:
                warns.append(f"{r['host']}: did not resolve, rule skipped")
                continue
            fwd += [sb + ln for ln in _daddr_rules(v4 + v6, r["proto"], r["port"], r["comment"], log=True)]
        # The sandbox asks this host for DNS; redirect to the first resolver of each family.
        v4, v6 = _split(policy["dns"])
        for fam, addrs in (("ip", v4), ("ip6", v6)):
            if addrs:
                for proto in ("udp", "tcp"):
                    dnat.append(f"{sb}fib daddr type local {proto} dport 53 dnat {fam} to {addrs[0]}")
        if len(policy["dns"]) > 1:
            warns.append(f"DNS: only the first resolver per address family is used for the sandbox ({policy['dns'][0]})")
    for r in policy["mgmt"]:
        in_rules += _daddr_rules([r["cidr"]], r["proto"], r["port"], "mgmt", direction="saddr")
    ind = "\n    "
    nat = ""
    if ifs:
        nat = f"""
  chain prerouting {{
    type nat hook prerouting priority dstnat; policy accept;
    {sb}meta mark set {SBX_MARK}
    {ind.join(dnat) if dnat else '# no resolver set: the sandbox has no name lookups'}
  }}
  chain postrouting {{
    type nat hook postrouting priority srcnat; policy accept;
    meta mark {SBX_MARK} oifname != {_ifset(ifs)} masquerade
  }}"""
    text = f"""# Generated by sbx-console. Do not edit; changes are overwritten. Active profile: {policy["active"]}
table inet sbxfw
delete table inet sbxfw
table inet sbxfw {{
  chain input {{
    type filter hook input priority 0; policy drop;
    iif lo accept
    ct state established,related accept
    ct state invalid drop
    # A tailnet peer reaches the bridge's listener as a new connection on
    # tailscale0, so an established-only rule is not enough and the drop below
    # would eat it. Interface-scoped on purpose: this does not widen core input
    # to the tailnet generally, and nothing listens unless pi-bridge runs with
    # --peers (off by default, see image/SETUP.md).
    iifname "tailscale0" tcp dport 9761 accept comment "tailnet peers (pi-bridge)"
    # desk-remote (docs/REMOTE.md) listens on the tailnet address only, port 8081, and allows no tool until
    # /etc/sbx/remote.json lists some; the same interface scoping applies.
    iifname "tailscale0" tcp dport 8081 accept comment "tailnet clients (desk-remote)"
    {(sb + 'icmp type echo-request accept') if ifs else '# no sandbox interface'}
    # Nothing else from the sandbox reaches the core. Without this, a management rule (matched on source address
    # only) would also accept a packet the sandbox sends with a spoofed source, or one from 10.77.0.2 itself when
    # the management CIDR happens to cover it.
    {(sb + 'limit rate 10/second log prefix "sbxfw-drop: "' + ind + sb + 'drop comment "sandbox reaches no core service"') if ifs else '# no sandbox interface'}
    {ind.join(in_rules) if in_rules else '# no management sources allowed'}
    limit rate 10/second log prefix "sbxfw-drop: " drop
  }}
  chain forward {{
    type filter hook forward priority 0; policy drop;
    ct state established,related accept
    ct state invalid drop
    {ind.join(fwd) if fwd else '# nothing from the sandbox is forwarded'}
    limit rate 10/second log prefix "sbxfw-drop: " drop
  }}
  chain output {{
    type filter hook output priority 0; policy accept;
  }}{nat}
}}
"""
    return text, warns


def _nft(args, stdin=None):
    p = subprocess.run([NFT] + args, input=stdin, capture_output=True, text=True, timeout=20)
    return p.returncode, (p.stdout if p.returncode == 0 else p.stderr).strip()


def _flush_conntrack():
    """Delete the sandbox's tracked connections, so a new ruleset takes effect at once. Returns a warning, or None.
    conntrack exits 1 when nothing matched (nothing to delete), which is success."""
    try:
        p = subprocess.run([CONNTRACK, "-D", "-s", SBX_ADDR], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"conntrack: could not delete sandbox connections ({e}): established flows may survive until they time out"
    if p.returncode in (0, 1):
        return None
    return f"conntrack: deleting sandbox connections failed (exit {p.returncode}): established flows may survive until they time out"


def load_policy():
    try:
        with open(os.path.join(ETC, "policy.json"), encoding="utf-8") as f:
            return validate_policy(json.load(f))
    except FileNotFoundError:
        return default_policy()


def _write_in_place(path, data, mode):
    """Write an existing file through its own descriptor.

    tools.list lives in /etc/sbx, owned root:sbxconsole 0664; the console may
    write the file but not create a temporary in that directory. O_NOFOLLOW
    keeps a link at the path from redirecting the write elsewhere.
    """
    fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW)
    try:
        try:
            os.fchmod(fd, mode)          # only the owner may; provisioning already set the mode
        except PermissionError:
            pass
        f = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
    except BaseException:
        os.close(fd)                     # fdopen never took it; once it has, `with f` is the only closer
        raise
    with f:
        f.write(data)
        f.truncate()                     # a shorter write must not leave the old tail
        f.flush()
        os.fsync(f.fileno())


def _atomic_write(path, data, mode=0o644):
    d = os.path.dirname(path)
    try:
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".sbxc-")
    except OSError as e:
        if e.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise
        return _write_in_place(path, data, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except OSError as e:
        if e.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise
        # The directory is read-only to us (or the target is group-writable
        # only): fall back to the existing file, never to a broader directory.
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return _write_in_place(path, data, mode)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _current_policy():
    """The policy the host is running right now (a pending, unconfirmed one wins)."""
    return _pending["policy"] if _pending["timer"] and _pending.get("policy") else load_policy()


def _save(text, policy):
    os.makedirs(ETC, exist_ok=True)
    _atomic_write(os.path.join(ETC, "ruleset.nft"), text)
    _atomic_write(os.path.join(ETC, "policy.json"), json.dumps(policy, indent=2) + "\n")


def _session_within_build(policy):
    """Switching build -> session (what lockdown does) must never add egress: every session allow is also a build
    allow, and every build block is also a session block."""
    key = lambda r: (r["host"], str(r["port"]), r.get("proto", "tcp"))
    se, bu = policy["profiles"]["session"], policy["profiles"]["build"]
    extra = {key(r) for r in se["allow"]} - {key(r) for r in bu["allow"]}
    if extra:
        raise Bad("session may not allow what build does not; add to build too: "
                  + ", ".join("%s %s/%s" % k for k in sorted(extra)))
    missing = {key(r) for r in bu["block"]} - {key(r) for r in se["block"]}
    if missing:
        raise Bad("every build block must also be a session block: " + ", ".join("%s %s/%s" % k for k in sorted(missing)))


def fw_apply(policy, instant=False, keep_deadline=False):
    """Validate, check, make live. Two-phase by default (revert timer); instant=True applies and saves at once, allowed only
    when the change cannot affect access to this host (no change to management sources or the sandbox interface)."""
    with _fw_lock:
        base = _current_policy()
    if isinstance(policy, dict) and "sbx_ifaces" not in policy:
        policy = {**policy, "sbx_ifaces": base["sbx_ifaces"]}
    policy = validate_policy(policy)
    _session_within_build(policy)
    text, warns = render_ruleset(policy)
    with _fw_lock:
        rc, msg = _nft(["-c", "-f", "-"], text)
        if rc:
            raise Bad(f"nft rejected the ruleset: {msg}")
        if instant:
            if _pending["timer"]:
                raise Bad("a confirmed apply is pending: confirm or cancel it first")
            if policy["mgmt"] != base["mgmt"] or policy["sbx_ifaces"] != base["sbx_ifaces"]:
                raise Bad("this change touches management access or the sandbox interface: use the confirmed apply")
            rc, msg = _nft(["-f", "-"], text)
            if rc:
                raise Bad(f"nft failed to apply: {msg}")
            warn = _flush_conntrack()
            if warn:
                warns.append(warn)
            _save(text, policy)
            return {"applied": True, "pending": False, "warnings": warns}
        orig = _pending["deadline"] if _pending["timer"] else None
        if _pending["timer"]:                       # re-apply keeps the original rollback point
            _pending["timer"].cancel()
        else:
            rc, prev = _nft(["list", "table", "inet", "sbxfw"])
            _pending["prev"] = prev if rc == 0 else None
        rc, msg = _nft(["-f", "-"], text)
        if rc:
            raise Bad(f"nft failed to apply: {msg}")
        warn = _flush_conntrack()
        if warn:
            warns.append(warn)
        _pending["text"], _pending["policy"], _pending["failed"] = text, policy, False
        # An operator's re-apply gets a fresh window. A caller narrowing the pending change (lockdown) must not: the
        # gate calls it on every session start, which would otherwise keep an unconfirmed change alive for ever.
        left = max(0.0, orig - time.time()) if (keep_deadline and orig) else REVERT_S
        _pending["deadline"] = time.time() + left
        t = threading.Timer(left, lambda: _revert(t))   # names its own generation: a stale timer reverts nothing
        t.daemon = True
        _pending["timer"] = t
        t.start()
    return {"pending": True, "revert_in_s": int(left), "warnings": warns}


BUILD_MIN_S, BUILD_MAX_S = 60, 24 * 3600


def fw_set_profile(active, for_s=0):
    """Switch the active profile instantly. Build may carry a timer (seconds); session never does."""
    if active not in PROFILES:
        raise Bad("active must be session or build")
    for_s = int(for_s or 0)
    if active == "build" and for_s and not (BUILD_MIN_S <= for_s <= BUILD_MAX_S):
        raise Bad(f"build time limit must be {BUILD_MIN_S}..{BUILD_MAX_S} seconds, or 0 for none")
    new = {**_current_policy(), "active": active,
           "active_until": int(time.time()) + for_s if (active == "build" and for_s) else 0}
    return fw_apply(new, instant=True)


def fw_check_expiry():
    """If the build profile's time is up, fall back to session. Returns True if it switched."""
    p = load_policy()
    if p["active"] == "build" and p["active_until"] and time.time() >= p["active_until"] and not _pending["timer"]:
        fw_set_profile("session")
        return True
    return False


def fw_lockdown():
    """Make the session profile live, and prove it. Called by the session gate before every new agent session.

    The session profile is applied every time, not only when policy.json says build: the saved file can say session
    while the kernel has no table (nftables failed at boot, someone flushed it). Success means the table is listed back
    afterwards. Anything else raises, and the gate refuses the session.

    A pending (unconfirmed) apply is kept, switched to its session profile, and its rollback point becomes the confirmed
    policy's session profile. Rolling the pending change back instead (as this did until 2026-11-15) restored the table
    from before it, which could be wider than both, and let any caller of the gate cancel the operator's change at will.
    A pending change whose rollback already failed is retried as a rollback, as before.

    Lockdown never loosens: fw_apply refuses a policy whose session profile allows more than its build profile.
    """
    with _fw_lock:
        pend = _pending.get("policy") if _pending["timer"] and not _pending.get("failed") else None
    if _pending["timer"] and pend is None and _revert() is None:
        raise Bad("rolling back the pending change failed; the unconfirmed rules may still be live")
    if pend is not None:
        was = pend["active"]
        conf = {**load_policy(), "active": "session", "active_until": 0}
        text, _ = render_ruleset(conf)
        rc, msg = _nft(["-c", "-f", "-"], text)
        if rc:
            raise Bad(f"nft rejected the confirmed session rules: {msg}")
        with _fw_lock:
            _save(text, conf)                       # the rollback point, and what a cancel or timeout lands on
        fw_apply({**pend, "active": "session", "active_until": 0}, keep_deadline=True)
        with _fw_lock:
            _pending["prev"] = None                 # revert falls through to the saved (session) ruleset
    else:
        was = load_policy()["active"]
        fw_set_profile("session")
    rc, live = _nft(["list", "table", "inet", "sbxfw"])
    if rc or "chain forward" not in live:
        raise Bad("session rules applied but table inet sbxfw is not live")
    return {"profile": "session", "changed": was != "session", **({"was": was} if was != "session" else {})}


def _expiry_loop():
    while True:
        time.sleep(5)
        try:
            fw_check_expiry()
        except Exception as e:                      # keep watching; an nft hiccup must not end the loop
            print(f"expiry check failed: {e}", file=sys.stderr, flush=True)


DENY_ALL = """table inet sbxfw
delete table inet sbxfw
table inet sbxfw {
  chain input { type filter hook input priority 0; policy drop; iif lo accept; ct state established,related accept; }
  chain forward { type filter hook forward priority 0; policy drop; }
}
"""


def _revert(gen=None):
    """Put the rules from before the pending apply back, in one nft transaction. Returns what it restored, or None.

    gen is the timer that fired: if a newer apply replaced it, nothing is reverted. Callers that mean "whatever is
    pending now" (cancel, lockdown) pass nothing, so a snapshot taken before an apply raced in cannot report success.
    The rollback point is the live table as listed at apply time; failing that, the last confirmed ruleset; failing
    that, DENY_ALL. The table is never left deleted: every attempt replaces it inside the same transaction. If every
    attempt fails, the change stays marked pending (failed, no timer), so lockdown and the UI keep seeing it.
    """
    with _fw_lock:
        cur = _pending["timer"]
        if cur is None:
            return "nothing pending"
        if gen is not None and cur is not gen:
            return "nothing (superseded)"
        cur.cancel()
        attempts = []
        if _pending["prev"]:
            attempts.append(("previous live table", "table inet sbxfw\ndelete table inet sbxfw\n" + _pending["prev"] + "\n"))
        try:
            with open(os.path.join(ETC, "ruleset.nft"), encoding="utf-8") as f:
                attempts.append(("last confirmed ruleset", f.read()))
        except OSError:
            pass
        attempts.append(("deny-all fallback", DENY_ALL))
        for what, text in attempts:
            rc, msg = _nft(["-f", "-"], text)
            if rc == 0:
                if what != attempts[0][0]:
                    print(f"firewall revert: restored the {what}", file=sys.stderr, flush=True)
                _pending.update(timer=None, prev=None, text=None, deadline=0, failed=False)
                return what
            print(f"FIREWALL REVERT FAILED ({what}): {msg}", file=sys.stderr, flush=True)
        stuck = threading.Timer(0, lambda: None)            # never started: marks "pending, revert failed"
        _pending.update(timer=stuck, deadline=0, failed=True)
        return None


def fw_confirm():
    with _fw_lock:
        if not _pending["timer"]:
            raise Bad("nothing pending")
        if _pending.get("failed"):
            raise Bad("this change could not be rolled back; cancel it or apply again, it will not be confirmed as is")
        _pending["timer"].cancel()
        _save(_pending["text"], _pending["policy"])
        _pending.update(timer=None, prev=None, text=None, deadline=0)
    return {"saved": True}


def fw_cancel():
    if not _pending["timer"]:
        raise Bad("nothing pending")
    what = _revert()
    if what is None:
        raise Bad("revert failed: nft refused every rollback, the unconfirmed rules are still live; see the console log")
    return {"reverted": True, "restored": what}


def fw_status():
    rc, live = _nft(["list", "table", "inet", "sbxfw"])
    left = max(0, int(_pending["deadline"] - time.time())) if _pending["timer"] else 0
    pol = load_policy()
    until = pol["active_until"]
    return {"policy": pol, "live": rc == 0, "pending": bool(_pending["timer"]), "revert_failed": bool(_pending.get("failed")),
            "revert_in_s": left, "pending_policy": _pending.get("policy") if _pending["timer"] else None,
            "build_left_s": max(0, int(until - time.time())) if until else 0}


DROP_RE = re.compile(r"sbxfw-drop: .*?OUT=(\S*) .*?SRC=(\S+) DST=(\S+).*?PROTO=(\S+)(?: SPT=\d+ DPT=(\d+))?")


def parse_drops(lines):
    """Journal MESSAGE lines -> [{dir, src, dst, proto, dport, count}] outbound first, by count."""
    agg = {}
    for ln in lines:
        m = DROP_RE.search(ln)
        if not m:
            continue
        out_if, src, dst, proto, dport = m.groups()
        d = "out" if out_if else "in"
        k = (d, dst if d == "out" else src, proto.lower(), dport or "")
        agg[k] = agg.get(k, 0) + 1
    rows = [{"dir": k[0], "peer": k[1], "proto": k[2], "dport": k[3], "count": n} for k, n in agg.items()]
    return sorted(rows, key=lambda r: (r["dir"] != "out", -r["count"]))[:100]


def fw_drops():
    try:
        p = subprocess.run(["journalctl", "-k", "-g", "sbxfw-drop", "-n", "500", "-o", "cat", "--no-pager"],
                           capture_output=True, text=True, timeout=10)
        if p.returncode not in (0, 1) or (p.returncode == 1 and p.stderr.strip()):   # 1 with no stderr: no matches
            return {"drops": [], "error": "journalctl failed: " + (p.stderr.strip()[:200] or "exit %d" % p.returncode)}
        return {"drops": parse_drops(p.stdout.splitlines())}
    except (OSError, subprocess.TimeoutExpired):
        return {"drops": [], "error": "journal unavailable (is the service user in group systemd-journal?)"}


# --------------------------------------------------------------------- tools

def _read_toollist_lines():
    try:
        with open(TOOLLIST, encoding="utf-8") as f:
            return f.read().splitlines()
    except FileNotFoundError:
        return []


OFF_RE = re.compile(r"^#\s*off:\s*([a-z0-9][a-z0-9-]{0,63}(?:\s+\S+)*)\s*$")


def _entry(ln):
    """One tools.list line -> (name, enabled, timeout_s, flags) or None. Unparseable fields are ignored, as before."""
    m = OFF_RE.match(ln.strip())
    if m:
        parts, enabled = m.group(1).split(), False
    else:
        parts, enabled = ln.split("#", 1)[0].split(), True
        if not parts or not NAME_RE.fullmatch(parts[0]):
            return None
    t, flags = toollist.DEFAULT_TIMEOUT, []
    for p in parts[1:]:
        if p in toollist.FLAGS and p not in flags:
            flags.append(p)
        elif p.isdigit():
            t = int(p)
    return parts[0], enabled, max(1, min(t, toollist.MAX_TIMEOUT)), [f for f in toollist.FLAGS if f in flags]


def _fmt(name, t, flags, enabled=True):
    body = " ".join([name, str(t)] + flags)
    return body if enabled else f"# off: {body}"


def parse_tools():
    """-> [{name, enabled, timeout_s, network, work, keep}] from tools.list incl. '# off: name t flags' lines."""
    tools = []
    for ln in _read_toollist_lines():
        e = _entry(ln)
        if e:
            name, enabled, t, flags = e
            tools.append({"name": name, "enabled": enabled, "timeout_s": t, "network": toollist.NET_FIELD in flags,
                          "work": "work" in flags, "keep": "keep" in flags})
    return tools


def _rewrite(name, enabled=None, t=None):
    """Rewrite name's line, keeping its flags (the console never changes net, work or keep)."""
    def mut(lines):
        out = []
        for ln in lines:
            e = _entry(ln)
            if e and e[0] == name:
                _, was, old_t, flags = e
                out.append(_fmt(name, old_t if t is None else t, flags, was if enabled is None else enabled))
            else:
                out.append(ln)
        return out
    _write_toollist(mut)


def _sha(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


PIN_RE = re.compile(r"run_sha256:\s*[\"']?([0-9a-f]{64})")
MAX_SRC = 256 * 1024


def tool_status(t):
    # The desk's stubs stay readable by the desk only (reading one is enough to run it past its contract); the
    # console can stat them and read the contracts, which record the pinned stub hash.
    n = t["name"]
    run = os.path.join(SBX_TOOLS, n, "run")
    hdir = os.path.join(HARNESS_TOOLS, f"{n}-sbx")
    d = dict(t)
    d["sbx_run"] = os.path.isfile(run)
    contract, _ = _read_text(os.path.join(hdir, "tcs.yaml"))
    d["contract"] = contract is not None
    m = PIN_RE.search(contract or "")
    d["pinned_sha256"] = m.group(1) if m else None
    d["stub"] = os.path.isfile(os.path.join(hdir, "run.py"))
    d["stub_sha256"] = _sha(os.path.join(hdir, "run.py"))      # None where only the desk may read it
    d["run_sha256"] = _sha(run)
    d["ok"] = d["sbx_run"] and d["contract"] and d["stub"]
    return d


def _read_text(path):
    """-> (text, None) or (None, reason). Never follows a link; long files are cut."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        return None, e.strerror
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            return None, "not a regular file"
        data = f.read(MAX_SRC + 1)
    return data[:MAX_SRC].decode("utf-8", "replace") + ("\n... (cut at 256 KiB)" if len(data) > MAX_SRC else ""), None


def tool_source(name):
    """The code the sandbox runs for a tool and the contract the desk holds it to. Only these two files: never a
    tool directory listing (page and fetch keep the gate token beside their run)."""
    if not any(t["name"] == name for t in parse_tools()):
        raise Bad("unknown tool")
    out = {"name": name}
    for key, path in (("run", os.path.join(SBX_TOOLS, name, "run")),
                      ("contract", os.path.join(HARNESS_TOOLS, f"{name}-sbx", "tcs.yaml"))):
        text, err = _read_text(path)
        out[key] = {"path": path, "text": text, "error": err}
    return out


def desk_tools():
    """What the desk itself says it loaded: GET /tools on its loopback port, the same server the Activity tab asks.
    -> {"reachable", "error", "tools": [{name, summary, network, mode, timeout_s}]}. Nothing is read from the tools
    directory (it holds the tools' keys); the desk lists only what it loaded and verified, so a tool that failed its pin
    is absent, not shown red."""
    try:
        with _no_proxy.open(DESK_URL + "/tools", timeout=3) as r:
            doc = json.loads(r.read(2 * 1024 * 1024))
        if not isinstance(doc, list):
            raise ValueError("not a list")
    except (OSError, ValueError, RecursionError, http.client.HTTPException) as e:
        return {"reachable": False, "error": f"desk not reachable at {DESK_URL}: {e}"[:300], "tools": []}
    out = []
    for t in doc:
        if not isinstance(t, dict) or not isinstance(t.get("name"), str) or not NAME_RE_ANY.fullmatch(t["name"]):
            continue
        se = t.get("allowed_side_effects") if isinstance(t.get("allowed_side_effects"), dict) else {}
        ms = t.get("timeout_ms")
        out.append({"name": t["name"], "summary": " ".join(str(t.get("summary") or "").split())[:240],
                    "network": se.get("network") is True, "mode": str(t.get("execution_mode") or "")[:16],
                    "timeout_s": ms // 1000 if isinstance(ms, int) and not isinstance(ms, bool) else None})
    return {"reachable": True, "error": "", "tools": out}


NAME_RE_ANY = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")


def tools_list():
    desk = desk_tools()
    loaded = {t["name"][:-4] for t in desk["tools"] if t["name"].endswith("-sbx")}
    tools = [tool_status(t) for t in parse_tools()]
    for t in tools:                      # None when the desk cannot be asked
        t["loaded"] = (t["name"] in loaded) if desk["reachable"] else None
    return {"tools": tools, "mode": get_mode(),
            "desk": {"reachable": desk["reachable"], "error": desk["error"]},
            "core_tools": [t for t in desk["tools"] if not t["name"].endswith("-sbx")]}


_toollist_lock = threading.Lock()


def _write_toollist(mutator):
    with _toollist_lock:            # read-modify-write: two toggles must not lose each other's change
        lines = mutator(_read_toollist_lines())
        text = "\n".join(lines) + "\n"
        with tempfile.TemporaryDirectory() as d:     # prove it parses BEFORE it replaces the live file
            probe = os.path.join(d, "tools.list")
            with open(probe, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            toollist.load(probe)
        os.makedirs(os.path.dirname(TOOLLIST), exist_ok=True)
        _atomic_write(TOOLLIST, text, 0o664)           # group sbxconsole writes it; others read


def tool_toggle(name, enabled):
    if not any(t["name"] == name for t in parse_tools()):
        raise Bad("unknown tool")
    _rewrite(name, enabled=enabled)
    return {"ok": True, "note": "Deploy tools.list to the sandbox box too (full mode); the broker reads it per request."}


def tool_timeout(name, t):
    t = int(t)
    if not 1 <= t <= toollist.MAX_TIMEOUT:
        raise Bad(f"timeout must be 1..{toollist.MAX_TIMEOUT}")
    if not any(x["name"] == name for x in parse_tools()):
        raise Bad("unknown tool")
    _rewrite(name, t=t)
    return {"ok": True}


# ------------------------------------------------------------------ settings

# The reset command belongs to provisioning (setup-core.sh: reboot the sandbox box) and is shown here, not set. What the
# console owns is the switch for the routine reset after each job: a flag file in its own directory that the broker
# checks per job. It cannot pick a different command, and the broker never lets it skip the retry of a failed reset.
RESET_OFF = os.path.join(ETC, "reset-off")


def reset_set(enabled):
    if not isinstance(enabled, bool):
        raise Bad("enabled must be true or false")
    if enabled:
        try:
            os.remove(RESET_OFF)
        except FileNotFoundError:
            pass
    else:
        os.makedirs(ETC, exist_ok=True)
        _atomic_write(RESET_OFF, "switched off in the console at %s\n" % time.strftime("%Y-%m-%dT%H:%M:%S"))
    return {"reset_after_job": enabled}


SETTINGS = ("SBX_HOST", "SBX_USER", "SBX_PORT", "SBX_MAX_TIMEOUT", "SBX_MAX_REQ", "SBX_MAX_OUT")   # shown, never written


def _read_env():
    vals, lines = {}, []
    try:
        with open(BROKER_ENV, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        pass
    for ln in lines:
        m = re.match(r"^([A-Z_]+)=(.*)$", ln)
        if m:
            vals[m.group(1)] = m.group(2)
    return vals, lines


def get_mode():
    """full when SBX_HOST names a separate box; local when it is empty or loopback, which means jobs would run on this
    machine. Provisioning sets SBX_HOST and the console only reports what the broker will do; local is not a supported
    setup, and the UI says so."""
    vals, _ = _read_env()
    return "local" if vals.get("SBX_HOST", "").strip() in ("", "127.0.0.1", "localhost", "::1") else "full"


def settings_get():
    vals, _ = _read_env()
    return {"mode": get_mode(), "broker": {k: vals.get(k, "") for k in SETTINGS},
            "reset_cmd": vals.get("SBX_RESET_CMD", ""), "reset_after_job": not os.path.exists(RESET_OFF),
            "fw_revert_s": REVERT_S}


# ------------------------------------------------------------------ activity

DESK_URL = E("SBXC_DESK_URL", "http://127.0.0.1:8080")
MAX_JOB_FIELD = 8000
_no_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def activity():
    """The desk's newest jobs, request and result included: what the agent sent and what came back."""
    try:
        with _no_proxy.open(DESK_URL + "/jobs", timeout=5) as r:
            jobs = json.load(r).get("jobs") or []
    except (OSError, ValueError, AttributeError) as e:
        return {"jobs": [], "error": f"desk not reachable at {DESK_URL}: {e}"}
    jobs.sort(key=lambda j: str(j.get("created", "")), reverse=True)
    out = []
    for j in jobs[:100]:
        x = {k: j[k] for k in ("id", "tool", "status", "attempt", "created", "started", "finished", "error") if k in j}
        for k in ("input", "result"):
            if k in j:
                t = json.dumps(j[k], indent=1, ensure_ascii=False)
                x[k] = t[:MAX_JOB_FIELD] + ("\n... (cut)" if len(t) > MAX_JOB_FIELD else "")
        out.append(x)
    return {"jobs": out}


# --------------------------------------------------------------------- memory

# The review side of Loom's memory queue. Agents and memq push proposals; only this tab decides them, with the review
# token, which only the console's account can read. Accepting changes the proposal's state; `memq pop` moves it into
# memory. Reads need no token (Loom is loopback only).
LOOM_URL = E("SBXC_LOOM_URL", "http://127.0.0.1:9741")
LOOM_REVIEW_TOKEN = E("SBXC_LOOM_REVIEW_TOKEN", "/etc/loom/review.token")
PROPOSAL_RE = re.compile(r"^[0-9a-f]{16}$")
MEMORY_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _loom(method, path, body=None, review=False):
    headers = {"Content-Type": "application/json"}
    if review:
        try:
            with open(LOOM_REVIEW_TOKEN, encoding="utf-8") as f:
                headers["Authorization"] = "Bearer " + f.read().strip()
        except OSError as e:
            raise Conflict(f"cannot read Loom's review token {LOOM_REVIEW_TOKEN}: {e.strerror}")
    data = json.dumps(body).encode() if body is not None else (b"" if method == "POST" else None)
    req = urllib.request.Request(LOOM_URL + path, data=data, method=method, headers=headers)
    try:
        with _no_proxy.open(req, timeout=30) as r:
            return json.loads(r.read(8 * 1024 * 1024))
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read(4096)).get("error", "")
        except ValueError:
            msg = ""
        raise Conflict(f"Loom said {e.code}: {msg}"[:300])
    except (OSError, ValueError) as e:
        raise Conflict(f"Loom not reachable at {LOOM_URL}: {e}")


def memory_overview():
    return {
        "pending": _loom("GET", "/proposals?status=pending")["proposals"],
        "accepted": _loom("GET", "/proposals?status=accepted")["proposals"],
        "memories": _loom("GET", "/memories?status=active&limit=200")["memories"],
        "ledger": _loom("GET", "/stats").get("ledger", {}),
    }


def memory_events(seqs):
    """The events a proposal cites, with a little context either side, so the reviewer sees where it came from."""
    if not isinstance(seqs, list) or not seqs or len(seqs) > 50 or not all(
            isinstance(s, int) and not isinstance(s, bool) and s > 0 for s in seqs):
        raise Bad("seqs must be a list of 1 to 50 event numbers")
    lo, hi = min(seqs), max(seqs)
    if hi - lo > 200:
        raise Bad("those events are too far apart to show together")
    rows = _loom("GET", f"/events?after={max(0, lo - 4)}&limit={hi - lo + 8}")["events"]
    return {"cited": sorted(set(seqs)), "events": [
        dict({k: r.get(k) for k in ("seq", "session", "type", "role", "ts", "trust", "forgotten_at")},
             text=r.get("text") if r.get("trust") == "trusted" else "")     # Loom blanks it; this page never relies on that
        for r in rows]}


def memory_decide(pid, action, text=None):
    if not isinstance(pid, str) or not PROPOSAL_RE.fullmatch(pid):
        raise Bad("bad proposal id")
    if action not in ("accept", "reject"):
        raise Bad("action must be accept or reject")
    body = {"action": action}
    if text is not None:
        if not isinstance(text, str) or not text.strip() or len(text) > 8000:
            raise Bad("text must be 1 to 8000 characters")
        body["text"] = text
    return _loom("POST", f"/proposals/{pid}/decide", body, review=True)


def memory_retract(mid, reason=""):
    if not isinstance(mid, str) or not MEMORY_ID_RE.fullmatch(mid):
        raise Bad("bad memory id")
    reason = reason if isinstance(reason, str) else ""
    return _loom("POST", f"/memories/{mid}/retract", {"reason": reason[:500] or "retracted in the console"},
                 review=True)


# ----------------------------------------------------------------------- http

ROUTES = {
    ("GET", "/api/fw"): lambda b: fw_status(),
    ("GET", "/api/fw/drops"): lambda b: fw_drops(),
    ("POST", "/api/fw/apply"): lambda b: fw_apply(b.get("policy"), instant=bool(b.get("instant"))),
    ("POST", "/api/fw/profile"): lambda b: fw_set_profile(b.get("active"), b.get("for_s", 0)),
    ("POST", LOCKDOWN_PATH): lambda b: fw_lockdown(),
    ("POST", "/api/fw/confirm"): lambda b: fw_confirm(),
    ("POST", "/api/fw/cancel"): lambda b: fw_cancel(),
    ("GET", "/api/tools"): lambda b: tools_list(),
    ("POST", "/api/tools/toggle"): lambda b: tool_toggle(b.get("name"), bool(b.get("enabled"))),
    ("POST", "/api/tools/timeout"): lambda b: tool_timeout(b.get("name"), b.get("timeout_s")),
    ("GET", "/api/settings"): lambda b: settings_get(),
    ("POST", "/api/tools/source"): lambda b: tool_source(b.get("name")),
    ("GET", "/api/activity"): lambda b: activity(),
    ("POST", "/api/settings/reset"): lambda b: reset_set(b.get("enabled")),
    ("GET", "/api/memory"): lambda b: memory_overview(),
    ("POST", "/api/memory/events"): lambda b: memory_events(b.get("seqs")),
    ("POST", "/api/memory/decide"): lambda b: memory_decide(b.get("id"), b.get("action"), b.get("text")),
    ("POST", "/api/memory/retract"): lambda b: memory_retract(b.get("id"), b.get("reason", "")),
}


def load_token(name="token"):
    p = os.path.join(ETC, name)
    try:
        with open(p, encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return None


class Handler(BaseHTTPRequestHandler):
    server_version = "sbx-console"
    token = None
    tighten_token = None      # may call LOCKDOWN_PATH only

    def log_message(self, fmt, *a):          # no request bodies / paths with data in logs
        print(time.strftime("%H:%M:%S"), self.command, self.path.split("?")[0], file=sys.stderr, flush=True)

    def _send(self, code, obj, ctype="application/json"):
        data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # frame-ancestors / X-Frame-Options: another page must not frame the console and steer clicks onto Apply.
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def _host_ok(self):                      # blocks DNS-rebinding from a web page
        h = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return h in ("127.0.0.1", "localhost", "::1")

    def _handle(self, method):
        path = self.path.split("?")[0]
        if not self._host_ok():
            return self._send(403, {"error": "bad host header"})
        if method == "GET" and path == "/":
            with open(os.path.join(_here, "ui.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        route = ROUTES.get((method, path))
        if not route:
            return self._send(404, {"error": "not found"})
        auth = self.headers.get("Authorization", "").encode("utf-8", "replace")
        ok = bool(self.token) and hmac.compare_digest(auth, f"Bearer {self.token}".encode())
        if not ok and path == LOCKDOWN_PATH and self.tighten_token:
            ok = hmac.compare_digest(auth, f"Bearer {self.tighten_token}".encode())
        if not ok:
            return self._send(401, {"error": "bad or missing token"})
        body = {}
        if method == "POST":
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self._send(415, {"error": "application/json required"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._send(400, {"error": "bad Content-Length"})
            if n < 0:
                return self._send(400, {"error": "bad Content-Length"})
            if n > MAX_BODY:
                return self._send(413, {"error": "body too large"})
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
                assert isinstance(body, dict)
            except (ValueError, AssertionError):
                return self._send(400, {"error": "bad json"})
        try:
            return self._send(200, route(body))
        except Bad as e:
            return self._send(400, {"error": str(e)})
        except Conflict as e:
            return self._send(409, {"error": str(e)})
        except Exception as e:               # never leak internals/paths
            print("ERROR", type(e).__name__, e, file=sys.stderr, flush=True)
            return self._send(500, {"error": "internal error"})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


def init():
    """First-run setup: token + the gateway ruleset (nothing from the sandbox forwarded) that nftables.service loads at boot."""
    import secrets
    os.makedirs(ETC, exist_ok=True)
    tp = os.path.join(ETC, "token")
    if not os.path.exists(tp):
        _atomic_write(tp, secrets.token_urlsafe(24) + "\n", 0o640)
    tt = os.path.join(ETC, "tighten-token")
    if not os.path.exists(tt):
        _atomic_write(tt, secrets.token_urlsafe(24) + "\n", 0o640)   # the image gives it to the pi-bridge's group
    rp = os.path.join(ETC, "ruleset.nft")
    if not os.path.exists(rp):
        # eth1 is the private link to the sandbox box in the two-VM layout; on a one-NIC host it simply never matches.
        first = validate_policy({**default_policy(), "sbx_ifaces": [i for i in E("SBXC_SBX_IFACES", "eth1").split(",") if i]})
        _atomic_write(rp, render_ruleset(first)[0])
        _atomic_write(os.path.join(ETC, "policy.json"), json.dumps(first, indent=2) + "\n")
    print(f"initialised {ETC} (token: {tp})")


def main():
    if "--init" in sys.argv:
        return init()
    threading.Thread(target=_expiry_loop, daemon=True).start()
    try:
        fw_check_expiry()                            # a build window that ran out while the console was down
    except Exception as e:
        print(f"expiry check failed: {e}", file=sys.stderr, flush=True)
    Handler.token = load_token()
    Handler.tighten_token = load_token("tighten-token")
    if not Handler.token:
        sys.exit(f"no token at {os.path.join(ETC, 'token')}; run: sbx_console.py --init")
    print(f"sbx-console on http://{LISTEN}:{PORT}", file=sys.stderr, flush=True)
    ThreadingHTTPServer((LISTEN, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
