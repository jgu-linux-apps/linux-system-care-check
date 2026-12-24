"""Network pages: Firewall (ufw rules, checks, traffic test), Routing and Wi-Fi."""
import ipaddress

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from .. import helperclient, network  # noqa: E402
from ..i18n import _  # noqa: E402
from .common import Chart, card, chip, clear, confirm, in_background, label, page_box, scrolled  # noqa: E402
from .pages import Operator, button, header, helper_step, preview_note  # noqa: E402

ACTION_NAMES = {"allow": "Zezwól", "deny": "Odrzuć", "reject": "Odrzuć z odpowiedzią", "limit": "Zezwól z limitem"}
DIR_NAMES = {"in": "Przychodzące", "out": "Wychodzące"}
PROTO_NAMES = {"tcp": "TCP", "udp": "UDP", "any": "Oba"}
POLICY_NAMES = {"allow": "zezwól", "deny": "odrzuć", "reject": "odrzuć z odpowiedzią", "disabled": "wyłączone"}
# name, port, proto
TEMPLATES = [("Własna", "", "tcp"), ("SSH", "22", "tcp"), ("HTTP", "80", "tcp"), ("HTTPS", "443", "tcp"),
             ("Samba", "445", "tcp"), ("KDE Connect / GSConnect", "1714:1764", "tcp"), ("DNS", "53", "udp"),
             ("Steam Remote Play", "27031:27036", "udp")]
DISABLE_FOR = [(15, "Na 15 minut"), (60, "Na 1 godzinę"), (240, "Na 4 godziny"), (0, "Na stałe")]
QUALITY = {"excellent": "znakomity", "good": "dobry", "fair": "średni", "weak": "słaby", "none": "brak"}


def _combo(title, items, selected=0):
    r = Adw.ComboRow(title=title, model=Gtk.StringList.new(items))
    r.set_selected(selected)
    return r


def _ports_text(r):
    if r["app"]:
        return r["app"]
    if r["ports"] is None:
        return _("wszystkie porty")
    p = ",".join(str(lo) if lo == hi else f"{lo}:{hi}" for lo, hi in r["ports"])
    return p + ("" if r["proto"] == "any" else "/" + r["proto"])


# ====================================================================== Firewall
class FirewallPage(Gtk.Box):
    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self.status = None          # parsed fw-status once the rules were read
        self.box = page_box()
        self.append(scrolled(self.box))
        self.refresh()

    # ------------------------------------------------------------ layout
    def refresh(self):
        clear(self.box)
        self.box.append(header(_("Zapora sieciowa"), _("Reguły ruchu przychodzącego i wychodzącego (ufw)"),
                               button(_("Sprawdź"), self.refresh, icon="view-refresh-symbolic")))
        on = network.fw_enabled()
        if on is None:
            c = card()
            c.append(label(_("Zapora ufw nie jest zainstalowana."), "title-4"))
            c.append(label(_("Zainstaluj pakiet ufw (sudo apt install ufw), a potem wróć tutaj."), "dim-label"))
            self.box.append(c)
            return
        self._switch_card(on)
        if note := preview_note():
            self.box.append(label(note, "dim-label caption"))
        if self.status is None:
            c = card()
            c.append(label(_("Lista reguł jest dostępna tylko dla administratora."), "title-4"))
            c.append(label(_("Wczytanie niczego nie zmienia — aplikacja tylko odczyta reguły (ufw status)."), "dim-label"))
            b = button(_("Wczytaj reguły"), self._load, primary=True, icon="dialog-password-symbolic")
            b.set_halign(Gtk.Align.START)
            c.append(b)
            self.box.append(c)
            return
        self._defaults()
        self._issues()
        self._rules()
        self._tester()

    def _switch_card(self, on):
        c = card()
        row = Gtk.Box(spacing=14)
        row.append(Gtk.Image(icon_name="security-high-symbolic" if on else "security-low-symbolic", pixel_size=40))
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True, valign=Gtk.Align.CENTER)
        col.append(label(_("Zapora włączona") if on else _("Zapora wyłączona"), "title-3"))
        sub = _("Komputer przyjmuje tylko ruch dozwolony regułami.") if on else \
            _("Komputer przyjmuje połączenia na wszystkich otwartych portach.")
        if self.status:
            sub += f" · {len(self.status['rules'])} {_('reguł')}"
        col.append(label(sub, "dim-label"))
        row.append(col)
        sw = Gtk.Switch(active=on, valign=Gtk.Align.CENTER, tooltip_text=_("Włącz lub wyłącz zaporę"))
        sw.connect("state-set", self._toggle)
        row.append(sw)
        c.append(row)
        if not on:
            c.add_css_class("lscc-warn-card")
        self.box.append(c)

    def _defaults(self):
        d = self.status["defaults"]
        grp = Adw.PreferencesGroup(title=_("Zasady domyślne"),
                                   description=_("Co dzieje się z ruchem, do którego nie pasuje żadna reguła."))
        for key, title in (("incoming", _("Przychodzące")), ("outgoing", _("Wychodzące"))):
            cur = d.get(key, "deny")
            names = [_(POLICY_NAMES[p]) for p in network.POLICIES]
            cr = _combo(title, names, network.POLICIES.index(cur) if cur in network.POLICIES else 1)
            ap = Gtk.Button(label=_("Zastosuj"), valign=Gtk.Align.CENTER)
            ap.add_css_class("flat")
            ap.connect("clicked", lambda *_a, k=key, r=cr, t=title: self._set_default(k, network.POLICIES[r.get_selected()], t))
            cr.add_suffix(ap)
            grp.add(cr)
        self.box.append(grp)

    def _issues(self):
        found = network.issues(self.status["rules"])
        if not found:
            c = card()
            c.append(label("✓ " + _("Brak duplikatów, przesłoniętych reguł i ryzykownie otwartych portów."), "dim-label"))
            self.box.append(c)
            return
        grp = Adw.PreferencesGroup(title=_("Do sprawdzenia"))
        for kind, r, other in found:
            if kind == "duplicate":
                t, s, k = _("Duplikat"), _("Reguła #{a} powtarza regułę #{b}.").format(a=r["num"], b=other["num"]), "warn"
            elif kind == "shadowed":
                t, s, k = _("Przesłonięta"), _("Reguła #{a} nigdy nie zadziała — #{b} łapie ten ruch wcześniej.").format(
                    a=r["num"], b=other["num"]), "warn"
            else:
                t, s, k = _("Ryzyko"), _("#{a}: {svc} dostępne z całego internetu.").format(a=r["num"], svc=other), "sec"
            row = Adw.ActionRow(title=s)
            row.add_prefix(chip(t, k))
            grp.add(row)
        self.box.append(grp)

    def _rules(self):
        grp = Adw.PreferencesGroup(title=_("Reguły"),
                                   description=_("Sprawdzane po kolei od góry; pierwsza pasująca decyduje."))
        add = Gtk.Button(child=Adw.ButtonContent(icon_name="list-add-symbolic", label=_("Dodaj regułę")))
        add.add_css_class("flat")
        add.connect("clicked", lambda *_a: RuleDialog(self).present(self.win))
        grp.set_header_suffix(add)
        if not self.status["rules"]:
            grp.add(Adw.ActionRow(title=_("Brak reguł — działa tylko zasada domyślna.")))
        for r in self.status["rules"]:
            row = Adw.ActionRow(title=GLib.markup_escape_text(f"#{r['num']}  {_ports_text(r)}"
                                                              + (f"  ({r['comment']})" if r["comment"] else "")))
            src = _("wszędzie") if r["src"] == "Anywhere" else r["src"]
            bits = [_(DIR_NAMES[r["dir"]]) if r["dir"] in DIR_NAMES else r["dir"], _("z") + ": " + src]
            if r["iface"]:
                bits.append(r["iface"])
            if r["v6"]:
                bits.append("IPv6")
            row.set_subtitle(GLib.markup_escape_text(" · ".join(bits)))
            row.add_prefix(chip(_(ACTION_NAMES[r["action"]]), "ok" if r["action"] in ("allow", "limit") else "sec"))
            dl = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER, tooltip_text=_("Usuń regułę"))
            dl.add_css_class("flat")
            dl.connect("clicked", lambda *_a, rr=r: self._delete(rr))
            row.add_suffix(dl)
            grp.add(row)
        self.box.append(grp)

    def _tester(self):
        grp = Adw.PreferencesGroup(title=_("Test ruchu"),
                                   description=_("Symulacja: którą regułę trafiłby pakiet. Nic nie jest wysyłane."))
        ip = Adw.EntryRow(title=_("Adres IP nadawcy (lub odbiorcy dla wychodzących)"), text="8.8.8.8")
        port = Adw.EntryRow(title=_("Port"), text="22")
        proto = _combo(_("Protokół"), ["TCP", "UDP"])
        dirc = _combo(_("Kierunek"), [_("Przychodzące"), _("Wychodzące")])
        for w in (ip, port, proto, dirc):
            grp.add(w)
        res = label("", "dim-label")
        res.set_margin_top(8)
        go = button(_("Testuj"), lambda: self._test(ip, port, proto, dirc, res), icon="media-playback-start-symbolic")
        go.set_halign(Gtk.Align.START)
        go.set_margin_top(8)
        self.box.append(grp)
        self.box.append(go)
        self.box.append(res)

    # ------------------------------------------------------------ actions
    def _load(self):
        def work():
            return helperclient.run("fw-status", preview=False, timeout=60)

        def done(res, err):
            ok, out = res if res else (False, str(err))
            if not ok:
                self.win.toast(Adw.Toast(title=_("Nie udało się wczytać reguł") + (": " + out if out else "")))
                return
            self.status = network.parse_ufw_status(out)
            self.refresh()
        in_background(work, done)

    def _after(self):
        if self.status is not None:
            self._load()
        else:
            self.refresh()

    def _toggle(self, sw, state):
        if state:
            confirm(self.win, _("Włączyć zaporę?"), ["ufw --force enable", _("Obowiązują zapisane reguły i zasady domyślne.")],
                    _("Włącz"), lambda _b: Operator(self.win).run(
                        _("Włączanie zapory"), [helper_step(_("Włączanie zapory"), "fw-enable")], "firewall",
                        _("Zapora: włączona"), after=self._after))
            GLib.idle_add(lambda: (self.refresh(), False)[1])
            return True
        d = Adw.AlertDialog(heading=_("Wyłączyć zaporę?"),
                            body=_("Komputer będzie przyjmował połączenia na wszystkich otwartych portach. "
                                   "Reguły zostaną zachowane."))
        dd = Gtk.DropDown(model=Gtk.StringList.new([_(t) for _m, t in DISABLE_FOR]))
        d.set_extra_child(dd)
        d.add_response("cancel", _("Anuluj"))
        d.add_response("off", _("Wyłącz"))
        d.set_response_appearance("off", Adw.ResponseAppearance.DESTRUCTIVE)
        d.set_default_response("cancel")

        def resp(_d, r):
            if r != "off":
                return
            mins, txt = DISABLE_FOR[dd.get_selected()]
            Operator(self.win).run(_("Wyłączanie zapory"),
                                   [helper_step(_("Wyłączanie zapory") + f" ({_(txt).lower()})", "fw-disable", str(mins))],
                                   "firewall", _("Zapora: wyłączona") + f" ({_(txt).lower()})",
                                   after=self._after)
        d.connect("response", resp)
        d.present(self.win)
        GLib.idle_add(lambda: (self.refresh(), False)[1])
        return True

    def _set_default(self, key, policy, title):
        confirm(self.win, _("Zmienić zasadę domyślną?"), [f"{title}: {_(POLICY_NAMES[policy])}", f"ufw default {policy} {key}"],
                _("Zastosuj"), lambda _b: Operator(self.win).run(
                    _("Zasada domyślna"), [helper_step(f"ufw default {policy} {key}", "fw-default", key, policy)],
                    "firewall", _("Zapora") + f": {title} → {_(POLICY_NAMES[policy])}", after=self._after))

    def _delete(self, r):
        confirm(self.win, _("Usunąć regułę?"), [f"#{r['num']}  {r['text']}", f"ufw delete {r['num']}"], _("Usuń"),
                lambda _b: Operator(self.win).run(
                    _("Usuwanie reguły"), [helper_step(_("Usuwanie reguły") + f" #{r['num']}", "fw-delete", str(r["num"]), r["text"])],
                    "firewall", _("Zapora: usunięto regułę") + f" {r['text']}", after=self._after), destructive=True)

    def add_rule(self, pos, args, comment):
        cmd = "ufw " + (f"insert {pos} " if pos else "") + " ".join(network.rule_args(*args, comment))
        confirm(self.win, _("Dodać regułę?"), [cmd], _("Dodaj"), lambda _b: Operator(self.win).run(
            _("Dodawanie reguły"), [helper_step(cmd, "fw-add", str(pos), *args, comment)],
            "firewall", _("Zapora: nowa reguła") + f" {comment or ' '.join(args)}", after=self._after))

    def _test(self, ip, port, proto, dirc, res):
        try:
            p = int(port.get_text().strip())
            assert 1 <= p <= 65535
            ipaddress.ip_address(ip.get_text().strip())
        except (ValueError, AssertionError):
            res.set_text(_("Podaj poprawny adres IP i port (1–65535)."))
            return
        direction = ("in", "out")[dirc.get_selected()]
        r, act = network.simulate(self.status["rules"], self.status["defaults"], ip.get_text().strip(), p,
                                  ("tcp", "udp")[proto.get_selected()], direction)
        verdict = _("Przepuszczony") if act in ("allow", "limit") else _("Zablokowany")
        if r:
            res.set_text(f"{verdict} — {_('reguła')} #{r['num']} ({_ports_text(r)}, {_(ACTION_NAMES[r['action']]).lower()})")
        else:
            res.set_text(f"{verdict} — {_('żadna reguła nie pasuje, decyduje zasada domyślna')} ({_(POLICY_NAMES.get(act, act))})")


class RuleDialog(Adw.Dialog):
    """Add a rule: fields like a cloud firewall portal, live checks and the exact ufw command."""

    def __init__(self, page):
        super().__init__(title=_("Nowa reguła"), content_width=520)
        self.page = page
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        tv.add_top_bar(hb)
        box = page_box()
        grp = Adw.PreferencesGroup()
        self.tpl = _combo(_("Szablon"), [_(t[0]) if t[0] == "Własna" else t[0] for t in TEMPLATES])
        self.name = Adw.EntryRow(title=_("Nazwa (komentarz)"))
        self.action = _combo(_("Akcja"), [_(ACTION_NAMES[a]) for a in network.ACTIONS])
        self.dir = _combo(_("Kierunek"), [_(DIR_NAMES[d]) for d in network.DIRECTIONS])
        self.proto = _combo(_("Protokół"), [PROTO_NAMES[p] if p != "any" else _(PROTO_NAMES[p]) for p in network.PROTOS])
        self.port = Adw.EntryRow(title=_("Port lub zakres (np. 22 albo 27015:27030)"))
        self.src = Adw.EntryRow(title=_("Źródło: adres lub sieć (puste = wszędzie)"))
        n = len(page.status["rules"])
        self.pos = Adw.SpinRow.new_with_range(0, n + 1, 1)
        self.pos.set_title(_("Pozycja (priorytet)"))
        self.pos.set_subtitle(_("1 = sprawdzana najpierw, 0 = na końcu listy"))
        for w in (self.tpl, self.name, self.action, self.dir, self.proto, self.port, self.src, self.pos):
            grp.add(w)
        box.append(grp)
        self.check = label("", "dim-label")
        self.cmd = label("", "monospace caption")
        self.cmd.set_selectable(True)
        box.append(self.check)
        box.append(self.cmd)
        self.ok = button(_("Dodaj"), self._apply, primary=True)
        self.ok.set_halign(Gtk.Align.END)
        box.append(self.ok)
        tv.set_content(scrolled(box))
        self.set_child(tv)
        self.tpl.connect("notify::selected", self._template)
        for w in (self.action, self.dir, self.proto, self.tpl):
            w.connect("notify::selected", lambda *_a: self._update())
        for w in (self.name, self.port, self.src):
            w.connect("changed", lambda *_a: self._update())
        self.pos.connect("notify::value", lambda *_a: self._update())
        self.set_size_request(420, 560)
        self._update()

    def _template(self, *_a):
        name, port, proto = TEMPLATES[self.tpl.get_selected()]
        if port:
            self.port.set_text(port)
            self.proto.set_selected(network.PROTOS.index(proto))
            if not self.name.get_text():
                self.name.set_text(name.split(" /")[0])

    def _values(self):
        return [network.ACTIONS[self.action.get_selected()], network.DIRECTIONS[self.dir.get_selected()],
                network.PROTOS[self.proto.get_selected()], self.port.get_text().strip(), self.src.get_text().strip()]

    def _update(self):
        args = self._values()
        comment = self.name.get_text().strip()
        pos = int(self.pos.get_value())
        try:
            rule = network.rule_args(*args, comment)
        except ValueError as e:
            self.check.set_text("✗ " + _(ERRORS.get(str(e), str(e))))
            self.cmd.set_text("")
            self.ok.set_sensitive(False)
            return
        self.ok.set_sensitive(True)
        self.cmd.set_text("sudo ufw " + (f"insert {pos} " if pos else "") + " ".join(rule))
        # where it would land, and what that does to the list
        rules = list(self.page.status["rules"])
        action, direction, proto, port, src = args
        pp = network.parse_port(port)
        net = network._net(src)
        cand = {"num": 0, "action": action, "dir": direction, "proto": proto, "ports": [pp] if pp else None,
                "src": str(net) if net else "Anywhere", "dest": "Anywhere", "app": None, "iface": None,
                "v6": bool(net and net.version == 6), "text": ""}
        at = pos - 1 if 0 < pos <= len(rules) else len(rules)
        rules.insert(at, cand)
        mine = [(k, r, o) for k, r, o in network.issues(rules) if r is cand or o is cand]
        if not mine:
            self.check.set_text("✓ " + _("Brak konfliktów z istniejącymi regułami."))
            return
        k, r, o = mine[0]
        if k == "risky":
            self.check.set_text("⚠ " + _("{svc} będzie dostępne z całego internetu.").format(svc=o))
        elif r is cand:
            self.check.set_text("⚠ " + (_("Powtarza regułę #{b}.") if k == "duplicate"
                                        else _("Nie zadziała — reguła #{b} łapie ten ruch wcześniej.")).format(b=o["num"]))
        else:
            self.check.set_text("⚠ " + _("Przesłoni regułę #{b}.").format(b=r["num"]))

    def _apply(self):
        comment = self.name.get_text().strip()
        pos = int(self.pos.get_value())
        if pos > len(self.page.status["rules"]):
            pos = 0
        self.close()
        self.page.add_rule(pos, self._values(), comment)


ERRORS = {"bad port": "Niepoprawny port (1–65535).", "bad address": "Niepoprawny adres lub sieć.",
          "a port range needs tcp or udp": "Zakres portów wymaga TCP albo UDP.",
          "bad comment": "Nazwa: tylko litery, cyfry, spacje, kropki i myślniki (do 60 znaków)."}


# ====================================================================== Routing
class RoutingPage(Gtk.Box):
    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self.v6 = False
        self.box = page_box()
        self.append(scrolled(self.box))
        self.refresh()

    def refresh(self):
        clear(self.box)
        fam = Gtk.DropDown(model=Gtk.StringList.new(["IPv4", "IPv6"]), selected=int(self.v6), valign=Gtk.Align.CENTER)
        fam.connect("notify::selected", lambda d, _p: (setattr(self, "v6", bool(d.get_selected())), self.refresh()))
        self.box.append(header(_("Routing"), _("Dokąd komputer wysyła ruch: trasy, bramy i interfejsy"), fam,
                               button(_("Sprawdź"), self.refresh, icon="view-refresh-symbolic")))
        rs = network.routes(self.v6)
        grp = Adw.PreferencesGroup(title=_("Tablica tras (main)"))
        if not rs:
            grp.add(Adw.ActionRow(title=_("Brak tras.")))
        for r in rs:
            row = Adw.ActionRow(title=r["dst"])
            bits = []
            if r["gateway"]:
                bits.append(_("przez") + " " + r["gateway"])
            bits.append(r["dev"])
            if r["metric"]:
                bits.append(_("metryka") + f" {r['metric']}")
            if r["src"]:
                bits.append(_("źródło") + " " + r["src"])
            if r["proto"]:
                bits.append({"dhcp": "DHCP", "kernel": _("jądro"), "static": _("statyczna"), "boot": _("statyczna"),
                             "ra": "RA"}.get(r["proto"], r["proto"]))
            row.set_subtitle(" · ".join(bits))
            if r["used"]:
                row.add_suffix(chip(_("używana"), "ok"))
            elif r["dst"] == "default":
                row.add_suffix(chip(_("zapasowa"), "warn"))
            if r["down"]:
                row.add_suffix(chip(_("brak łącza"), ""))
            grp.add(row)
        self.box.append(grp)
        defs = [r for r in rs if r["dst"] == "default"]
        if len(defs) > 1:
            self.box.append(label(_("Kilka tras domyślnych: wygrywa ta z najniższą metryką, której łącze działa."),
                                  "dim-label caption"))

        g2 = Adw.PreferencesGroup(title=_("Dokąd idzie ruch?"),
                                  description=_("Podaj adres IP, a aplikacja pokaże trasę i zmierzy ping."))
        e = Adw.EntryRow(title=_("Adres IP"), text="1.1.1.1" if not self.v6 else "2606:4700:4700::1111",
                         show_apply_button=True)
        out = label("", "dim-label")
        e.connect("apply", lambda w: self._get(w.get_text().strip(), out))
        g2.add(e)
        self.box.append(g2)
        self.box.append(out)
        self.box.append(label(_("Trasy zmienisz w Ustawieniach sieci (IPv4/IPv6 → Trasy) — wtedy przetrwają restart."),
                              "dim-label caption"))

    def _get(self, dest, out):
        def work():
            r = network.route_get(dest)
            return r, (network.ping(dest) if r else None)

        def done(res, _err):
            r, ms = res if res else (None, None)
            if not r:
                out.set_text(_("Niepoprawny adres albo brak trasy."))
                return
            via = (_("przez") + " " + r["gateway"] + ", ") if r["gateway"] else ""
            out.set_text(f"{dest} → {via}{r['dev']} · {_('źródło')} {r['src']} · "
                         + (f"ping {ms:.0f} ms" if ms is not None else _("brak odpowiedzi na ping")))
        out.set_text(_("Sprawdzam…"))
        in_background(work, done)


# ====================================================================== Wi-Fi
class WifiPage(Gtk.Box):
    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self.hist = []
        self.timer = None
        self.box = page_box()
        self.append(scrolled(self.box))
        self.connect("map", lambda *_: self._start())
        self.connect("unmap", lambda *_: self._stop())
        self.refresh()

    def _start(self):
        if self.timer is None:
            self.timer = GLib.timeout_add_seconds(3, self._tick)

    def _stop(self):
        if self.timer is not None:
            GLib.source_remove(self.timer)
            self.timer = None

    def _tick(self):
        in_background(network.wifi_link, lambda link, _e: self._live(link))
        return True

    def refresh(self, rescan=False):
        clear(self.box)
        self.box.append(header(_("Wi‑Fi"), _("Siła sygnału od routera i sieci w pobliżu"),
                               button(_("Skanuj"), lambda: self.refresh(True), icon="view-refresh-symbolic")))
        self.stats = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=4, min_children_per_line=2,
                                 column_spacing=12, row_spacing=12, homogeneous=True)
        self.box.append(self.stats)
        c = card()
        c.append(label(_("Sygnał (dBm) — ostatnie minuty"), "dim-label caption"))
        self.chart = Chart(height=80, lo=-90, hi=-30)
        c.append(self.chart)
        self.box.append(c)
        self.near = Adw.PreferencesGroup(title=_("Sieci w pobliżu"))
        self.near.add(Adw.ActionRow(title=_("Wczytywanie…")))
        self.box.append(self.near)
        self.hint = label("", "dim-label caption")
        self.box.append(self.hint)

        def work():
            link = network.wifi_link()
            gw = next((r["gateway"] for r in network.routes() if r["used"]), None)
            return link, network.wifi_networks(rescan), (network.ping(gw) if gw else None)
        in_background(work, lambda res, _e: res and self._fill(*res))

    def _stat(self, title, value, sub=""):
        c = card(spacing=2)
        c.append(label(title, "dim-label caption"))
        c.append(label(value, "title-2"))
        if sub:
            c.append(label(sub, "dim-label caption"))
        return c

    def _live(self, link):
        if not link or link.get("dbm") is None:
            return
        self.hist = (self.hist + [link["dbm"]])[-100:]
        self.chart.set_series([(self.hist, "accent")])

    def _fill(self, link, nets, ms):
        clear(self.stats)
        if not link:
            self.stats.append(self._stat(_("Wi‑Fi"), _("brak połączenia")))
        else:
            mine = next((n for n in nets if n["in_use"]), None)
            pct, word = network.signal_quality(link["dbm"])
            pct = mine["signal"] if mine else pct      # the same % as NetworkManager shows in the list
            self.stats.append(self._stat(_("Sygnał"), f"{link['dbm']} dBm", f"{_(QUALITY[word])} · {pct}%"))
            self.stats.append(self._stat(_("Pasmo / kanał"), network.band(link["freq"]),
                                         (f"{_('kanał')} {mine['chan']}" if mine else "")
                                         + (f" · {link['width']} MHz" if link["width"] else "")))
            self.stats.append(self._stat(_("Prędkość łącza"), f"{float(link['rx'] or 0):.0f} Mb/s",
                                         f"↓ {link['rx']} · ↑ {link['tx']}"))
            self.stats.append(self._stat(_("Ping do routera"), f"{ms:.0f} ms" if ms is not None else "—", link["ssid"]))
            self._live(link)
        old, self.near = self.near, Adw.PreferencesGroup(title=_("Sieci w pobliżu"))
        self.box.insert_child_after(self.near, old)
        self.box.remove(old)
        seen = set()
        for n in nets:
            key = (n["ssid"], n["chan"])
            if key in seen:
                continue
            seen.add(key)
            row = Adw.ActionRow(title=GLib.markup_escape_text(n["ssid"] or _("(ukryta sieć)")),
                                subtitle=f"{network.band(n['freq'])} · {_('kanał')} {n['chan']} · {n['security'] or _('otwarta')}")
            lv = Gtk.LevelBar(min_value=0, max_value=100, value=n["signal"], valign=Gtk.Align.CENTER, width_request=90)
            row.add_suffix(lv)
            row.add_suffix(label(f"{n['signal']}%", "dim-label", wrap=False))
            if n["in_use"]:
                row.add_prefix(chip(_("połączono"), "ok"))
            elif not n["security"]:
                row.add_prefix(chip(_("otwarta"), "sec"))
            self.near.add(row)
            if len(seen) >= 20:
                break
        if not nets:
            self.near.add(Adw.ActionRow(title=_("Nie znaleziono sieci.")))
        h = network.channel_hint(nets)
        self.hint.set_text(_("Kanał {c} jest zatłoczony ({n} sieci obok). W routerze lepszy będzie kanał {b}.").format(
            c=h[0], n=h[1], b=h[2]) if h else "")



# ====================================================================== Firewall log
LOG_PERIOD_NAMES = ("Ostatnie 5 minut", "Ostatnie 30 minut", "Ostatnie 24 godziny")
LOG_DIRS = ("all", "in", "out")
LOG_ACTIONS = ("all", "block", "allow")
LOG_ROWS = 300
CONN_STATES = {"active": ("Aktywne", "ok"), "opening": ("Nawiązywane", "warn"), "closing": ("Zamykane", "")}


def _can_read_journal():
    """Members of adm / systemd-journal (and root) read the kernel log; others go through the helper."""
    import grp
    import os
    if os.geteuid() == 0:
        return True
    names = set()
    for g in os.getgroups():
        try:
            names.add(grp.getgrgid(g).gr_name)
        except KeyError:
            pass
    return bool(names & {"adm", "systemd-journal", "wheel"})


class FirewallLogPage(Gtk.Box):
    """What ufw wrote to the kernel log: inbound and outbound packets of the last 5 min / 30 min / 24 h,
    filtered by direction, verdict and an address, prefix (first octets) or network."""

    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self.entries = None
        self.conns = None           # current connections, read once "Check" was pressed
        self.period = 0
        self.seq = 0                # only the newest load may fill the page
        self.resetting = False
        self.via_helper = False
        self.box = page_box()
        self.append(scrolled(self.box))
        self._build()
        if _can_read_journal():
            self._load()

    # ------------------------------------------------------------ layout
    def _build(self):
        self.box.append(header(_("Logi zapory"), _("Ruch przychodzący i wychodzący zapisany przez ufw"),
                               button(_("Sprawdź"), self._check_all, primary=True, icon="system-search-symbolic"),
                               button(_("Odśwież"), self._load, icon="view-refresh-symbolic")))
        self.level_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.box.append(self.level_box)
        self._level_card()

        grp = Adw.PreferencesGroup(title=_("Filtr"))
        self.w_period = _combo(_("Okres"), [_(t) for t in LOG_PERIOD_NAMES])
        self.w_dir = _combo(_("Kierunek"), [_("Wszystkie"), _("Przychodzące"), _("Wychodzące")])
        self.w_act = _combo(_("Wynik"), [_("Wszystkie"), _("Zablokowane"), _("Przepuszczone")])
        self.w_addr = Adw.EntryRow(title=_("Adres, początek adresu lub sieć (np. 192.168.0 albo 10.0.0.0/8)"))
        self.w_port = Adw.EntryRow(title=_("Port, zakres lub lista (np. 443, 27015:27030 albo 22,80,443)"))
        for w in (self.w_period, self.w_dir, self.w_act, self.w_addr, self.w_port):
            grp.add(w)
        self.w_period.connect("notify::selected", self._period_changed)
        self.w_dir.connect("notify::selected", lambda *_a: self._show())
        self.w_act.connect("notify::selected", lambda *_a: self._show())
        self.w_addr.connect("changed", lambda *_a: self._show())
        self.w_port.connect("changed", lambda *_a: self._show())
        self.box.append(grp)

        self.out = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self.box.append(self.out)
        self._show()

    def _level_card(self):
        clear(self.level_box)
        lvl = network.fw_loglevel()
        if lvl in ("medium", "high", "full") or not lvl:
            return
        c = card()
        if lvl == "off":
            c.append(label(_("Logowanie zapory jest wyłączone"), "title-4"))
            c.append(label(_("ufw nic nie zapisuje, więc nie ma czego pokazać. Poziom medium zapisuje zablokowane "
                             "i nowe przepuszczone połączenia w obu kierunkach."), "dim-label"))
        else:
            c.append(label(_("Poziom logowania: low — widać tylko zablokowane pakiety"), "title-4"))
            c.append(label(_("Przepuszczony ruch (w tym prawie cały wychodzący) nie jest zapisywany. Poziom medium "
                             "zapisuje też nowe przepuszczone połączenia; dziennik będzie większy."), "dim-label"))
        b = button(_("Ustaw poziom medium"), self._set_medium, icon="dialog-password-symbolic")
        b.set_halign(Gtk.Align.START)
        c.append(b)
        c.add_css_class("lscc-warn-card")
        self.level_box.append(c)

    def _show(self):
        if self.resetting:
            return
        clear(self.out)
        if self.entries is None:
            self._connections(self.conns)
            c = card()
            if _can_read_journal():
                c.append(label(_("Wczytywanie…"), "dim-label"))
            else:
                c.append(label(_("Dziennik jądra jest dostępny tylko dla administratora."), "title-4"))
                c.append(label(_("Wczytanie niczego nie zmienia — aplikacja tylko odczyta wpisy zapory."), "dim-label"))
                b = button(_("Wczytaj logi"), lambda: self._load(helper=True), primary=True, icon="dialog-password-symbolic")
                b.set_halign(Gtk.Align.START)
                c.append(b)
            self.out.append(c)
            return
        match = network.addr_query(self.w_addr.get_text())
        if match is None:
            self.w_addr.add_css_class("error")
            self.out.append(label(_("Wpisz adres IP, jego początek (np. 192.168.0) albo sieć (np. 10.0.0.0/8)."), "dim-label"))
            return
        self.w_addr.remove_css_class("error")
        pmatch = network.port_query(self.w_port.get_text())
        if pmatch is None:
            self.w_port.add_css_class("error")
            self.out.append(label(_("Wpisz port (1–65535), zakres (np. 27015:27030) albo listę po przecinku."), "dim-label"))
            return
        self.w_port.remove_css_class("error")
        shown = network.filter_log(self.entries, LOG_DIRS[self.w_dir.get_selected()],
                                   LOG_ACTIONS[self.w_act.get_selected()], match, pmatch)
        self._summary(shown)
        if self.conns is not None:
            self._connections(network.filter_log(self.conns, LOG_DIRS[self.w_dir.get_selected()],
                                                 LOG_ACTIONS[self.w_act.get_selected()], match, pmatch))
        self._list(shown)

    def _connections(self, conns):
        if conns is None:
            return
        grp = Adw.PreferencesGroup(title=_("Bieżące połączenia"),
                                   description=_("Otwarte teraz lub zamknięte przed chwilą, także te, których ufw nie zapisuje."))
        if not conns:
            grp.add(Adw.ActionRow(title=_("Brak połączeń.")))
        for c in conns[:LOG_ROWS]:
            arrow = "↓" if c["dir"] == "in" else "↑"
            row = Adw.ActionRow(title=GLib.markup_escape_text(
                f"{arrow} {c['remote']}  :{c['dpt']} {c['proto'].upper()}" + (f"  ×{c['count']}" if c["count"] > 1 else "")))
            row.set_subtitle(GLib.markup_escape_text(
                " · ".join(filter(None, (_(DIR_NAMES[c["dir"]]), c["app"])))))
            txt, kind = CONN_STATES[c["state"]]
            row.add_prefix(chip(_(txt), kind))
            grp.add(row)
        self.out.append(grp)

    def _summary(self, shown):
        s = network.log_summary(shown)
        c = card()
        row = Gtk.Box(spacing=8)
        row.append(chip(f"{s['total']} {_('wpisów')}", ""))
        row.append(chip(f"↓ {_('przychodzące')} {s['in']}", ""))
        row.append(chip(f"↑ {_('wychodzące')} {s['out']}", ""))
        row.append(chip(f"{_('zablokowane')} {s['block']}", "sec" if s["block"] else ""))
        row.append(chip(f"{_('przepuszczone')} {s['allow']}", "ok" if s["allow"] else ""))
        c.append(row)
        if s["addrs"]:
            c.append(label(_("Najczęstsze adresy (kliknij, aby filtrować)"), "dim-label caption"))
            fb = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=6, column_spacing=6, row_spacing=6,
                              homogeneous=False, halign=Gtk.Align.START)
            for addr, n in s["addrs"]:
                b = Gtk.Button(label=f"{addr}  ×{n}", halign=Gtk.Align.START)
                b.add_css_class("flat")
                b.connect("clicked", lambda *_a, a=addr: self.w_addr.set_text(a))
                fb.append(b)
            c.append(fb)
        if s["ports"]:
            c.append(label(_("Najczęstsze porty docelowe (kliknij, aby filtrować)"), "dim-label caption"))
            fp = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=6, column_spacing=6, row_spacing=6,
                             homogeneous=False, halign=Gtk.Align.START)
            for (p, pr), n in s["ports"]:
                b = Gtk.Button(label=f"{p}/{pr}  ×{n}", halign=Gtk.Align.START)
                b.add_css_class("flat")
                b.connect("clicked", lambda *_a, pp=p: self.w_port.set_text(str(pp)))
                fp.append(b)
            c.append(fp)
        self.out.append(c)

    def _list(self, shown):
        import time
        grp = Adw.PreferencesGroup(title=_("Wpisy"))
        if len(shown) > LOG_ROWS:
            grp.set_description(_("Najnowsze {n} z {total}.").format(n=LOG_ROWS, total=len(shown)))
        if self.via_helper:
            grp.set_header_suffix(label(_("odczyt jako administrator"), "dim-label caption", wrap=False))
        if not shown:
            grp.add(Adw.ActionRow(title=_("Brak wpisów w tym okresie.")))
        fmt = "%H:%M:%S" if network.LOG_PERIODS[self.period] < 1440 else "%d.%m %H:%M:%S"
        for e in reversed(shown[-LOG_ROWS:]):
            arrow = {"in": "↓", "out": "↑"}.get(e["dir"], "⇄")
            port = f":{e['dpt']}" if e["dpt"] is not None else ""
            proto = e["proto"].upper() if e["proto"] else ""
            row = Adw.ActionRow(title=GLib.markup_escape_text(
                f"{time.strftime(fmt, time.localtime(e['ts']))}   {arrow} {e['remote'] or '?'}  {port} {proto}".rstrip()))
            sub = f"{e['src']}{':' + str(e['spt']) if e['spt'] is not None else ''} → {e['dst']}{port}"
            if e["iface"]:
                sub += f" · {e['iface']}"
            row.set_subtitle(GLib.markup_escape_text(sub))
            row.set_subtitle_selectable(True)
            kind, txt = ("sec", _("Zablokowany")) if e["action"] == "block" else \
                ("ok", _("Przepuszczony")) if e["action"] == "allow" else ("warn", e["tag"])
            row.add_prefix(chip(txt, kind))
            grp.add(row)
        self.out.append(grp)

    # ------------------------------------------------------------ actions
    def _check_all(self):
        """All recent traffic at once: clear every filter, take the longest period and add the connections."""
        self.resetting = True
        for w in (self.w_dir, self.w_act):
            w.set_selected(0)
        for w in (self.w_addr, self.w_port):
            w.set_text("")
        self.w_period.set_selected(len(network.LOG_PERIODS) - 1)
        self.resetting = False
        self.conns = []
        self._load(helper=not _can_read_journal())

    def _period_changed(self, *_a):
        self.period = self.w_period.get_selected()
        if self.resetting:
            return
        if self.entries is not None or _can_read_journal():
            self._load(helper=self.via_helper)

    def _load(self, helper=None):
        helper = self.via_helper if helper is None else helper
        if not helper and not _can_read_journal():
            self._show()
            return
        minutes = network.LOG_PERIODS[self.period]
        self.seq += 1
        seq, with_conns = self.seq, self.conns is not None

        def work():
            conns = network.connections() if with_conns else None
            return conns, read_log()

        def read_log():
            if helper:
                return helperclient.run("fw-logs", str(minutes), preview=False, timeout=120)
            from ..sysrun import run
            rc, out, err = run(network.log_command(minutes), timeout=60)
            # journalctl answers 1 when -g finds nothing
            return (rc in (0, 1), out if rc in (0, 1) else err)

        def done(res, err):
            if seq != self.seq:
                return
            conns, (ok, out) = res if res else (None, (False, str(err)))
            if with_conns:
                self.conns = conns
            if not ok:
                self.win.toast(Adw.Toast(title=_("Nie udało się wczytać logów") + (": " + out[:120] if out else "")))
                self._show()
                return
            self.via_helper = helper
            self.entries = network.parse_fw_log(out)
            self._level_card()
            self._show()
        in_background(work, done)

    def _set_medium(self):
        confirm(self.win, _("Zmienić poziom logowania?"),
                ["ufw logging medium", _("Zapisywane będą zablokowane pakiety i nowe przepuszczone połączenia."),
                 _("Wrócić można tym samym poleceniem z poziomem low.")],
                _("Zastosuj"), lambda _b: Operator(self.win).run(
                    _("Poziom logowania zapory"), [helper_step("ufw logging medium", "fw-logging", "medium")],
                    "firewall", _("Zapora: logowanie medium"), after=self._after_level))

    def _after_level(self):
        self._level_card()
        self._load()
