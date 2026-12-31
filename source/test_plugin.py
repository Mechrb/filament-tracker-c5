import json, os, pathlib, sqlite3, tempfile, time, unittest
from fake_orca import load, send
from test_engine import GPM, reading

GOOD = {"host": "192.168.7.7", "serial": "SN-TEST-1", "check_code": "code-test-1"}


class Plugin(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = pathlib.Path(self.tmp.name)
        self.now = {"model": "Creator 5 Pro", **reading()}
        self.files = []
        self.pages = []

    def tearDown(self):
        for p in self.pages:
            s = p.service
            p.on_unload()
            if s:
                s.thread.join(3); s.tracker.db.close()
        self.tmp.cleanup()

    def open(self, tag="a"):
        h = load(self.dir, tag)
        h.module.POLL_SECONDS = 0.03
        test = self
        def ask(printer, what, timeout=10):
            if printer.c["check_code"] != GOOD["check_code"]:
                raise h.module.Offline("The printer refused the connection.")
            return {"detail": dict(test.now), "gcodeListDetail": test.files}
        h.module.Printer.ask = ask
        page = h.registered[0]()
        self.pages.append(page)
        return h, page

    def until(self, check):
        end = time.time() + 4
        while time.time() < end:
            if check(): return
            time.sleep(.02)
        self.fail("timed out")

    def test_first_start_connect_and_track_a_print(self):
        h, p = self.open()
        self.assertTrue(h.permissions["threading"])
        s = send(h, p, "state")["state"]
        self.assertFalse(s["setup"]["ready"])
        for bad in ({}, {**GOOD, "host": "8.8.8.8"}, {**GOOD, "host": "127.0.0.1"}, {**GOOD, "serial": ""},
                    {**GOOD, "check_code": "wrong"}):
            self.assertIn("error", send(h, p, "connect", **bad))
        self.assertFalse((self.dir / "orca_plugin_data/filament-tracker/settings.json").exists())
        r = send(h, p, "connect", **GOOD)
        self.assertNotIn(GOOD["check_code"], json.dumps(r))
        self.assertNotIn(GOOD["serial"], json.dumps(r))
        self.assertNotIn("error", send(h, p, "connect", host=GOOD["host"], serial="", check_code=""))
        self.until(lambda: len(send(h, p, "state")["state"]["slots"]) == 4)
        self.assertEqual(len(h.notes), 4)
        self.assertEqual(send(h, p, "roll/new", slot=1, left="500")["number"], 1)
        self.files = [{"gcodeFileName": "x", "gcodeToolDatas": [{"toolId": 0, "slotId": 1, "filamentWeight": 20.0}]}]
        p.service.printer.files_at = 0
        self.now.update(reading("printing", file="x"))
        self.until(lambda: send(h, p, "state")["state"]["jobs"])
        self.now.update(reading("completed", meter=107, file="x", progress=1, secs=99))
        self.until(lambda: send(h, p, "state")["state"]["jobs"][0]["state"] == "done")
        self.assertAlmostEqual(send(h, p, "state")["state"]["rolls"][0]["left"], 480, places=1)

    def test_file_sent_right_after_a_list_refresh_still_gets_its_weight(self):
        h, p = self.open()
        s = p.service
        s.stop(); s.thread.join(3)
        send(h, p, "connect", **GOOD)
        s.step()                                              # the list is fresh and does not hold "x"
        self.files = [{"gcodeFileName": "x", "gcodeToolDatas": [{"toolId": 0, "slotId": 1, "filamentWeight": 20.0}]}]
        self.now.update(reading("printing", file="x"))
        s.step()
        self.assertEqual(s.state()["jobs"][0]["plan"], {"1": 20.0})

    def test_a_total_repeated_for_every_color_is_not_taken_twice(self):
        h, p = self.open()
        send(h, p, "connect", **GOOD)
        def tools(*w): return [{"toolId": s - 1, "slotId": s, "filamentWeight": g} for s, g in w]
        self.files = [
            {"gcodeFileName": "real", "totalFilamentWeight": 1.86, "gcodeToolDatas": tools((2, 1.86), (4, 1.86))},
            {"gcodeFileName": "exact", "totalFilamentWeight": 40.0, "gcodeToolDatas": tools((1, 30.0), (2, 10.0))},
            {"gcodeFileName": "one", "totalFilamentWeight": 5.0, "gcodeToolDatas": tools((3, 5.0))}]
        p.service.printer.refresh_files()
        real, exact, one = p.service.printer.files
        self.assertAlmostEqual(sum(real["plan"].values()), 1.86)
        self.assertEqual([real["shared"], exact["shared"], one["shared"]], [True, False, False])
        self.assertEqual((exact["plan"], one["plan"]), ({1: 30, 2: 10}, {3: 5}))

    def test_other_model_is_refused(self):
        h, p = self.open()
        self.now["model"] = "Adventurer 5M"
        self.assertIn("Adventurer 5M", send(h, p, "connect", **GOOD)["error"])

    def test_two_windows_count_once_and_data_survives_a_restart(self):
        h1, p1 = self.open("a"); send(h1, p1, "connect", **GOOD)
        self.until(lambda: send(h1, p1, "state")["state"]["slots"])
        send(h1, p1, "roll/new", slot=1, left="500")
        first = p1.service
        h2, p2 = self.open("b")
        self.until(lambda: not first.thread.is_alive())       # same program: newest takes over
        other = h2.module.Service(first.home)                 # another program with the same data
        now = time.time()
        self.until(lambda: p2.service.leading(time.time()))
        self.assertFalse(other.leading(now))
        self.assertFalse(other.leading(now - 3))              # it had to wait for the other window
        self.assertTrue(other.leading(now + 60))
        other.tracker.db.close()
        self.assertEqual(send(h2, p2, "state")["state"]["rolls"][0]["left"], 500)

    def test_neighbour_connection_and_saved_code_is_kept(self):
        d = self.dir / "orca_plugin_data/flashforge-c5"; d.mkdir(parents=True)
        (d / "settings.json").write_text(json.dumps({**GOOD, "port": 8898}))
        h, p = self.open()
        self.assertTrue(send(h, p, "state")["state"]["setup"]["neighbour"])
        self.assertTrue(send(h, p, "connect/neighbour")["state"]["setup"]["ready"])
        self.assertNotIn("error", send(h, p, "connect", host=GOOD["host"], serial=GOOD["serial"], check_code=""))
        self.assertIn("error", send(h, p, "connect", host=GOOD["host"], serial="OTHER", check_code=""))

    def test_bring_in_rolls_from_the_desktop_app(self):
        h, p = self.open()
        old = str(self.dir / "old.db")
        t = h.module.Tracker(old)
        t.observe(reading(), now=1000); t.new_roll({"brand": "Hobby Lobby", "left": 930}, slot=1); t.db.close()
        h.module.Service.desktop_version = staticmethod(lambda: old)
        self.assertTrue(send(h, p, "state")["state"]["setup"]["desktop"])
        s = send(h, p, "import")["state"]
        self.assertEqual((s["rolls"][0]["left"], s["rolls"][0]["slot"]), (930, 1))
        self.assertIn("error", send(h, p, "import"))
        self.assertEqual(send(h, p, "roll/new")["number"], 2)

    def test_speed_temperatures_reach_the_page_and_the_spreadsheet(self):
        import csv
        from unittest import mock
        from test_engine import LABEL
        h, p = self.open()
        send(h, p, "roll/new", **LABEL)
        send(h, p, "roll/new", material="PLA", sample=True)
        r = send(h, p, "state")["state"]["rolls"]
        self.assertEqual(r[0]["temps"][0], [50, 100, 230, 240])
        with mock.patch.object(h.module.os.path, "expanduser", lambda _: str(self.dir)):
            self.assertIn("saved", send(h, p, "csv"))
        made, = self.dir.glob("Filament rolls*.csv")
        with open(made, encoding="utf-8-sig", newline="") as f:
            red, plain = csv.DictReader(f)
        self.assertEqual(red["Nozzle C by speed"],
                         "230-240 at 50-100 mm/s; 240-255 at 100-300 mm/s; 255-270 at 300-600 mm/s")
        self.assertEqual((red["Bed C"], red["Bed max C"], red["Spool limit C"]), ("70.0", "80.0", "70.0"))
        self.assertEqual((red["Roll"], plain["Roll"]), ("1", "S1"))
        self.assertEqual((plain["Nozzle C by speed"], plain["Spool limit C"]), ("", ""))

    def test_deleting_every_roll_does_not_invite_an_import_over_the_history(self):
        h, p = self.open()
        h.module.Service.desktop_version = staticmethod(lambda: __file__)
        self.assertTrue(send(h, p, "state")["state"]["setup"]["desktop"])
        send(h, p, "roll/new")
        s = send(h, p, "roll/delete", roll=1)["state"]
        self.assertEqual((s["rolls"], s["next"], s["setup"]["desktop"]), ([], 1, False))
        self.assertIn("already", send(h, p, "import")["error"])
        self.assertIn("error", send(h, p, "roll/delete", roll=1))

    def test_the_material_list_has_no_repeats_and_covers_the_usual_types(self):
        import re
        block = re.search(r"const MATERIALS=\{(.*?)\};", (pathlib.Path(__file__).parent / "page.html").read_text("utf-8"), re.S)[1]
        names = [n.strip() for group in re.findall(r':"([^"]+)"', block) for n in group.split(",")]
        self.assertEqual(len(names), len(set(names)))
        self.assertLessEqual({"PLA", "PLA+", "PETG", "PETG Matte", "ABS", "ASA", "TPU", "PA6-CF", "PC", "PCTG", "PVA", "PEEK"}, set(names))

    def test_nonsense_messages_do_not_break_it(self):
        h, p = self.open()
        for m in (None, [], {}, {"do": 5}, {"do": "nope"}, {"do": "roll/new", "body": "x"},
                  {"do": "use/move", "body": {"use": {}, "roll": 1}}, {"do": "slot/ask", "body": {"slot": 10**30}}):
            p.on_message(m)

    def test_the_shared_file_holds_nothing_private(self):
        from fake_orca import BUILT
        text = BUILT.read_text("utf-8")
        cfg = pathlib.Path.home() / ".config/creator5/config.json"
        if cfg.exists():
            c = json.loads(cfg.read_text("utf-8"))
            for k in ("host", "serial", "check_code"):
                self.assertFalse(c.get(k) and c[k] in text, k)
        for word in (os.path.basename(pathlib.Path.home()) + "\\", "@gmail"):
            self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()
