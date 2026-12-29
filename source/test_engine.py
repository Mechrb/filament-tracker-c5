import unittest
import os, sqlite3, tempfile
from engine import Problem, Shared, Tracker, grams_per_meter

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


if __name__ == "__main__":
    unittest.main()
