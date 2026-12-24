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


# ====================================================================== firewall: log
LOG_PERIODS = (5, 30, 1440)                # minutes: 5 min, 30 min, 24 h
LOG_LEVELS = ("off", "low", "medium")
LOG_MAX = 20000                            # newest entries read at most
LOG_FIELD_RE = re.compile(r"\b([A-Z]+)=(\S*)")
LOG_TAG_RE = re.compile(r"\[UFW ([A-Z ]+)\]")


def fw_loglevel(path=UFW_CONF):
    """'off' / 'low' / 'medium' / 'high' / 'full' from ufw.conf (readable by everyone)."""
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if line.strip().upper().startswith("LOGLEVEL="):
                    return line.split("=", 1)[1].strip().lower()
    except OSError:
        return ""
    return "low"


def log_command(minutes):
    """The journalctl call for the kernel's UFW lines; the helper uses the same one."""
    if minutes not in LOG_PERIODS:
        raise ValueError("bad period")
    return ["journalctl", "-k", f"--since=-{minutes}min", "-g", r"\[UFW ", "-o", "short-unix",
            "-n", str(LOG_MAX), "-q", "--no-pager"]


def parse_fw_log(text):
    """journalctl -o short-unix lines → entries, oldest first. AUDIT lines (logging high) repeat
    the real verdict and are skipped."""
    res = []
    for line in text.splitlines():
        m = LOG_TAG_RE.search(line)
        if not m:
            continue
        tag = m.group(1).strip()
        if tag == "AUDIT" or tag.startswith("AUDIT "):
            continue
        try:
            ts = float(line.split(None, 1)[0])
        except (ValueError, IndexError):
            continue
        f = dict(LOG_FIELD_RE.findall(line[m.end():]))
        iin, iout = f.get("IN", ""), f.get("OUT", "")
        direction = "fwd" if iin and iout else "in" if iin else "out"
        src, dst = f.get("SRC", ""), f.get("DST", "")
        proto = f.get("PROTO", "")
        res.append({"ts": ts, "action": "block" if "BLOCK" in tag else "allow" if "ALLOW" in tag else tag.lower(),
                    "tag": tag, "dir": direction, "iface": iin or iout, "src": src, "dst": dst,
                    "proto": proto.lower() if proto.isalpha() else proto,
                    "spt": int(f["SPT"]) if f.get("SPT", "").isdigit() else None,
                    "dpt": int(f["DPT"]) if f.get("DPT", "").isdigit() else None,
                    "remote": src if direction == "in" else dst})
    res.sort(key=lambda e: e["ts"])
    return res


def addr_query(text):
    """Search text → matcher(ip) or None when the text is not an address, a prefix or a network.
    '192.168.0' / '192.168.0.' match 192.168.0.0–255 (whole octets only: '192.168.1' does not match
    192.168.10.5); '10.0.0.0/8' is a network; 'fe80:' an IPv6 prefix."""
    q = (text or "").strip()
    if not q:
        return lambda _ip: True
    if "/" in q:
        try:
            net = ipaddress.ip_network(q, strict=False)
        except ValueError:
            return None
        def in_net(ip):
            try:
                a = ipaddress.ip_address(ip)
            except ValueError:
                return False
            return a.version == net.version and a in net
        return in_net
    if ":" in q:
        if not re.fullmatch(r"[0-9A-Fa-f:]+", q):
            return None
        ql = q.lower()
        return lambda ip: ip.lower().startswith(ql)
    q = q.rstrip(".")
    parts = q.split(".")
    if not 1 <= len(parts) <= 4 or not all(p.isdigit() and int(p) <= 255 for p in parts):
        return None
    if len(parts) == 4:
        return lambda ip: ip == q
    return lambda ip: ip.startswith(q + ".")


def port_query(text):
    """'443' / '27015:27030' / '27015-27030' / '22,80,443' → matcher(port) or None when invalid."""
    q = (text or "").replace(" ", "")
    if not q:
        return lambda _p: True
    ranges = []
    for part in q.split(","):
        pp = parse_port(part)
        if pp is None:
            return None
        ranges.append(pp)
    return lambda p: p is not None and any(lo <= p <= hi for lo, hi in ranges)


def filter_log(entries, direction="all", action="all", match=None, port=None):
    """direction: all / in / out; action: all / block / allow; match from addr_query (src or dst);
    port from port_query (source or destination port)."""
    out = []
    for e in entries:
        if direction != "all" and e["dir"] != direction:
            continue
        if action != "all" and e["action"] != action:
            continue
        if match and not (match(e["src"]) or match(e["dst"])):
            continue
        if port and not (port(e["dpt"]) or port(e["spt"])):
            continue
        out.append(e)
    return out


def log_summary(entries, top=5):
    """Counts and the busiest remote addresses and ports."""
    from collections import Counter
    c = Counter()
    addrs, ports = Counter(), Counter()
    for e in entries:
        c[e["dir"]] += 1
        c[e["action"]] += 1
        if e["remote"]:
            addrs[e["remote"]] += 1
        if e["dpt"] is not None:
            ports[(e["dpt"], e["proto"])] += 1
    return {"total": len(entries), "in": c["in"], "out": c["out"], "fwd": c["fwd"], "block": c["block"],
            "allow": c["allow"], "addrs": addrs.most_common(top), "ports": ports.most_common(top)}


# ====================================================================== current connections
def _sock_addr(text):
    """'1.2.3.4:443' / '[fe80::1]%wlo1:443' / '[::ffff:1.2.3.4]:22' / '0.0.0.0:*' → (address, port or None)."""
    host, _sep, port = text.rpartition(":")
    host = host.split("%")[0].strip("[]")
    if host.lower().startswith("::ffff:") and "." in host:
        host = host[7:]
    return host, int(port) if port.isdigit() else None


def parse_connections(text):
    """`ss -tunapHO` → connections in the shape of the log entries, so filter_log works on them too.
    Same direction, remote address, service port and program = one row with a count. Loopback is
    skipped. Inbound = the local port is one this computer listens on. A connection still being
    opened may be blocked on the way, so its action is 'opening', not 'allow'."""
    socks, listening = [], set()
    for line in text.splitlines():
        p = line.split(None, 6)
        if len(p) < 6 or p[0] not in ("tcp", "udp"):
            continue
        proto, state = p[0], p[1]
        (src, spt), (dst, dpt) = _sock_addr(p[4]), _sock_addr(p[5])
        if dpt is None:
            listening.add((proto, spt))
            continue
        m = re.search(r'\(\("([^"]+)"', p[6]) if len(p) > 6 else None
        socks.append((proto, state, src, spt, dst, dpt, m.group(1) if m else ""))
    res = {}
    for proto, state, local, lpt, remote, rpt, app in socks:
        try:
            if ipaddress.ip_address(remote).is_loopback:
                continue
        except ValueError:
            continue
        inbound = (proto, lpt) in listening
        kind = "active" if state == "ESTAB" else "opening" if state in ("SYN-SENT", "SYN-RECV") else "closing"
        key = (inbound, proto, remote, lpt if inbound else rpt, app, kind)
        if key in res:
            res[key]["count"] += 1
            continue
        res[key] = {"action": "opening" if kind == "opening" else "allow", "state": kind, "count": 1, "app": app,
                    "dir": "in" if inbound else "out", "proto": proto, "remote": remote,
                    "src": remote if inbound else local, "dst": local if inbound else remote,
                    "spt": rpt if inbound else lpt, "dpt": lpt if inbound else rpt}
    order = ("active", "opening", "closing")
    return sorted(res.values(), key=lambda c: (order.index(c["state"]), -c["count"], c["remote"]))


def connections():
    """Open and just-closed connections; None when ss fails. No root: programs of other users stay unnamed."""
    rc, out, _e = run(["ss", "-tunapHO"], timeout=15)
    return parse_connections(out) if rc == 0 else None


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
