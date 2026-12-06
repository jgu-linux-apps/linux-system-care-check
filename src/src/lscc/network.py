"""Network: the firewall (ufw), the routing table and Wi-Fi signal.

Reading needs no root except the ufw rule list (ufw keeps it in root-only files), which comes from the
helper's read-only `fw-status`. Everything here is pure parsing and checking, so it is unit-tested;
the helper validates its own arguments with `rule_args()` too."""
import ipaddress
import json
import re

from .sysrun import run

UFW_CONF = "/etc/ufw/ufw.conf"
ACTIONS = ("allow", "deny", "reject", "limit")
DIRECTIONS = ("in", "out")
PROTOS = ("tcp", "udp", "any")
POLICIES = ("allow", "deny", "reject")
# Services that should never be reachable from the whole internet.
RISKY_PORTS = {23: "Telnet", 445: "SMB", 3306: "MySQL", 3389: "RDP", 5432: "PostgreSQL", 5900: "VNC",
               6379: "Redis", 9200: "Elasticsearch", 11211: "Memcached", 27017: "MongoDB"}
COMMENT_RE = re.compile(r"^[A-Za-z0-9 ._\-ąćęłńóśźżĄĆĘŁŃÓŚŹŻ]{0,60}$")
PORT_RE = re.compile(r"^\d{1,5}([:\-]\d{1,5})?$")


# ====================================================================== firewall: state and rules
def fw_enabled(path=UFW_CONF):
    """True / False from ufw.conf (readable by everyone); None when ufw is not installed."""
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if line.strip().upper().startswith("ENABLED="):
                    return line.split("=", 1)[1].strip().lower() == "yes"
    except OSError:
        return None
    return False


def parse_port(text):
    """'22' / '27015:27030' / '27015-27030' → (lo, hi) or None."""
    t = (text or "").strip()
    if not PORT_RE.match(t):
        return None
    parts = re.split(r"[:\-]", t)
    lo, hi = int(parts[0]), int(parts[-1])
    if not (1 <= lo <= hi <= 65535):
        return None
    return lo, hi


def _net(text):
    t = (text or "").strip()
    if t.lower() in ("", "any", "anywhere"):
        return None
    try:
        return ipaddress.ip_network(t, strict=False)
    except ValueError:
        return False


STATUS_RE = re.compile(r"^\[\s*(\d+)\]\s+(.+?)\s{2,}(ALLOW|DENY|REJECT|LIMIT)(?:\s+(IN|OUT|FWD))?\s+(.+?)\s*(?:#\s*(.*))?$")


def _to_part(to):
    """'22/tcp', '80,443/tcp', '27015:27030/udp', '192.168.1.5 22/tcp', 'Anywhere', 'OpenSSH'
    → (dest, ports [(lo, hi)] or None = all, proto, app)."""
    to = to.replace("(v6)", "").strip()
    iface = None
    m = re.search(r"\s+on\s+(\S+)$", to)
    if m:
        iface, to = m.group(1), to[:m.start()].strip()
    dest, rest = "Anywhere", to
    bits = to.split()
    if len(bits) == 2:
        dest, rest = bits
    if rest in ("Anywhere",):
        return dest, None, "any", None, iface
    proto = "any"
    if "/" in rest:
        rest, proto = rest.rsplit("/", 1)
    ports = []
    for p in rest.split(","):
        pp = parse_port(p)
        if pp is None:
            # an application profile (OpenSSH, "Nginx Full"…) or an address only
            if _net(rest):
                return rest, None, proto, None, iface
            return dest, None, proto, to, iface
        ports.append(pp)
    return dest, ports, proto, None, iface


def parse_ufw_status(text):
    """Output of the helper's fw-status (`ufw status verbose`, then `ufw status numbered`)."""
    res = {"active": None, "defaults": {}, "rules": [], "logging": ""}
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("Status:"):
            res["active"] = s.split(":", 1)[1].strip() == "active"
        elif s.startswith("Default:"):
            for m in re.finditer(r"(\w+) \((\w+)\)", s):
                res["defaults"][m.group(2)] = m.group(1)
        elif s.startswith("Logging:"):
            res["logging"] = s.split(":", 1)[1].strip()
        m = STATUS_RE.match(s)
        if m:
            num, to, action, direction, src, comment = m.groups()
            v6 = "(v6)" in to or "(v6)" in src
            dest, ports, proto, app, iface = _to_part(to)
            res["rules"].append({
                "num": int(num), "to": to.strip(), "action": action.lower(), "dir": (direction or "IN").lower(),
                "src": src.replace("(v6)", "").strip(), "comment": (comment or "").strip(), "v6": v6,
                "dest": dest, "ports": ports, "proto": proto, "app": app, "iface": iface,
                "text": s.split("]", 1)[1].strip(),
            })
    return res


def _covers(a, b):
    """Does rule a match every packet that rule b matches (same direction and IP family)?"""
    if a["dir"] != b["dir"] or a["v6"] != b["v6"] or a["app"] or b["app"]:
        return False
    if a["iface"] and a["iface"] != b["iface"]:
        return False
    if a["proto"] != "any" and a["proto"] != b["proto"]:
        return False
    if a["ports"] is not None:
        if b["ports"] is None:
            return False
        if not all(any(alo <= lo and hi <= ahi for alo, ahi in a["ports"]) for lo, hi in b["ports"]):
            return False
    for fa, fb in (("src", "src"), ("dest", "dest")):
        na, nb = _net(a[fa]), _net(b[fb])
        if na is False or nb is False:
            if a[fa] != b[fb]:
                return False
            continue
        if na is None:
            continue
        if nb is None or na.version != nb.version or not nb.subnet_of(na):
            return False
    return True


def issues(rules):
    """[(kind, rule, other)] — kind: 'duplicate' (same as an earlier rule), 'shadowed' (an earlier rule
    already catches all its traffic, so it never applies) or 'risky' (a database / remote-desktop port
    open to the whole internet)."""
    out = []
    for i, r in enumerate(rules):
        for e in rules[:i]:
            if _covers(e, r):
                same = _covers(r, e) and e["action"] == r["action"]
                out.append(("duplicate" if same else "shadowed", r, e))
                break
        if r["action"] in ("allow", "limit") and r["dir"] == "in" and _net(r["src"]) is None and r["ports"]:
            for lo, hi in r["ports"]:
                hit = [n for p, n in RISKY_PORTS.items() if lo <= p <= hi]
                if hit:
                    out.append(("risky", r, ", ".join(hit)))
                    break
    return out


def simulate(rules, defaults, src, port, proto="tcp", direction="in"):
    """Walk the rules in order like the kernel does: (matching rule or None, resulting action)."""
    try:
        ip = ipaddress.ip_address(src)
    except ValueError:
        ip = None
    for r in rules:
        if r["dir"] != direction or r["app"]:
            continue
        if ip is not None and r["v6"] != (ip.version == 6):
            continue
        if r["proto"] != "any" and r["proto"] != proto:
            continue
        if r["ports"] is not None and not any(lo <= port <= hi for lo, hi in r["ports"]):
            continue
        n = _net(r["src"] if direction == "in" else r["dest"])
        if n is False or (n is not None and (ip is None or ip.version != n.version or ip not in n)):
            continue
        return r, r["action"]
    key = {"in": "incoming", "out": "outgoing"}[direction]
    return None, defaults.get(key, "deny" if direction == "in" else "allow")


def rule_args(action, direction, proto, port, src, comment=""):
    """Check a new rule and build the ufw arguments; raises ValueError with the reason.
    The helper calls this again with the same strings before running anything."""
    if action not in ACTIONS:
        raise ValueError("bad action")
    if direction not in DIRECTIONS:
        raise ValueError("bad direction")
    if proto not in PROTOS:
        raise ValueError("bad protocol")
    args = [action, direction]
    if proto != "any":
        args += ["proto", proto]
    n = _net(src)
    if n is False:
        raise ValueError("bad address")
    args += ["from", str(n) if n else "any", "to", "any"]
    if port:
        pp = parse_port(port)
        if pp is None:
            raise ValueError("bad port")
        if pp[0] != pp[1] and proto == "any":
            raise ValueError("a port range needs tcp or udp")
        args += ["port", f"{pp[0]}" if pp[0] == pp[1] else f"{pp[0]}:{pp[1]}"]
    if comment:
        if not COMMENT_RE.match(comment):
            raise ValueError("bad comment")
        args += ["comment", comment]
    return args


# ====================================================================== routing
def routes(v6=False):
    rc, out, _e = run(["ip", "-j", "-6" if v6 else "-4", "route", "show", "table", "main"])
    if rc != 0:
        return []
    try:
        data = json.loads(out or "[]")
    except ValueError:
        return []
    return parse_routes(data)


def parse_routes(data):
    res = []
    for r in data:
        res.append({"dst": r.get("dst", ""), "gateway": r.get("gateway", ""), "dev": r.get("dev", ""),
                    "metric": int(r.get("metric", 0) or 0), "proto": r.get("protocol", ""),
                    "src": r.get("prefsrc", ""), "down": "linkdown" in (r.get("flags") or [])})
    # the default route actually used: the lowest metric among the ones whose link is up
    defaults = [r for r in res if r["dst"] == "default" and not r["down"]]
    best = min(defaults, key=lambda r: r["metric"]) if defaults else None
    for r in res:
        r["used"] = r is best
    return res


def route_get(dest):
    """Where would a packet to dest go: dict or None (bad address / no route)."""
    try:
        ipaddress.ip_address(dest)
    except ValueError:
        return None
    rc, out, _e = run(["ip", "-j", "route", "get", dest])
    if rc != 0:
        return None
    try:
        r = json.loads(out)[0]
    except (ValueError, IndexError):
        return None
    return {"dst": r.get("dst", dest), "gateway": r.get("gateway", ""), "dev": r.get("dev", ""),
            "src": r.get("prefsrc", "")}


# ====================================================================== Wi-Fi
def _split_nmcli(line):
    """nmcli -t escapes ':' as '\\:' — split on the unescaped ones."""
    parts, cur, esc = [], "", False
    for ch in line:
        if esc:
            cur += ch
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    return parts


def parse_wifi_list(text):
    nets = []
    for line in text.splitlines():
        p = _split_nmcli(line)
        if len(p) < 8:
            continue
        inuse, ssid, sig, chan, freq, rate, sec, bssid = p[:8]
        nets.append({"in_use": inuse.strip() == "*", "ssid": ssid, "signal": int(sig or 0),
                     "chan": int(chan or 0), "freq": int((freq.split() or ["0"])[0]),
                     "rate": rate, "security": sec.strip() or "", "bssid": bssid})
    nets.sort(key=lambda n: (not n["in_use"], -n["signal"]))
    return nets


def wifi_networks(rescan=False):
    rc, out, _e = run(["nmcli", "-t", "-f", "IN-USE,SSID,SIGNAL,CHAN,FREQ,RATE,SECURITY,BSSID", "dev", "wifi",
                       "list", "--rescan", "yes" if rescan else "no"], timeout=20)
    return parse_wifi_list(out) if rc == 0 else []


def parse_iw_link(text):
    if not text.strip() or text.startswith("Not connected"):
        return None
    d = {"ssid": "", "dbm": None, "freq": 0, "rx": "", "tx": "", "width": ""}
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("SSID:"):
            d["ssid"] = s[5:].strip()
        elif s.startswith("signal:"):
            m = re.search(r"(-?\d+)", s)
            d["dbm"] = int(m.group(1)) if m else None
        elif s.startswith("freq:"):
            d["freq"] = int(float(s[5:].strip() or 0))
        elif s.startswith("rx bitrate:") or s.startswith("tx bitrate:"):
            m = re.search(r"([\d.]+) MBit/s(?:\s+(\d+)MHz)?", s)
            if m:
                d[s[:2]] = m.group(1)
                if m.group(2):
                    d["width"] = m.group(2)
    return d


def wifi_device():
    rc, out, _e = run(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "dev"])
    for line in out.splitlines() if rc == 0 else []:
        p = _split_nmcli(line)
        if len(p) >= 3 and p[1] == "wifi" and p[2].startswith("connected"):
            return p[0]
    return None


def wifi_link():
    dev = wifi_device()
    if not dev:
        return None
    rc, out, _e = run(["iw", "dev", dev, "link"])
    d = parse_iw_link(out) if rc == 0 else None
    if d:
        d["dev"] = dev
    return d


def signal_quality(dbm):
    """dBm → (percent, word key): the usual -30 (excellent) … -90 (unusable) scale."""
    if dbm is None:
        return 0, "none"
    pct = max(0, min(100, round((dbm + 90) * 100 / 60)))
    word = "excellent" if dbm >= -55 else "good" if dbm >= -67 else "fair" if dbm >= -75 else "weak"
    return pct, word


def band(freq):
    return "6 GHz" if freq >= 5925 else "5 GHz" if freq >= 4900 else "2.4 GHz" if freq else ""


def channel_hint(nets):
    """On 2.4 GHz only channels 1, 6 and 11 do not overlap: suggest the least crowded one when ours is busy.
    Returns (our_channel, crowd, best) or None."""
    mine = next((n for n in nets if n["in_use"]), None)
    if not mine or not (1 <= mine["chan"] <= 14):
        return None
    crowd = {c: 0 for c in (1, 6, 11)}
    for n in nets:
        if n is mine or not (1 <= n["chan"] <= 14) or n["bssid"][:14] == mine["bssid"][:14]:
            continue
        nearest = min(crowd, key=lambda c: abs(c - n["chan"]))
        crowd[nearest] += 1
    ours = min(crowd, key=lambda c: abs(c - mine["chan"]))
    best = min(crowd, key=lambda c: crowd[c])
    if crowd[ours] >= 2 and crowd[best] < crowd[ours]:
        return mine["chan"], crowd[ours], best
    return None


def ping(host, timeout=2):
    """Round-trip time in ms, or None."""
    rc, out, _e = run(["ping", "-c", "1", "-W", str(timeout), host], timeout=timeout + 2)
    m = re.search(r"time=([\d.]+)", out)
    return float(m.group(1)) if rc == 0 and m else None
