import unittest
import os, sqlite3, tempfile
from engine import Problem, Shared, Tracker, grams_per_meter, name

GPM = grams_per_meter("PLA")


def reading(status="ready", meter=100.0, file="", progress=0, secs=0, off=(), colors=None, active=1):
    colors = {1: "#111111", 2: "#222222", 3: "#333333", 4: "#444444", **(colors or {})}
    return {"status": status, "cumulativeFilament": meter, "printFileName": file,
            "printProgress": progress, "printDuration": secs,
            "nozzleTargetTemps": [210 if i == active else 0 for i in range(1, 5)],
            "matlStationInfo": {"currentSlot": active if status == "printing" else 0, "slotInfos": [
                {"slotId": i, "hasFilament": i not in off, "materialName": "PLA",
                 "materialColor": colors[i]} for i in range(1, 5)]}}


class Base(unittest.TestCase):
    def setUp(self):
        self.t = Tracker(":memory:")
        self.addCleanup(self.t.db.close)
        self.now = 1000.0
        self.plans = {}

    def see(self, dt=5, **kw):
        self.now += dt
        self.t.observe(reading(**kw), lambda n: self.plans.get(n, {}), self.now)

    def slot(self, n):
        return self.t.one("SELECT * FROM slots WHERE slot=?", n)

    def load(self, *slots):
        self.see()
        return [self.t.new_roll({"left": 500}, slot=s) for s in slots]


class Rolls(Base):
    def test_numbers_are_never_reused_and_hold_details(self):
        a = self.t.new_roll({"brand": "Flashforge", "material": "PETG", "price": 20})
        b = self.t.new_roll({})
        self.assertEqual((a, b), (1, 2))
        self.assertEqual(self.t.roll("#1")["brand"], "Flashforge")
        self.assertEqual(self.t.left(1), 1000)

    def test_unknown_number(self):
        for bad in ("9", "abc", "", None, "-1", "9" * 30):
            with self.assertRaises(Problem):
                self.t.roll(bad)

    def test_weighing_subtracts_the_empty_spool(self):
        n = self.t.new_roll({"spool_g": 170})
        self.t.set_left(n, 670, on_scale=True)
        self.assertAlmostEqual(self.t.left(n), 500)

    def test_bad_input_changes_nothing(self):
        for bad in ({"full_g": "x"}, {"left": -5}, {"hex": "red"}, {"left": "nan"}):
            with self.assertRaises(Problem):
                self.t.new_roll(bad)
        self.assertEqual(self.t.view()["rolls"], [])


class Samples(Base):
    def test_samples_have_their_own_numbers(self):
        self.assertEqual(self.t.new_roll({}), 1)
        a = self.t.new_roll({"sample": True, "color": "Magenta"})
        b = self.t.new_roll({"sample": True, "full_g": "8"})
        self.assertEqual([name(a), name(b)], ["Sample S1", "Sample S2"])
        self.assertEqual(self.t.new_roll({}), 2)
        self.assertEqual([r["number"] for r in self.t.view()["rolls"]], [1, 2, a, b])
        self.assertEqual((self.t.left(a), self.t.left(b), self.t.view()["rolls"][2]["low"]), (10, 8, False))
        self.assertEqual((self.t.view()["next"], self.t.view()["next_sample"] - b), (3, 1))
        for text in ("S1", "s1", " #s1 "):
            self.assertEqual(self.t.roll(text)["color"], "Magenta")
        for bad in ("S9", "S", "S-1", "S0", "SS1", "S" + "9" * 30):
            with self.assertRaises(Problem, msg=bad):
                self.t.roll(bad)

    def test_a_sample_is_tracked_like_a_roll(self):
        self.see()
        n = self.t.new_roll({"sample": True}, slot=2)
        self.plans["x"] = {2: 30}
        self.see(status="printing", file="x", active=2)
        self.assertIn("Sample S1 has 10 g left", self.t.view()["warnings"][0])
        self.see(status="completed", file="x", meter=100 + 4 / GPM, progress=1, secs=99, active=2)
        self.assertLess(self.t.left(n), 10)
        self.t.delete_roll("S1")
        v = self.t.view()
        self.assertEqual(name(list(v["gone"].values())[0]), "Sample S1")
        self.assertEqual((v["next"], self.t.new_roll({"sample": True})), (1, n))


class Deleting(Base):
    def test_a_deleted_roll_frees_its_number_and_its_prints_stay(self):
        a, b = self.load(1, 2)
        self.t.edit_roll(b, {"price": 20})
        self.plans["x"] = {2: 50}
        self.see(status="printing", file="x", active=2)
        self.see(status="completed", file="x", meter=100 + 50 / GPM, progress=1, secs=99, active=2)
        before = self.t.view()["jobs"][0]
        self.assertEqual([u["roll"] for u in before["uses"]], [b])
        self.t.delete_roll(b)
        v = self.t.view()
        self.assertEqual([r["number"] for r in v["rolls"]], [a])
        use, = v["jobs"][0]["uses"]
        self.assertEqual((v["gone"][use["roll"]], use["g"], v["jobs"][0]["cost"]), (b, before["g"], before["cost"]))
        self.assertGreater(before["cost"], 0)
        for act in (lambda: self.t.assign(2, b), lambda: self.t.edit_roll(b, {"color": "x"}),
                    lambda: self.t.move_use(before["uses"][0]["id"], b), lambda: self.t.delete_roll(b),
                    lambda: self.t.delete_roll(use["roll"])):
            with self.assertRaises(Problem):
                act()
        self.assertEqual(v["next"], b)
        self.assertEqual(self.t.new_roll({"left": 1000}), b)      # the number is used again
        self.assertEqual(self.t.left(b), 1000)                    # the old roll's print is not taken off it
        self.t.delete_roll(b)
        v = self.t.view()
        self.assertEqual((v["next"], sorted(v["gone"].values())), (b, [b, b]))

    def test_deleting_one_in_the_middle_changes_no_other_number(self):
        for _ in range(4): self.t.new_roll({})
        self.t.delete_roll(2)
        self.assertEqual(self.t.new_roll({}), 5)
        self.t.finish_roll(5)
        self.assertEqual(self.t.new_roll({}), 6)

    def test_rolls_deleted_before_numbers_were_freed(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            path = os.path.join(d, "x.db")
            t = Tracker(path)
            for _ in range(4): t.new_roll({"left": 100})
            j = t.run("INSERT INTO jobs(file,started,ended,state) VALUES('x',1,2,'done')")
            t.run("INSERT INTO uses(job,slot,roll,g,created) VALUES(?,2,2,7,1)", j)
            t.run("UPDATE rolls SET deleted=5 WHERE number IN (2,3,4)")
            t.db.close()
            for _ in range(2):                                     # opening it again changes nothing more
                t = Tracker(path)
                v = t.view()
                self.assertEqual(([r["number"] for r in v["rolls"]], v["next"], sorted(v["gone"].values())), ([1], 2, [2, 3, 4]))
                self.assertEqual(v["gone"][v["jobs"][0]["uses"][0]["roll"]], 2)
                t.db.close()

    def test_a_loaded_roll_added_by_mistake(self):
        n, = self.load(1)
        self.t.delete_roll(n)
        self.assertEqual((self.slot(1)["roll"], self.slot(1)["prev"], self.slot(1)["ask"]), (None, None, 1))
        self.see(off=(1,)); self.see(off=(1,))
        self.assertIsNone(self.slot(1)["prev"])

    def test_a_roll_that_came_off_is_not_offered_again(self):
        n, = self.load(1)
        self.see(off=(1,)); self.see(off=(1,))
        self.assertEqual(self.slot(1)["prev"], n)
        self.t.delete_roll(n)
        self.assertEqual((self.slot(1)["prev"], self.slot(1)["ask"]), (None, 0))

    def test_a_roll_in_a_running_print_is_kept(self):
        a, b = self.load(1, 2)
        self.see(status="printing", file="x")
        with self.assertRaises(Problem):
            self.t.delete_roll(a)
        self.assertEqual(self.t.left(a), 500)
        shelf = self.t.new_roll({})
        self.t.delete_roll(shelf)
        self.see(status="completed", file="x", progress=1, secs=99)
        self.t.delete_roll(a)
        self.assertEqual([r["number"] for r in self.t.view()["rolls"]], [b])

    def test_the_next_number_with_no_rolls(self):
        self.assertEqual(self.t.view()["next"], 1)
        self.t.delete_roll(self.t.new_roll({}))
        self.assertEqual((self.t.view()["rolls"], self.t.view()["next"]), ([], 1))


# From a real label: High Speed Matte PETG, Red.
LABEL = {"material": "PETG", "color": "Red", "bed": "70", "bed_max": "80", "spool_max": "70",
         "temps": [["300", "600", "255", "270"], ["50", "100", "230", "240"], ["100", "300", "240", "255"]]}


class Temperatures(Base):
    def only(self):
        return self.t.view()["rolls"][0]

    def test_a_label_with_a_temperature_for_each_speed(self):
        n = self.t.new_roll(LABEL)
        r = self.only()
        self.assertEqual(r["temps"], [[50, 100, 230, 240], [100, 300, 240, 255], [300, 600, 255, 270]])
        self.assertEqual((r["bed"], r["bed_max"], r["spool_max"]), (70, 80, 70))
        self.t.edit_roll(n, {"color": "Dark red"})
        self.assertEqual(len(self.only()["temps"]), 3)
        self.t.edit_roll(n, {"temps": [], "spool_max": ""})
        self.assertEqual((self.only()["temps"], self.only()["spool_max"]), ([], None))

    def test_one_temperature_instead_of_a_range(self):
        self.t.new_roll({"temps": [["", "100", "230", ""], ["", "", "", ""]]})
        self.assertEqual(self.only()["temps"], [[0, 100, 230, 230]])

    def test_bad_temperatures_change_nothing(self):
        for bad in ({"temps": [["100", "50", "230", "240"]]}, {"temps": [["50", "100", "240", "230"]]},
                    {"temps": [["50", "100", "", ""]]}, {"temps": [["50", "", "230", "240"]]},
                    {"temps": [["50", "100", "x", "240"]]}, {"temps": [["50", "100"]]}, {"temps": "hot"},
                    {"temps": [5]}, {"temps": [["1", "2", "200", "210"]] * 50},
                    {"bed": "80", "bed_max": "70"}, {"spool_max": "9999"}):
            with self.assertRaises(Problem, msg=str(bad)):
                self.t.new_roll(bad)
        self.assertEqual(self.t.view()["rolls"], [])

    def test_rolls_saved_by_version_1_0_are_kept(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            path = os.path.join(d, "old.db")
            t = Tracker(path)
            t.new_roll({"brand": "Old", "left": 904.4, "nozzle": 210, "bed": 60})
            for column in ("temps", "bed_max", "spool_max", "deleted", "was"):
                t.run(f"ALTER TABLE rolls DROP COLUMN {column}")
            t.db.close()
            t = Tracker(path)
            r = t.view()["rolls"][0]
            self.assertEqual((r["brand"], r["left"], r["nozzle"], r["bed"]), ("Old", 904.4, 210, 60))
            self.assertEqual((r["temps"], r["bed_max"], r["spool_max"]), ([], None, None))
            t.edit_roll(1, LABEL)
            self.assertEqual(len(t.view()["rolls"][0]["temps"]), 3)
            t.db.close()


class Swaps(Base):
    def test_every_loaded_slot_asks_the_first_time(self):
        self.see(off=(4,))
        self.assertEqual([self.slot(i)["ask"] for i in (1, 2, 3, 4)], [1, 1, 1, 0])

    def test_swap_out_and_back_keeps_the_weight(self):
        a, = self.load(1)
        self.t.log_use(a, 100)
        self.see(off=(1,)); self.see(off=(1,))
        self.assertIsNone(self.slot(1)["roll"])
        self.see()
        self.assertEqual((self.slot(1)["ask"], self.slot(1)["prev"]), (1, a))
        b = self.t.new_roll({}, slot=1)
        self.see(off=(1,)); self.see(off=(1,)); self.see()
        self.t.assign(1, str(a))
        self.assertEqual((self.slot(1)["roll"], self.t.left(a), self.t.left(b)), (a, 400, 1000))

    def test_one_missing_reading_is_ignored(self):
        a, = self.load(1)
        self.see(off=(1,)); self.see()
        self.assertEqual((self.slot(1)["roll"], self.slot(1)["ask"]), (a, 0))

    def test_color_change_while_closed_asks(self):
        self.load(1)
        self.see(dt=9999, colors={1: "#ABCDEF"})
        self.assertEqual(self.slot(1)["ask"], 1)

    def test_a_roll_is_only_ever_in_one_slot(self):
        a, = self.load(1)
        self.t.assign(2, a)
        self.assertIsNone(self.slot(1)["roll"])
        self.assertEqual(self.slot(1)["ask"], 1)


class Prints(Base):
    def test_finished_print_takes_the_sliced_weight_per_color(self):
        a, b = self.load(1, 2)
        self.plans["duck"] = {1: 30, 2: 10}
        self.see(status="printing", file="duck")
        self.see(status="printing", file="duck", meter=106, progress=.5, secs=100)
        self.assertAlmostEqual(self.t.left(a), 500 - 6 * GPM * .75)
        self.see(status="completed", file="duck", meter=113, progress=1, secs=200)
        self.assertAlmostEqual(self.t.left(a), 470)
        self.assertAlmostEqual(self.t.left(b), 490)
        self.see(status="ready", meter=113)
        self.assertEqual(len(self.t.view()["jobs"]), 1)

    def test_cancelled_print_takes_only_what_was_used(self):
        a, = self.load(1)
        self.plans["x"] = {1: 100}
        self.see(status="printing", file="x")
        self.see(status="printing", file="x", meter=104, progress=.12, secs=60)
        self.see(status="cancel", file="x", meter=104, progress=.12, secs=60)
        self.assertAlmostEqual(self.t.left(a), 500 - 4 * GPM)
        self.assertEqual(self.t.view()["jobs"][0]["state"], "stopped")

    def test_other_slot_than_sliced(self):
        a, c = self.load(1, 3)
        self.plans["x"] = {1: 20}
        self.see(status="printing", file="x", active=3)
        self.see(status="printing", file="x", active=3, meter=103, progress=.5, secs=50)
        self.see(status="completed", file="x", meter=107, progress=1, secs=99)
        self.assertEqual(self.t.left(a), 500)
        self.assertAlmostEqual(self.t.left(c), 480)

    def test_swap_mid_print_splits_between_rolls_even_if_answered_late(self):
        a, = self.load(1)
        self.see(status="printing", file="x")
        self.see(status="printing", file="x", meter=110, progress=.3, secs=60)
        for off in ((1,), (1,), ()):
            self.see(status="paused", file="x", meter=110, progress=.3, secs=60, off=off)
        self.see(status="printing", file="x", meter=115, progress=.5, secs=90)
        b = self.t.new_roll({}, slot=1)
        self.see(status="printing", file="x", meter=120, progress=.7, secs=120)
        self.see(status="completed", file="x", meter=120, progress=1, secs=150)
        self.assertAlmostEqual(self.t.left(a), 500 - 10 * GPM)
        self.assertAlmostEqual(self.t.left(b), 1000 - 10 * GPM)

    def test_first_seen_half_way_counts_from_now(self):
        self.plans["x"] = {1: 100}
        self.see(status="printing", file="x", progress=.5, secs=500)
        a = self.t.new_roll({"left": 300}, slot=1)
        self.see(status="printing", file="x", meter=102, progress=.6, secs=600)
        self.see(status="completed", file="x", meter=105, progress=1, secs=900)
        self.assertAlmostEqual(self.t.left(a), 300 - 5 * GPM)

    def test_closed_during_the_end_of_a_print(self):
        a, = self.load(1)
        self.plans["x"] = {1: 30}
        self.see(status="printing", file="x")
        self.see(status="printing", file="x", meter=102, progress=.2, secs=50)
        self.see(dt=9999, meter=100 + 30 / GPM)
        self.assertAlmostEqual(self.t.left(a), 470)
        self.assertEqual(self.t.view()["jobs"][0]["state"], "done")

    def test_started_while_closed(self):
        a, = self.load(1)
        self.plans["x"] = {1: 100}
        self.see(dt=9999, status="printing", file="x", meter=110, progress=.3, secs=900)
        self.assertAlmostEqual(self.t.left(a), 500 - 10 * GPM)
        self.see(status="completed", file="x", meter=133, progress=1, secs=3000)
        self.assertAlmostEqual(self.t.left(a), 400)

    def test_whole_print_missed_asks_which_roll(self):
        a, = self.load(1)
        self.see(dt=9999, meter=110)
        job = self.t.view()["jobs"][0]
        self.assertEqual((job["state"], job["uses"][0]["roll"]), ("missed", None))
        self.assertAlmostEqual(job["g"], 10 * GPM)
        self.t.move_use(job["uses"][0]["id"], a)
        self.assertAlmostEqual(self.t.left(a), 500 - 10 * GPM)
        self.t.void_job(job["id"], True)
        self.assertEqual(self.t.left(a), 500)

    def test_same_file_twice_is_two_prints(self):
        a, = self.load(1)
        self.plans["x"] = {1: 10}
        for start in (100, 104):
            self.see(status="heating", file="x", meter=start, secs=0)
            self.see(status="printing", file="x", meter=start + 2, progress=.6, secs=60)
            self.see(status="completed", file="x", meter=start + 3.4, progress=1, secs=100)
        self.assertAlmostEqual(self.t.left(a), 480)

    def test_stale_timer_at_start_is_one_print(self):
        self.load(1)
        self.see(status="heating", file="x", secs=7000)
        self.see(status="printing", file="x", secs=3)
        self.assertEqual(len(self.t.view()["jobs"]), 1)

    def test_counter_reset_never_adds_filament_back(self):
        a, = self.load(1)
        self.see(status="printing", file="x")
        self.see(status="printing", file="x", meter=5, progress=.1, secs=60)
        self.see(status="printing", file="x", meter=6, progress=.2, secs=90)
        self.assertAlmostEqual(self.t.left(a), 500 - GPM)

    def test_warns_when_the_roll_is_too_short(self):
        self.see()
        self.t.new_roll({"left": 20}, slot=1)
        self.plans["x"] = {1: 60}
        self.see(status="printing", file="x")
        self.assertIn("Roll 1", self.t.view()["warnings"][0])


# What a real Creator 5 Pro reported during a two-color print (slots 2 and 4, four stripes):
# seconds, active slot, filament counter, progress. The slicer said 0.83 g and 1.03 g.
REAL = [
    (0, 0, 44.432, 0.0), (0, 2, 44.432, 0.0), (0, 0, 44.432, 0.0), (0, 4, 44.432, 0.0),
    (0, 0, 44.432, 0.0), (0, 2, 44.432, 0.0), (26, 2, 44.483, 0.055), (44, 2, 44.533, 0.104),
    (56, 2, 44.583, 0.157), (83, 2, 44.634, 0.214), (91, 0, 44.634, 0.219), (95, 4, 44.634, 0.219),
    (127, 4, 44.686, 0.268), (152, 0, 44.686, 0.297), (154, 2, 44.686, 0.297), (170, 2, 44.736, 0.321),
    (205, 2, 44.786, 0.376), (211, 0, 44.786, 0.376), (215, 4, 44.786, 0.376), (237, 4, 44.836, 0.418),
    (255, 4, 44.887, 0.463), (268, 4, 44.942, 0.522), (280, 4, 44.992, 0.573), (298, 4, 45.042, 0.672),
]


class SharedTotal(Base):
    """The printer gives a multicolor print's total for every color, not each color's own weight."""

    def play(self, rows, name="stripes"):
        for secs, slot, meter, progress in rows:
            self.see(status="printing", file=name, active=slot, meter=meter, progress=progress, secs=secs)

    def test_real_two_color_print_is_split_by_the_active_slot(self):
        self.see(meter=44.432)
        a, b = (self.t.new_roll({"left": 500}, slot=s) for s in (2, 4))
        self.plans["stripes"] = Shared({2: .93, 4: .93})
        self.play(REAL)
        self.see(status="completed", file="stripes", meter=45.042, progress=0, secs=312)
        used = 500 - self.t.left(a), 500 - self.t.left(b)
        self.assertAlmostEqual(sum(used), 1.86)
        self.assertAlmostEqual(used[0], .83, delta=.15)
        self.assertAlmostEqual(used[1], 1.03, delta=.15)

    def test_uneven_colors_add_up_to_the_total(self):
        a, b = self.load(1, 2)
        self.plans["x"] = Shared({1: 20, 2: 20})
        self.play([(0, 1, 100, 0), (60, 1, 100.9, .1), (70, 0, 100.9, .1), (80, 2, 100.9, .1)]
                  + [(80 + i * 10, 2, 100.9 + i * .9, .1 + i * .08) for i in range(1, 10)], "x")
        self.see(status="completed", file="x", meter=109, progress=1, secs=200)
        self.assertAlmostEqual(self.t.left(a), 496)
        self.assertAlmostEqual(self.t.left(b), 464)

    def test_cancelled_takes_what_each_slot_used(self):
        a, b = self.load(1, 2)
        self.plans["x"] = Shared({1: 20, 2: 20})
        self.play([(0, 1, 100, 0), (60, 1, 100.6, .1), (90, 2, 100.9, .2)], "x")
        self.see(status="cancel", file="x", meter=100.9, progress=.2, secs=95)
        self.assertAlmostEqual(self.t.left(a), 500 - .6 * GPM)
        self.assertAlmostEqual(self.t.left(b), 500 - .3 * GPM)

    def test_filament_from_while_it_was_closed_follows_the_split_so_far(self):
        a, b = self.load(1, 2)
        self.plans["x"] = Shared({1: 20, 2: 20})
        self.play([(0, 1, 100, 0), (60, 1, 100.9, .1), (90, 2, 101.2, .2)], "x")
        self.see(dt=9999, status="completed", file="x", meter=113.4, progress=1, secs=900)
        self.assertAlmostEqual(self.t.left(a), 470)
        self.assertAlmostEqual(self.t.left(b), 490)

    def test_warns_without_guessing_the_split(self):
        self.see()
        self.t.new_roll({"left": 20}, slot=1); self.t.new_roll({"left": 500}, slot=2)
        self.plans["x"] = Shared({1: 30, 2: 30})
        self.see(status="printing", file="x")
        self.assertEqual(len(self.t.view()["warnings"]), 1)
        self.assertIn("Roll 1 may run out", self.t.view()["warnings"][0])

    def test_rolls_saved_by_an_earlier_version_still_open(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            path = os.path.join(d, "old.db")
            t = Tracker(path); t.new_roll({"left": 77})
            t.run("INSERT INTO jobs(file,started) VALUES('old',1)"); t.db.close()
            db = sqlite3.connect(path)
            if "shared" in [r[1] for r in db.execute("PRAGMA table_info(jobs)")]:
                db.execute("ALTER TABLE jobs DROP COLUMN shared"); db.commit()
            db.close()
            t = Tracker(path)
            self.assertEqual((t.left(1), t.view()["jobs"][0]["shared"]), (77, 0))
            t.db.close()


class Canceled(Base):
    """Stopping a print on the printer's screen, at every stage."""

    def stop(self, plan, meter, progress, secs=600, words=("canceling", "cancel"), **kw):
        a, = self.load(1)
        self.plans["x"] = plan
        self.see(status="printing", file="x")
        self.see(status="printing", file="x", meter=meter, progress=progress, secs=secs)
        for word in words:
            self.see(status=word, file="x", meter=meter, progress=progress, secs=secs, **kw)
        self.see(status="ready", meter=meter)
        job, = self.t.view()["jobs"]
        return 500 - self.t.left(a), job

    def test_stopped_near_the_end_is_not_counted_as_finished(self):
        for progress in (.95, .995):
            self.setUp()
            used, job = self.stop({1: 100}, 100 + 95 / GPM, progress)
            self.assertEqual(job["state"], "stopped")
            self.assertAlmostEqual(used, 95)

    def test_stopped_early_after_using_more_than_the_slicer_said(self):
        used, job = self.stop({1: 10}, 100 + 14 / GPM, .7)
        self.assertEqual(job["state"], "stopped")
        self.assertAlmostEqual(used, 14)

    def test_only_the_word_canceling_was_seen(self):
        used, job = self.stop({1: 100}, 100 + 95 / GPM, .95, words=("canceling",))
        self.assertEqual((job["state"], round(used, 6)), ("stopped", 95))

    def test_stopped_before_any_filament(self):
        used, job = self.stop({1: 100}, 100, 0, secs=0)
        self.assertEqual((job["state"], used), ("stopped", 0))

    def test_stopped_while_orca_was_closed(self):
        a, = self.load(1)
        self.plans["x"] = {1: 100}
        self.see(status="printing", file="x")
        self.see(status="printing", file="x", meter=102, progress=.06, secs=60)
        self.see(dt=9999, status="cancel", file="x", meter=100 + 95 / GPM, progress=.95, secs=900)
        self.assertAlmostEqual(self.t.left(a), 405)
        self.assertEqual([j["state"] for j in self.t.view()["jobs"]], ["stopped"])

    def test_filament_first_seen_while_canceling_goes_to_the_slot_that_printed(self):
        a, = self.load(2)
        self.see(status="printing", file="plain.gcode", active=2)
        self.see(status="canceling", file="plain.gcode", active=2, meter=101)
        self.see(status="cancel", file="plain.gcode", active=2, meter=101)
        self.assertAlmostEqual(self.t.left(a), 500 - GPM)

    def test_stopped_then_printed_again_in_full(self):
        for stale in (0, .4):                      # the printer may still show the old progress at first
            self.setUp()
            used, _ = self.stop({1: 30}, 100 + 12 / GPM, .4)
            self.assertAlmostEqual(used, 12)
            m = 100 + 12 / GPM
            self.see(status="heating", file="x", meter=m, progress=stale, secs=600 if stale else 0)
            self.see(status="printing", file="x", meter=m, progress=0, secs=2)
            self.see(status="printing", file="x", meter=m + 5, progress=.5, secs=300)
            self.see(status="completed", file="x", meter=m + 9, progress=1, secs=700)
            self.assertAlmostEqual(self.t.left(1), 500 - 12 - 30)
            self.assertEqual([(j["state"], j["from_start"]) for j in self.t.view()["jobs"]], [("done", 1), ("stopped", 1)])

    def test_stopped_while_paused_after_a_roll_change(self):
        a, = self.load(1)
        self.plans["x"] = {1: 60}
        self.see(status="printing", file="x")
        self.see(status="printing", file="x", meter=110, progress=.4, secs=60)
        for off in ((1,), (1,), ()):
            self.see(status="paused", file="x", meter=110, progress=.4, secs=60, off=off)
        b = self.t.new_roll({}, slot=1)
        self.see(status="printing", file="x", meter=112, progress=.5, secs=90)
        self.see(status="cancel", file="x", meter=112, progress=.5, secs=95)
        self.assertAlmostEqual(self.t.left(a), 500 - 10 * GPM)
        self.assertAlmostEqual(self.t.left(b), 1000 - 2 * GPM)


class SwappedByHand(Base):
    """The Swap roll button: the printer noticed nothing, because the new roll has the same color and material."""

    def half(self, plan):
        a, = self.load(1)
        self.plans["x"] = plan
        self.see(status="printing", file="x")
        self.see(status="printing", file="x", meter=110, progress=.4, secs=60)
        return a

    def test_in_the_middle_of_a_print_and_answered_late(self):
        a = self.half({1: 25 * GPM})
        self.now += 1
        self.t.ask_again(1, self.now)
        self.see(status="printing", file="x", meter=114, progress=.6, secs=90)
        b = self.t.new_roll({}, slot=1)
        self.see(status="printing", file="x", meter=120, progress=.8, secs=120)
        self.see(status="completed", file="x", meter=125, progress=1, secs=150)
        self.assertAlmostEqual(self.t.left(a), 500 - 10 * GPM)
        self.assertAlmostEqual(self.t.left(b), 1000 - 15 * GPM)

    def test_clicking_it_again_loses_nothing(self):
        a = self.half({})
        self.t.ask_again(1, self.now + 1)
        self.see(status="printing", file="x", meter=114, progress=.6, secs=90)
        self.t.ask_again(1, self.now + 1)          # a second window or a page that had not refreshed
        self.see(status="printing", file="x", meter=116, progress=.7, secs=99)
        b = self.t.new_roll({}, slot=1)
        self.assertAlmostEqual(self.t.left(a), 500 - 10 * GPM)
        self.assertAlmostEqual(self.t.left(b), 1000 - 6 * GPM)
        self.assertEqual([u["roll"] for u in self.t.view()["jobs"][0]["uses"]], [a, b])

    def test_it_was_the_same_roll_after_all(self):
        a = self.half({})
        self.t.ask_again(1, self.now + 1)
        self.see(status="printing", file="x", meter=114, progress=.6, secs=90)
        self.assertEqual(self.slot(1)["prev"], a)
        self.t.assign(1, a)
        self.assertAlmostEqual(self.t.left(a), 500 - 14 * GPM)

    def test_clicked_first_then_changed_on_the_printer(self):
        a, = self.load(1)
        self.t.ask_again(1, self.now + 1)
        b = self.t.new_roll({}, slot=1)
        self.see(off=(1,)); self.see(off=(1,)); self.see()
        self.assertEqual((self.slot(1)["ask"], self.slot(1)["prev"]), (1, b))
        self.t.assign(1, b)
        self.see()
        self.assertEqual((self.slot(1)["roll"], self.slot(1)["ask"], self.t.left(a)), (b, 0, 500))

    def test_clicked_just_after_the_roll_came_off(self):
        a, = self.load(1)
        self.see(off=(1,)); self.see(off=(1,))
        self.t.ask_again(1, self.now + 1)
        self.assertEqual((self.slot(1)["ask"], self.slot(1)["prev"]), (0, a))   # nothing is loaded, so nothing to ask

    def test_between_prints(self):
        a, = self.load(1)
        self.t.ask_again(1, self.now + 1)
        b = self.t.new_roll({}, slot=1)
        self.plans["x"] = {1: 20}
        self.see(status="printing", file="x")
        self.see(status="completed", file="x", meter=107, progress=1, secs=99)
        self.assertEqual((self.t.left(a), round(self.t.left(b), 6)), (500, 980))


class SamplePrints(Base):
    def setUp(self):
        super().setUp()
        self.see()
        self.s = self.t.new_roll({"sample": True}, slot=1)

    def test_a_finished_print_takes_the_sliced_weight(self):
        self.plans["x"] = {1: 6}
        self.see(status="printing", file="x")
        self.assertEqual(self.t.view()["warnings"], [])
        self.see(status="completed", file="x", meter=102, progress=1, secs=99)
        self.assertAlmostEqual(self.t.left(self.s), 4)
        self.assertFalse(self.t.view()["rolls"][0]["low"])

    def test_it_runs_out_and_a_roll_finishes_the_print(self):
        self.plans["x"] = {1: 10 + 5 * GPM}
        end = 100 + 10 / GPM
        self.see(status="printing", file="x")
        self.see(status="printing", file="x", meter=end, progress=.5, secs=60)
        for off in ((1,), (1,), ()):
            self.see(status="paused", file="x", meter=end, progress=.5, secs=60, off=off)
        n = self.t.new_roll({"left": 500}, slot=1)
        self.see(status="completed", file="x", meter=end + 5, progress=1, secs=99)
        self.assertAlmostEqual(self.t.left(self.s), 0)
        self.assertAlmostEqual(self.t.left(n), 500 - 5 * GPM)
        self.t.finish_roll("S1")
        self.assertEqual((n, self.t.new_roll({"sample": True})), (1, self.s + 1))

    def test_canceled(self):
        self.plans["x"] = {1: 9}
        self.see(status="printing", file="x")
        self.see(status="printing", file="x", meter=101, progress=.3, secs=60)
        self.see(status="cancel", file="x", meter=101, progress=.3, secs=60)
        self.assertAlmostEqual(self.t.left(self.s), 10 - GPM)

    def test_a_sample_and_a_roll_in_one_multicolor_print(self):
        n = self.t.new_roll({"left": 500}, slot=2)
        self.plans["x"] = Shared({1: 4, 2: 4})
        self.see(status="printing", file="x", active=1)
        self.see(status="printing", file="x", active=1, meter=100.8, progress=.3, secs=60)
        self.see(status="printing", file="x", active=2, meter=100.8, progress=.3, secs=70)
        self.see(status="printing", file="x", active=2, meter=101.6, progress=.6, secs=99)
        self.see(status="printing", file="x", active=2, meter=102.4, progress=.9, secs=120)
        self.see(status="completed", file="x", active=2, meter=102.4, progress=1, secs=130)
        self.assertAlmostEqual(10 - self.t.left(self.s), 8 / 3)
        self.assertAlmostEqual(500 - self.t.left(n), 16 / 3)


if __name__ == "__main__":
    unittest.main()
