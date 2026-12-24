"""Unit tests for the parts that decide what may be changed (safety, parsers, classification)."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from lscc import autostart, background, cleanup, hw, logarchive, metrics, network, procs, programs, safety, updates  # noqa: E402


class Safety(unittest.TestCase):
    def test_protected(self):
        for p in ("ubuntu-desktop", "gnome-shell", "sudo", "linux-generic", "grub-efi-amd64", "systemd-resolved",
                  "python3.13", "timevault", "linux-system-care-check"):
            self.assertTrue(safety.is_protected_pkg(p), p)
        for p in ("gimp", "vlc", "audacity"):
            self.assertFalse(safety.is_protected_pkg(p), p)

    def test_kernels_keep_running_and_newest_other(self):
        inst = ["7.3.0-8-generic", "7.3.0-9-generic", "7.3.0-10-generic", "7.2.0-5-generic"]
        self.assertEqual(safety.removable_kernels(inst, "7.3.0-10-generic"), ["7.2.0-5-generic", "7.3.0-8-generic"])
        # running an older kernel: the newest (10) is kept as the "other", 9 goes
        self.assertEqual(safety.removable_kernels(inst, "7.3.0-8-generic"), ["7.2.0-5-generic", "7.3.0-9-generic"])
        self.assertEqual(safety.removable_kernels(inst, "9.9.9-1-generic"), [])
        self.assertEqual(safety.removable_kernels(["7.3.0-10-generic", "7.3.0-9-generic"], "7.3.0-10-generic"), [])

    def test_apt_simulation(self):
        sim = safety.parse_apt_sim_removed("Remv gimp [3.0]\nRemv gimp-data [3.0]\nInst x\n")
        self.assertEqual(sim, ["gimp", "gimp-data"])
        self.assertEqual(safety.check_apt_simulation(["gimp"], sim), (True, "", ["gimp-data"]))
        ok, reason, bad = safety.check_apt_simulation(["foo"], ["foo", "ubuntu-desktop"])
        self.assertFalse(ok)
        self.assertEqual(bad, ["ubuntu-desktop"])

    def test_validators(self):
        self.assertTrue(safety.valid_pkg("libreoffice-calc"))
        self.assertFalse(safety.valid_pkg("rm -rf /"))
        self.assertFalse(safety.valid_pkg("--purge"))
        self.assertTrue(safety.valid_flatpak("org.gimp.GIMP"))
        self.assertFalse(safety.valid_flatpak("../../etc"))


class Parsers(unittest.TestCase):
    def test_apt(self):
        u = updates.parse_apt("Listing...\nfirefox/questing-security 140.1 amd64 [upgradable from: 140.0]\n"
                              "gimp/questing-updates 3.0.4 amd64 [upgradable from: 3.0.2]")
        self.assertEqual([(x.name, x.security) for x in u], [("firefox", True), ("gimp", False)])

    def test_snap_disabled(self):
        t = "Name Version Rev Tracking Publisher Notes\ncore22 2024 1908 latest/stable canonical✓ base,disabled\n" \
            "core22 2024 2045 latest/stable canonical✓ base\n"
        self.assertEqual(cleanup.parse_snap_disabled(t), [("core22", "1908")])

    def test_kernels(self):
        t = "linux-image-7.3.0-9-generic install ok installed 15000\nlinux-image-generic install ok installed 10\n"
        self.assertEqual(cleanup.parse_kernels(t), {"7.3.0-9-generic": 15000 * 1024})

    def test_mounts_and_du(self):
        m = hw.parse_mounts("/dev/nvme0n1p5 / ext4 rw 0 0\n/dev/loop1 /snap/core22/1 squashfs ro 0 0\n"
                            "tmpfs /run tmpfs rw 0 0\n/dev/sda1 /media/x\\040y exfat rw 0 0\n")
        self.assertEqual(m, [("/dev/nvme0n1p5", "/", "ext4"), ("/dev/sda1", "/media/x y", "exfat")])
        self.assertEqual(hw.parse_du("10\t/h/a\n30\t/h/b\n40\t/h\n", "/h"), [("/h/b", 30), ("/h/a", 10)])

    def test_charge_types(self):
        self.assertEqual(hw.parse_charge_types("[Fast] Standard Long_Life"), ("Fast", ["Fast", "Standard", "Long_Life"]))
        self.assertEqual(hw.parse_charge_types(None), (None, []))


class DocPortal(unittest.TestCase):
    def test_broken_only_when_running_without_mount(self):
        self.assertTrue(cleanup.doc_portal_broken(1000, active=True, mounted=False))
        self.assertFalse(cleanup.doc_portal_broken(1000, active=True, mounted=True))
        self.assertFalse(cleanup.doc_portal_broken(1000, active=False, mounted=False))


class Programs(unittest.TestCase):
    def test_webapp(self):
        self.assertEqual(programs.classify_webapp("chrome-abc-Default.desktop",
                                                  {"Exec": "/opt/google/chrome/google-chrome --app-id=abc"}),
                         (True, "Chrome"))
        self.assertEqual(programs.classify_webapp("org.gnome.Epiphany.WebApp_x.desktop", {}), (True, "GNOME Web"))
        self.assertEqual(programs.classify_webapp("gimp.desktop", {"Exec": "gimp %U"}), (False, ""))

    def test_remove_webapp_refuses_outside_user_dir(self):
        with self.assertRaises(ValueError):
            programs.remove_webapp("/usr/share/applications/firefox.desktop")


class Autostart(unittest.TestCase):
    def test_toggle_writes_user_copy_only(self):
        with tempfile.TemporaryDirectory() as d:
            sysd, usr = os.path.join(d, "sys"), os.path.join(d, "usr")
            os.makedirs(sysd)
            with open(os.path.join(sysd, "a.desktop"), "w") as f:
                f.write("[Desktop Entry]\nType=Application\nName=A\nExec=a\n")
            e = autostart.entries("en", [sysd], usr)[0]
            self.assertTrue(e["enabled"])
            autostart.set_enabled(e, False, usr)
            e = autostart.entries("en", [sysd], usr)[0]
            self.assertFalse(e["enabled"])
            with open(os.path.join(sysd, "a.desktop")) as f:
                self.assertNotIn("enabled", f.read())          # system file untouched
            autostart.set_enabled(e, True, usr)                  # back on: our override is removed
            self.assertFalse(os.path.exists(os.path.join(usr, "a.desktop")))
            self.assertTrue(autostart.entries("en", [sysd], usr)[0]["enabled"])

    def test_rejects_paths(self):
        with self.assertRaises(ValueError):
            autostart.set_enabled({"file": "../x.desktop"}, False, "/tmp/nowhere")


class LogArchive(unittest.TestCase):
    def test_older_than(self):
        with tempfile.TemporaryDirectory() as d:
            for name, age in (("journal-until-2026-01-01.txt.xz", 40), ("journal-until-2026-10-01.txt.xz", 5),
                              ("other.txt", 400)):
                p = os.path.join(d, name)
                open(p, "w").close()
                t = 1_800_000_000 - age * 86400
                os.utime(p, (t, t))
            old = logarchive.older_than(30, d, now=1_800_000_000)
            self.assertEqual([os.path.basename(p) for p, _m, _s in old], ["journal-until-2026-01-01.txt.xz"])


class Metrics(unittest.TestCase):
    def test_hourly_and_daily(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "m.jsonl")
            t = 1_800_000_000
            self.assertTrue(metrics.record(90, 25, 3, 0, path=p, now=t))
            self.assertFalse(metrics.record(80, 25, 3, 0, path=p, now=t + 600))       # < 1 h: skipped
            self.assertTrue(metrics.record(80, 26, 4, 0, path=p, now=t + 4000))
            self.assertTrue(metrics.record(70, 27, 5, 0, path=p, now=t + 2 * 86400))
            pts = metrics.load(30, path=p, now=t + 2 * 86400)
            self.assertEqual(len(pts), 3)
            self.assertEqual([x["score"] for x in metrics.daily(pts)], [80, 70])

    def test_cpu_percent(self):
        self.assertEqual(hw.cpu_percent((50, 100), (100, 200)), 50.0)
        self.assertIsNone(hw.cpu_percent(None, (1, 2)))


class Procs(unittest.TestCase):
    def test_parsers(self):
        net = "Inter-|\n face |\n    lo: 100 1 0 0 0 0 0 0 100 1 0 0 0 0 0 0\n wlp2s0: 5000 9 0 0 0 0 0 0 700 3 0 0 0 0 0 0\n" \
              " docker0: 10 1 0 0 0 0 0 0 10 1 0 0 0 0 0 0\n"
        self.assertEqual(procs.parse_net(net), (5000, 700))
        st = "1234 (Web Content (x)) S 1 2 3 4 5 6 7 8 9 10 150 50 0 0 20 0 1 0 9999 0 0"
        self.assertEqual(procs.parse_proc_stat(st), ("S", 200, 9999))
        cpus = procs.read_cpus("cpu  10 0 10 80 0 0 0 0 0 0\ncpu0 5 0 5 40 0 0 0 0 0 0\nintr 1\n")
        self.assertEqual(cpus["cpu"], (20, 100))
        self.assertEqual(procs.human_rate(1500), "1.5 KB/s")


class I18n(unittest.TestCase):
    def test_no_module_shadows_translate(self):
        """A local variable named _ (e.g. `rc, out, _ = run(...)`) hides the _() translation function and
        breaks the texts of that function (0.4.2 regression in Cleanup)."""
        import ast
        import glob
        root = os.path.join(os.path.dirname(__file__), "..", "src", "lscc")
        bad = []
        for f in glob.glob(os.path.join(root, "**", "*.py"), recursive=True):
            for n in ast.walk(ast.parse(open(f, encoding="utf-8").read())):
                if isinstance(n, ast.Name) and n.id == "_" and isinstance(n.ctx, ast.Store):
                    bad.append(f"{os.path.basename(f)}:{n.lineno}")
        self.assertEqual(bad, [])

    def test_every_text_has_english(self):
        import ast
        import glob
        from lscc.i18n_en import EN
        root = os.path.join(os.path.dirname(__file__), "..", "src", "lscc")
        missing = set()
        for f in glob.glob(os.path.join(root, "**", "*.py"), recursive=True):
            for n in ast.walk(ast.parse(open(f, encoding="utf-8").read())):
                if (isinstance(n, ast.Call) and getattr(n.func, "id", None) == "_" and n.args
                        and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str)):
                    if n.args[0].value not in EN:
                        missing.add(n.args[0].value)
        self.assertEqual(sorted(missing), [])


UFW = """Status: active
Logging: on (low)
Default: deny (incoming), allow (outgoing), disabled (routed)
New profiles: skip

Status: active

     To                         Action      From
     --                         ------      ----
[ 1] 22/tcp                     ALLOW IN    192.168.1.0/24             # SSH LAN
[ 2] 443/tcp                    ALLOW IN    Anywhere
[ 3] 22/tcp                     ALLOW IN    192.168.1.0/24
[ 4] 22/tcp                     DENY IN     192.168.1.7
[ 5] 3306/tcp                   ALLOW IN    Anywhere
[ 6] 27015:27030/udp            ALLOW IN    10.0.0.0/8
[ 7] OpenSSH                    ALLOW IN    Anywhere
[ 8] 443/tcp (v6)               ALLOW IN    Anywhere (v6)
[ 9] 53                         ALLOW OUT   Anywhere                   (out)
OK
"""


class Network(unittest.TestCase):
    def test_parse_status(self):
        st = network.parse_ufw_status(UFW)
        self.assertTrue(st["active"])
        self.assertEqual(st["defaults"], {"incoming": "deny", "outgoing": "allow", "routed": "disabled"})
        r = st["rules"]
        self.assertEqual(len(r), 9)
        self.assertEqual((r[0]["ports"], r[0]["proto"], r[0]["src"], r[0]["comment"]), ([(22, 22)], "tcp", "192.168.1.0/24", "SSH LAN"))
        self.assertEqual(r[5]["ports"], [(27015, 27030)])
        self.assertEqual(r[6]["app"], "OpenSSH")
        self.assertTrue(r[7]["v6"])
        self.assertEqual((r[8]["dir"], r[8]["proto"]), ("out", "any"))

    def test_issues(self):
        found = {(k, r["num"]) for k, r, _o in network.issues(network.parse_ufw_status(UFW)["rules"])}
        self.assertIn(("duplicate", 3), found)
        self.assertIn(("shadowed", 4), found)          # 1 already allows the whole LAN, so the deny never fires
        self.assertIn(("risky", 5), found)
        self.assertNotIn(("risky", 2), found)
        self.assertNotIn(("shadowed", 8), found)       # IPv6 copy of 2 is not a duplicate

    def test_simulate(self):
        st = network.parse_ufw_status(UFW)
        r, act = network.simulate(st["rules"], st["defaults"], "192.168.1.7", 22)
        self.assertEqual((r["num"], act), (1, "allow"))
        r, act = network.simulate(st["rules"], st["defaults"], "8.8.8.8", 22)
        self.assertEqual((r, act), (None, "deny"))
        r, act = network.simulate(st["rules"], st["defaults"], "10.1.2.3", 27020, "udp")
        self.assertEqual(r["num"], 6)
        r, act = network.simulate(st["rules"], st["defaults"], "1.1.1.1", 53, "udp", "out")
        self.assertEqual((r["num"], act), (9, "allow"))

    def test_rule_args(self):
        self.assertEqual(network.rule_args("allow", "in", "tcp", "22", "192.168.1.0/24", "SSH"),
                         ["allow", "in", "proto", "tcp", "from", "192.168.1.0/24", "to", "any", "port", "22", "comment", "SSH"])
        self.assertEqual(network.rule_args("deny", "out", "udp", "100-200", ""),
                         ["deny", "out", "proto", "udp", "from", "any", "to", "any", "port", "100:200"])
        for bad in (("open", "in", "tcp", "22", ""), ("allow", "in", "tcp", "70000", ""), ("allow", "in", "any", "1:5", ""),
                    ("allow", "in", "tcp", "22", "1.2.3.4; rm -rf /"), ("allow", "in", "tcp", "22", "", "x'; reboot")):
            with self.assertRaises(ValueError):
                network.rule_args(*bad)

    def test_routes_and_wifi(self):
        rs = network.parse_routes([{"dst": "default", "gateway": "192.168.0.1", "dev": "wlo1", "metric": 600},
                                   {"dst": "default", "gateway": "192.168.0.1", "dev": "enp2s0", "metric": 100, "flags": ["linkdown"]},
                                   {"dst": "192.168.0.0/24", "dev": "wlo1", "protocol": "kernel"}])
        self.assertEqual([r["used"] for r in rs], [True, False, False])
        nets = network.parse_wifi_list("*:Home:57:6:2437 MHz:130 Mb/s:WPA2:5C\\:7B\\:5C\\:23\\:AC\\:01\n"
                                       " :A:80:6:2437 MHz:130 Mb/s:WPA2:11\\:22\\:33\\:44\\:55\\:66\n"
                                       " :B:70:5:2432 MHz:130 Mb/s::22\\:22\\:33\\:44\\:55\\:66\n"
                                       " :C:30:11:2462 MHz:130 Mb/s:WPA2:33\\:22\\:33\\:44\\:55\\:66\n")
        self.assertEqual(nets[0]["ssid"], "Home")
        self.assertEqual(nets[0]["bssid"], "5C:7B:5C:23:AC:01")
        self.assertEqual(network.channel_hint(nets), (6, 2, 1))
        link = network.parse_iw_link("Connected to 5c:7b (on wlo1)\n\tSSID: Home\n\tfreq: 5180.0\n\tsignal: -65 dBm\n"
                                     "\trx bitrate: 576.4 MBit/s 80MHz HE-MCS 5\n\ttx bitrate: 288.2 MBit/s 80MHz\n")
        self.assertEqual((link["dbm"], link["freq"], link["rx"], link["width"]), (-65, 5180, "576.4", "80"))
        self.assertEqual(network.signal_quality(-65)[1], "good")
        self.assertEqual(network.band(5180), "5 GHz")


FWLOG = """1797114767.711478 host kernel: [UFW BLOCK] IN=wlo1 OUT= MAC=01:00 SRC=192.168.0.97 DST=192.168.0.248 LEN=527 PROTO=UDP SPT=37885 DPT=38203 LEN=507
1797114700.000000 host kernel: [UFW ALLOW] IN= OUT=wlo1 SRC=192.168.0.248 DST=140.82.121.4 LEN=60 PROTO=TCP SPT=51000 DPT=443 WINDOW=64240 SYN
1797114701.000000 host kernel: [UFW AUDIT] IN= OUT=wlo1 SRC=192.168.0.248 DST=140.82.121.4 LEN=60 PROTO=TCP SPT=51000 DPT=443
1797114702.000000 host kernel: [UFW BLOCK] IN=wlo1 OUT= SRC=192.168.10.5 DST=224.0.0.1 LEN=36 PROTO=2
"""


class FirewallLog(unittest.TestCase):
    def test_parse(self):
        L = network.parse_fw_log(FWLOG)
        self.assertEqual(len(L), 3)                       # AUDIT skipped
        self.assertEqual([e["ts"] for e in L], sorted(e["ts"] for e in L))
        out = L[0]
        self.assertEqual((out["dir"], out["action"], out["remote"], out["dpt"], out["proto"]),
                         ("out", "allow", "140.82.121.4", 443, "tcp"))
        self.assertEqual(L[-1]["dir"], "in")
        self.assertIsNone(L[1]["dpt"])
        self.assertEqual(L[1]["proto"], "2")

    def test_addr_query(self):
        q = network.addr_query
        self.assertTrue(q("192.168.0")("192.168.0.97"))
        self.assertTrue(q("192.168.0.")("192.168.0.97"))
        self.assertFalse(q("192.168.1")("192.168.10.5"))
        self.assertTrue(q("192.168.10.5")("192.168.10.5"))
        self.assertFalse(q("192.168.10.5")("192.168.10.50"))
        self.assertTrue(q("192.168.0.0/16")("192.168.10.5"))
        self.assertTrue(q("fe80:")("fe80:0000::1"))
        self.assertTrue(q("")("1.2.3.4"))
        for bad in ("abc", "300.1", "1.2.3.4.5", "10.0.0.0/99"):
            self.assertIsNone(q(bad), bad)

    def test_filter_and_summary(self):
        L = network.parse_fw_log(FWLOG)
        self.assertEqual(len(network.filter_log(L, "in")), 2)
        self.assertEqual(len(network.filter_log(L, action="allow")), 1)
        self.assertEqual(len(network.filter_log(L, match=network.addr_query("192.168.0"))), 2)
        s = network.log_summary(L)
        self.assertEqual((s["total"], s["in"], s["out"], s["block"], s["allow"]), (3, 2, 1, 2, 1))

    def test_port_query(self):
        q = network.port_query
        self.assertTrue(q("443")(443))
        self.assertFalse(q("443")(None))
        self.assertTrue(q("27015:27030")(27020))
        self.assertTrue(q("22, 80,443")(80))
        self.assertFalse(q("22,80")(81))
        for bad in ("abc", "0", "70000", "22,,80"):
            self.assertIsNone(q(bad), bad)
        L = network.parse_fw_log(FWLOG)
        self.assertEqual(len(network.filter_log(L, port=q("443"))), 1)
        self.assertEqual(len(network.filter_log(L, port=q("37885"))), 1)   # source port

    def test_log_command(self):
        self.assertIn("--since=-30min", network.log_command(30))
        with self.assertRaises(ValueError):
            network.log_command(7)

    def test_connections(self):
        out = '''tcp LISTEN 0 128 0.0.0.0:22 0.0.0.0:*
udp UNCONN 0 0 0.0.0.0:5353 0.0.0.0:* users:(("x",pid=1,fd=1))
tcp ESTAB 0 0 192.168.0.5:40001 9.9.9.9:443 users:(("firefox",pid=2,fd=3))
tcp ESTAB 0 0 192.168.0.5:40002 9.9.9.9:443 users:(("firefox",pid=2,fd=4))
tcp ESTAB 0 0 [::ffff:192.168.0.5]:22 [::ffff:192.168.0.9]:50000
tcp ESTAB 0 0 127.0.0.1:631 127.0.0.1:50001
tcp SYN-SENT 0 1 192.168.0.5:40003 8.8.4.4:25 users:(("nc",pid=3,fd=3))
udp ESTAB 0 0 [fe80::1]%wlo1:546 [fe80::2]:547
tcp TIME-WAIT 0 0 192.168.0.5:40004 1.1.1.1:443
'''
        cs = network.parse_connections(out)
        self.assertEqual(len(cs), 5)
        web = next(c for c in cs if c["remote"] == "9.9.9.9")
        self.assertEqual((web["dir"], web["dpt"], web["app"], web["count"], web["state"]), ("out", 443, "firefox", 2, "active"))
        ssh = next(c for c in cs if c["remote"] == "192.168.0.9")
        self.assertEqual((ssh["dir"], ssh["dpt"], ssh["app"]), ("in", 22, ""))
        self.assertEqual(cs[-1]["state"], "closing")
        self.assertEqual(len(network.filter_log(cs, action="allow")), 4)      # the one being opened may be blocked
        self.assertEqual(network.filter_log(cs, action="block"), [])
        self.assertEqual(network.filter_log(cs, match=network.addr_query("192.168.0"), port=network.port_query("22")), [ssh])


class Background(unittest.TestCase):
    def test_findings_and_snooze(self):
        u = updates.Update("openssl", "1", "2", "apt", security=True)
        fs = background.findings([u], [], (90, 100), True, 10, True, [], None)
        tags = [f[0] for f in fs]
        self.assertEqual(tags, ["security", "backup"])
        self.assertEqual(fs[0][3][0][0], "open:updates")
        st = {"security": {"key": "openssl", "until": 100}}
        self.assertFalse(background.should_notify(st, "security", "openssl", 50))
        self.assertTrue(background.should_notify(st, "security", "openssl", 150))
        self.assertTrue(background.should_notify(st, "security", "openssl,curl", 50))   # something new
        self.assertEqual(background.findings([], [], (10, 100), False, None, False, [], None), [])


    def test_stored_texts_follow_language(self):
        from lscc import i18n
        old = i18n.LANG
        try:
            i18n.LANG = "en"
            self.assertEqual(i18n.stored("Aktualizacje: 2"), "Updates: 2")
            self.assertEqual(i18n.stored("Sprzątanie · 6.4 GB"), "Cleanup · 6.4 GB")
            self.assertEqual(i18n.stored("Odinstalowano: A, B"), "Uninstalled: A, B")
            self.assertEqual(i18n.stored("something else: x"), "something else: x")
            i18n.LANG = "pl"
            self.assertEqual(i18n.stored("Updates: 2"), "Aktualizacje: 2")
        finally:
            i18n.LANG = old

if __name__ == "__main__":
    unittest.main()
