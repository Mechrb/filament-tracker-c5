"""Roll and print bookkeeping. Knows nothing about the network or the screen."""

import json
import math
import sqlite3
import threading
import time

PRINTING = {"printing", "heating", "pause", "paused", "pausing"}
# In-between states: a running print is neither continued nor closed by these.
HOLD = {"busy", "calibrate_doing", "canceling", "cancelling", "error"}
DENSITY = {"PLA": 1.24, "PETG": 1.27, "ABS": 1.04, "ASA": 1.07, "TPU": 1.21,
           "PC": 1.20, "PA": 1.14, "PVA": 1.23, "HIPS": 1.04}
ROLL_TEXT = ("brand", "material", "color", "hex", "dried", "notes")
ROLL_NUMBERS = ("full_g", "spool_g", "price", "nozzle", "bed", "bed_max", "spool_max", "low_g")
HEAT = {"nozzle": "Nozzle temp", "bed": "Bed temp", "bed_max": "Highest bed temp", "spool_max": "Spool heat limit"}
# Columns added after 1.0.0. Older data gets them the first time it is opened.
ADDED = (("jobs", "shared", "INTEGER DEFAULT 0"), ("rolls", "temps", "TEXT DEFAULT '[]'"),
         ("rolls", "bed_max", "REAL"), ("rolls", "spool_max", "REAL"), ("rolls", "deleted", "REAL"), ("rolls", "was", "INTEGER"))
SAMPLES = 1_000_000  # samples are numbered from here, and shown as S1, S2, so they never use up roll numbers
GAP_SECONDS = 120
MISSED_METERS = 1.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS rolls(
  number INTEGER PRIMARY KEY AUTOINCREMENT, brand TEXT DEFAULT '', material TEXT DEFAULT 'PLA',
  color TEXT DEFAULT '', hex TEXT DEFAULT '#888888', dried TEXT DEFAULT '', notes TEXT DEFAULT '',
  full_g REAL DEFAULT 1000, spool_g REAL, price REAL, nozzle REAL, bed REAL, low_g REAL DEFAULT 150,
  created REAL, finished REAL, temps TEXT DEFAULT '[]', bed_max REAL, spool_max REAL,
  deleted REAL, was INTEGER);
CREATE TABLE IF NOT EXISTS changes(
  id INTEGER PRIMARY KEY, roll INTEGER, ts REAL, delta REAL, kind TEXT, note TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS slots(
  slot INTEGER PRIMARY KEY, roll INTEGER, prev INTEGER, present INTEGER, material TEXT, hex TEXT,
  ask INTEGER, since REAL);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY, file TEXT, started REAL, ended REAL, state TEXT, progress REAL DEFAULT 0,
  secs REAL DEFAULT 0, plan TEXT DEFAULT '{}', from_start INTEGER DEFAULT 1, void INTEGER DEFAULT 0,
  shared INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS uses(
  id INTEGER PRIMARY KEY, job INTEGER, slot INTEGER, roll INTEGER, g REAL DEFAULT 0, created REAL);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
"""


class Problem(Exception):
    """A message that is safe and useful to show on screen."""


class Shared(dict):
    """{slot: grams} where only the sum is known. The printer gives a multicolor print's total for
    every color, so the split comes from which slot is active while filament is used."""


def tag(n):
    return f"S{n - SAMPLES}" if n > SAMPLES else str(n)


def name(n):
    return ("Sample " if n > SAMPLES else "Roll ") + tag(n)


def grams_per_meter(material):
    base = (material or "PLA").upper()
    density = next((d for name, d in DENSITY.items() if base.startswith(name)), 1.24)
    return math.pi * (1.75 / 2) ** 2 * density


def number(value, label, low=0, high=100000):
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise Problem(f"{label} must be a number.") from None
    if not math.isfinite(value) or not low <= value <= high:
        raise Problem(f"{label} must be between {low:g} and {high:g}.")
    return value


def speed_temps(rows):
    """Nozzle temps by print speed, as filament labels list them: [mm/s from, to, °C from, to]."""
    if not isinstance(rows, (list, tuple)) or len(rows) > 12:
        raise Problem("Enter up to 12 speed ranges.")
    out = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 4:
            raise Problem("Fill in the speeds and temps for each speed range.")
        slow, fast, cool, hot = (None if v in (None, "") else v for v in row)
        if slow is fast is cool is hot is None:
            continue
        slow = number(0 if slow is None else slow, "Print speed", 0, 2000)
        fast = number(fast, "The top speed in each range", 0, 2000)
        cool = number(cool, "The nozzle temp for each speed range", 0, 500)
        hot = cool if hot is None else number(hot, "Nozzle temp", 0, 500)
        if slow > fast or cool > hot:
            raise Problem("In each speed range, put the lower number first.")
        out.append([slow, fast, cool, hot])
    return sorted(out)


class Tracker:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        for table, column, kind in ADDED:
            if column not in [r["name"] for r in self.rows(f"PRAGMA table_info({table})")]:
                self.run(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        with self.atomic():
            for r in self.rows("SELECT number FROM rolls WHERE deleted IS NOT NULL AND number>0"):
                self._free_number(r["number"])
        self.absent = {}
        self.on = 0  # the slot last seen printing; the printer reports 0 during a color change

    # ---------- small helpers ----------
    def rows(self, sql, *args):
        return [dict(r) for r in self.db.execute(sql, args)]

    def one(self, sql, *args):
        row = self.db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def run(self, sql, *args):
        return self.db.execute(sql, args).lastrowid

    def get(self, key):
        row = self.one("SELECT v FROM kv WHERE k=?", key)
        return json.loads(row["v"]) if row else None

    def put(self, key, value):
        self.run("INSERT OR REPLACE INTO kv VALUES(?,?)", key, json.dumps(value))

    def atomic(self):
        return _Atomic(self)

    def roll(self, n):
        try:
            text = str(n).strip().lstrip("#").upper()
            n = SAMPLES + int(text[1:]) if text[:1] == "S" and text[1:].isdecimal() else int(text)
        except ValueError:
            raise Problem("Enter the number on the label, such as 3, or S3 for a sample.") from None
        row = self.one("SELECT * FROM rolls WHERE number=? AND deleted IS NULL", n) if 0 < n < 2**31 else None
        if not row:
            raise Problem(f"There is no {name(n).lower() if n <= SAMPLES else 'sample ' + tag(n)}. Check the number on the label.")
        return row

    def left(self, n):
        changes = self.one("SELECT COALESCE(SUM(delta),0) s FROM changes WHERE roll=?", n)["s"]
        used = self.one("SELECT COALESCE(SUM(u.g),0) s FROM uses u JOIN jobs j ON j.id=u.job "
                        "WHERE u.roll=? AND j.void=0", n)["s"]
        return changes - used

    # ---------- rolls ----------
    def _fields(self, data):
        out = {}
        for key in ROLL_TEXT:
            if key in data:
                out[key] = str(data[key] or "").strip()[:2000 if key == "notes" else 80]
        for key in ROLL_NUMBERS:
            if key in data:
                blank = data[key] in (None, "")
                out[key] = None if blank else number(data[key], HEAT.get(key, key.replace("_g", " weight")),
                                                     high=500 if key in HEAT else 100000)
        if "temps" in data:
            out["temps"] = json.dumps(speed_temps(data["temps"]))
        if out.get("bed") and out.get("bed_max") and out["bed"] > out["bed_max"]:
            raise Problem("The highest bed temp is lower than the bed temp.")
        if "hex" in out:
            h = out["hex"]
            if len(h) != 7 or h[0] != "#" or any(c not in "0123456789abcdefABCDEF" for c in h[1:]):
                raise Problem("Pick a color.")
        if "full_g" in out and not out["full_g"]:
            raise Problem("Enter how many grams it holds when full.")
        if "low_g" in out and out["low_g"] is None:
            out["low_g"] = 150
        return out

    def new_roll(self, data, slot=None, now=None):
        now = now or time.time()
        with self.atomic():
            f = self._fields(data)
            sample = bool(data.get("sample"))
            f.setdefault("full_g", 10 if sample else 1000)
            if sample:
                f.setdefault("low_g", 0)
            f["created"] = now
            f["number"] = self.next_number(sample)
            left = data.get("left")
            left = f["full_g"] if left in (None, "") else number(left, "Grams on the roll")
            n = f["number"]
            self.run(f"INSERT INTO rolls({','.join(f)}) VALUES({','.join('?' * len(f))})",
                         *f.values())
            self.run("INSERT INTO changes(roll,ts,delta,kind,note) VALUES(?,?,?,'start',?)",
                     n, now, left, "Sample added" if sample else "Roll added")
            if slot:
                self.assign(slot, n)
            return n

    def edit_roll(self, n, data):
        with self.atomic():
            n = self.roll(n)["number"]
            f = self._fields(data)
            if f:
                self.run(f"UPDATE rolls SET {','.join(k + '=?' for k in f)} WHERE number=?",
                         *f.values(), n)

    def set_left(self, n, grams, on_scale=False, now=None):
        """Correct what is left. on_scale means the empty spool is included in the weight."""
        with self.atomic():
            r = self.roll(n)
            grams = number(grams, "Weight")
            if on_scale:
                if r["spool_g"] is None:
                    raise Problem("Enter the empty spool weight in this roll's details first.")
                grams -= r["spool_g"]
                if grams < 0:
                    raise Problem("That is less than the empty spool weighs. Check the scale.")
            self.run("INSERT INTO changes(roll,ts,delta,kind,note) VALUES(?,?,?,'weighed',?)",
                     r["number"], now or time.time(), grams - self.left(r["number"]),
                     f"Set to {grams:.0f} g")

    def log_use(self, n, grams, note="", now=None):
        with self.atomic():
            n = self.roll(n)["number"]
            self.run("INSERT INTO changes(roll,ts,delta,kind,note) VALUES(?,?,?,'manual',?)",
                     n, now or time.time(), -number(grams, "Grams used"),
                     str(note or "Logged by hand").strip()[:200])

    def finish_roll(self, n, finished=True):
        with self.atomic():
            n = self.roll(n)["number"]
            if finished and self.one("SELECT 1 FROM slots WHERE roll=?", n):
                raise Problem("This roll is on the printer. Take it off its slot first.")
            self.run("UPDATE rolls SET finished=? WHERE number=?",
                     time.time() if finished else None, n)

    def delete_roll(self, n):
        """Take a roll off every list. Its row stays under a hidden number, so past prints keep their cost."""
        with self.atomic():
            n = self.roll(n)["number"]
            job = self.open_job()
            if job and (self.one("SELECT 1 FROM slots WHERE roll=?", n)
                        or self.one("SELECT 1 FROM uses WHERE job=? AND roll=?", job["id"], n)):
                raise Problem("This roll is on the printer during a print. Delete it when the print ends.")
            self.run("UPDATE slots SET roll=NULL, ask=present WHERE roll=?", n)
            self.run("UPDATE slots SET prev=NULL WHERE prev=?", n)
            self.run("UPDATE rolls SET deleted=? WHERE number=?", time.time(), n)
            self._free_number(n)

    def _free_number(self, n):
        """Move a deleted roll and its prints below zero, so a new roll can have its number."""
        hidden = min(0, self.one("SELECT MIN(number) m FROM rolls")["m"]) - 1
        self.run("UPDATE rolls SET number=?, was=? WHERE number=?", hidden, n, n)
        for table in ("changes", "uses"):
            self.run(f"UPDATE {table} SET roll=? WHERE roll=?", hidden, n)

    def next_number(self, sample=False):
        low, high = (SAMPLES, 2**31) if sample else (0, SAMPLES)
        return self.one("SELECT COALESCE(MAX(number),?) m FROM rolls WHERE number>? AND number<=?", low, low, high)["m"] + 1

    # ---------- slots ----------
    def assign(self, slot, n):
        with self.atomic():
            r = self.roll(n)
            n = r["number"]
            s = self.one("SELECT * FROM slots WHERE slot=?", slot)
            if not s:
                raise Problem("The printer has not reported that slot yet.")
            self.run("UPDATE slots SET roll=NULL, prev=NULL, ask=present WHERE roll=? AND slot<>?",
                     n, slot)
            self.run("UPDATE rolls SET finished=NULL WHERE number=?", n)
            # Filament used since this roll went on, before anyone answered the question.
            self.run("UPDATE uses SET roll=? WHERE roll IS NULL AND slot=? AND created>=?",
                     n, slot, s["since"])
            self.run("UPDATE slots SET roll=?, prev=NULL, ask=0 WHERE slot=?", n, slot)

    def ask_again(self, slot, now=None):
        """The person swapped a roll and the printer did not notice.
        Asking twice changes nothing: filament used since the first time must stay with the answer."""
        with self.atomic():
            self.run("UPDATE slots SET prev=COALESCE(roll,prev), roll=NULL, ask=1, since=? "
                     "WHERE slot=? AND present=1 AND ask=0", now or time.time(), slot)

    def _see_slots(self, slots, now):
        for s in slots:
            slot = s.get("slotId")
            if type(slot) is not int:
                continue
            present = s.get("hasFilament") is True
            material = str(s.get("materialName") or "")
            color = str(s.get("materialColor") or "")
            old = self.one("SELECT * FROM slots WHERE slot=?", slot)
            if not old:
                self.run("INSERT INTO slots VALUES(?,?,?,?,?,?,?,?)",
                         slot, None, None, present, material, color, int(present), now)
                continue
            if not present:
                # One missing reading can be a glitch, two in a row is a roll coming off.
                self.absent[slot] = self.absent.get(slot, 0) + 1
                if old["present"] and self.absent[slot] >= 2:
                    self.run("UPDATE slots SET present=0, prev=COALESCE(roll,prev), roll=NULL, "
                             "ask=0, since=? WHERE slot=?", now, slot)
                continue
            self.absent[slot] = 0
            changed = (material, color.upper()) != (old["material"], (old["hex"] or "").upper())
            if not old["present"] or (changed and not old["ask"]):
                self.run("UPDATE slots SET present=1, prev=COALESCE(roll,prev), roll=NULL, ask=1, "
                         "since=?, material=?, hex=? WHERE slot=?", now, material, color, slot)
            elif changed:
                self.run("UPDATE slots SET material=?, hex=? WHERE slot=?", material, color, slot)

    # ---------- prints ----------
    def open_job(self):
        return self.one("SELECT * FROM jobs WHERE ended IS NULL ORDER BY id DESC LIMIT 1")

    def _used(self, job):
        return self.one("SELECT COALESCE(SUM(g),0) s FROM uses WHERE job=?", job)["s"]

    def _add(self, job, slot, grams, now):
        if grams <= 0:
            return
        s = self.one("SELECT roll FROM slots WHERE slot=?", slot)
        roll = s["roll"] if s else None
        u = self.one("SELECT id FROM uses WHERE job=? AND slot=? AND roll IS ? "
                     "ORDER BY id DESC LIMIT 1", job, slot, roll)
        # An unanswered use from before the latest swap belongs to a different roll.
        if u and roll is None and s:
            u = self.one("SELECT u.id FROM uses u JOIN slots s ON s.slot=u.slot "
                         "WHERE u.id=? AND u.created>=s.since", u["id"])
        if u:
            self.run("UPDATE uses SET g=g+? WHERE id=?", grams, u["id"])
        else:
            self.run("INSERT INTO uses(job,slot,roll,g,created) VALUES(?,?,?,?,?)",
                     job, slot, roll, grams, now)

    @staticmethod
    def _heated(d):
        temps = d.get("nozzleTargetTemps") or []
        return [i + 1 for i, t in enumerate(temps) if type(t) in (int, float) and t > 0]

    def _active_slot(self, d):
        current = (d.get("matlStationInfo") or {}).get("currentSlot")
        if type(current) is int and current > 0:
            return current
        return (self._heated(d) or [0])[0]

    def _spread(self, job, meters, d, now):
        """Put meters of filament on the slots this print is using."""
        if meters <= 0:
            return
        plan = {int(k): v for k, v in json.loads(job["plan"]).items()}
        active = self._active_slot(d) if d["status"].lower() in PRINTING else 0
        if job["shared"]:
            if self.on and meters < MISSED_METERS:
                plan = {self.on: 1}
            else:  # too much for one reading: follow the split measured so far
                plan = {u["slot"]: u["g"] for u in self.rows(
                    "SELECT slot, SUM(g) g FROM uses WHERE job=? GROUP BY slot", job["id"])} or plan
        elif len(plan) == 1 and active and active not in plan:
            # A one-colour print was sent to a different slot than it was sliced for.
            plan = {active: next(iter(plan.values()))}
            self.run("UPDATE jobs SET plan=? WHERE id=?", json.dumps(plan), job["id"])
        if not plan:
            last = self.one("SELECT slot FROM uses WHERE job=? ORDER BY id DESC LIMIT 1", job["id"])
            on = self.on if d["status"] != "gone" else 0
            plan = {active or on or (last["slot"] if last else 0): 1}
        total = sum(plan.values()) or 1
        for slot, g in plan.items():
            s = self.one("SELECT material FROM slots WHERE slot=?", slot)
            self._add(job["id"], slot,
                      meters * grams_per_meter(s["material"] if s else "PLA") * g / total, now)

    def _start(self, d, plan, now, from_start, state=None):
        jid = self.run("INSERT INTO jobs(file,started,plan,from_start,state,secs,progress,shared) "
                       "VALUES(?,?,?,?,?,?,?,?)", str(d.get("printFileName") or "Unknown print"), now,
                       json.dumps(plan or {}), int(from_start), state or "printing",
                       d.get("printDuration") or 0, d.get("printProgress") or 0,
                       int(isinstance(plan, Shared)))
        return self.one("SELECT * FROM jobs WHERE id=?", jid)

    def _finish(self, job, done, now):
        job = self.one("SELECT * FROM jobs WHERE id=?", job["id"])
        plan = {int(k): v for k, v in json.loads(job["plan"]).items()}
        used = self._used(job["id"])
        if done and job["from_start"] and job["shared"] and used > 0:
            # Only the total is known: keep the measured split and make it add up.
            self.run("UPDATE uses SET g=g*? WHERE job=?", sum(plan.values()) / used, job["id"])
        elif done and job["from_start"]:
            # A finished print used what the slicer said, per colour.
            for slot, g in plan.items():
                used = self.one("SELECT COALESCE(SUM(g),0) s FROM uses WHERE job=? AND slot=?",
                                job["id"], slot)["s"]
                if used > 0:
                    self.run("UPDATE uses SET g=g*? WHERE job=? AND slot=?",
                             g / used, job["id"], slot)
                else:
                    self._add(job["id"], slot, g, now)
        self.run("UPDATE jobs SET ended=?, state=?, progress=? WHERE id=?", now,
                 "done" if done else "stopped", 1 if done else job["progress"], job["id"])

    def _missed(self, meters, d, plan, now):
        """Filament went through the printer while this app was closed."""
        if meters < MISSED_METERS:
            return
        expected = sum((plan or {}).values()) / grams_per_meter("PLA")
        fits = expected and 0.85 < meters / expected < 1.15
        job = self._start({**d, "printFileName": d.get("printFileName") if fits else
                           "Printed while the tracker was closed"}, plan if fits else {}, now, False)
        self._spread(job, meters, {"status": "gone"}, now)
        self.run("UPDATE jobs SET ended=?, state='missed', progress=1 WHERE id=?", now, job["id"])

    def _close_after_gap(self, job, meters, d, now):
        """Finish a print whose end was not seen. Returns the meters it cannot explain."""
        planned = sum(json.loads(job["plan"]).values())
        per_m = grams_per_meter("PLA")
        spare = 0
        if planned and job["from_start"]:
            room = max(0, planned * 1.1 - self._used(job["id"])) / per_m
            spare = max(0, meters - room)
            if spare < MISSED_METERS:
                spare = 0
        self._spread(job, meters - spare, {"status": "closing"}, now)
        used = self._used(job["id"])
        # A print the printer says was canceled never counts as finished, however far it got.
        canceled = job["state"] == "stopped" or (d["status"].lower().startswith("cancel")
                                                 and (d.get("printFileName") or job["file"]) == job["file"])
        done = not canceled and ((d["status"].lower() == "completed" and d.get("printFileName") == job["file"])
                                 or job["progress"] >= 0.99 or (planned and job["from_start"] and used >= planned * 0.93))
        self._finish(job, bool(done), now)
        return spare

    def observe(self, d, plan_for=lambda name: {}, now=None):
        """Take in one reading of the printer. plan_for(name) gives {slot: grams}."""
        now = now or time.time()
        status = d["status"].lower()
        name = d.get("printFileName") or ""
        with self.atomic():
            meter, last, last_ts = d.get("cumulativeFilament"), self.get("meter"), self.get("ts")
            known = type(meter) in (int, float) and last is not None and meter >= last
            meters = meter - last if known else 0
            gap = last_ts is None or now - last_ts > GAP_SECONDS
            job = self.open_job()
            running = status in PRINTING and name
            secs, progress = d.get("printDuration") or 0, d.get("printProgress") or 0

            if running:
                slot = (d.get("matlStationInfo") or {}).get("currentSlot")
                same = job and job["file"] == name and (
                    secs >= job["secs"] - 30 or self._used(job["id"]) < 1)
                if job and not same:
                    meters = self._close_after_gap(job, meters, d, now)
                if not same:
                    # Slots first, so a new print starts on the rolls that are on now.
                    self._see_slots((d.get("matlStationInfo") or {}).get("slotInfos") or [], now)
                    plan = plan_for(name) or {}
                    fresh = progress < 0.02
                    if last is not None and gap and meters >= MISSED_METERS:
                        expected = sum(plan.values()) * progress / grams_per_meter("PLA")
                        if fresh or (expected and meters - expected * 1.3 > MISSED_METERS):
                            self._missed(meters - expected, {}, {}, now)
                            meters = expected
                    job = self._start(d, plan, now, fresh or (known and gap))
                    self.on = 0
                elif progress < 0.02 and not job["from_start"] and self._used(job["id"]) < 1:
                    # The first reading still showed the last print's progress. This one is just starting.
                    self.run("UPDATE jobs SET from_start=1 WHERE id=?", job["id"])
                if type(slot) is int and slot > 0:
                    self.on = slot
                self._spread(job, meters, d, now)
                self.run("UPDATE jobs SET secs=?, progress=?, state=? WHERE id=?", secs, progress,
                         "paused" if status.startswith("paus") else "printing", job["id"])
            elif job and status not in HOLD:
                spare = self._close_after_gap(job, meters, d, now)
                self._missed(spare, d, {}, now)
            elif job:
                self._spread(job, meters, d, now)
                if status.startswith("cancel"):
                    self.run("UPDATE jobs SET state='stopped' WHERE id=?", job["id"])
            elif gap and last is not None:
                self._missed(meters, d, plan_for(name) if name else {}, now)

            self._see_slots((d.get("matlStationInfo") or {}).get("slotInfos") or [], now)
            if type(meter) in (int, float):
                self.put("meter", meter)
            self.put("ts", now)

    def move_use(self, use, n):
        with self.atomic():
            n = self.roll(n)["number"]
            if not self.one("SELECT 1 FROM uses WHERE id=?", use):
                raise Problem("That print line no longer exists.")
            self.run("UPDATE uses SET roll=? WHERE id=?", n, use)

    def set_use(self, use, grams):
        with self.atomic():
            grams = number(grams, "Grams used")
            u = self.one("SELECT j.ended FROM uses u JOIN jobs j ON j.id=u.job WHERE u.id=?", use)
            if not u:
                raise Problem("That print line no longer exists.")
            if u["ended"] is None:
                raise Problem("Wait until this print ends, then correct it.")
            self.run("UPDATE uses SET g=? WHERE id=?", grams, use)

    def void_job(self, job, void):
        self.run("UPDATE jobs SET void=? WHERE id=?", int(bool(void)), job)

    # ---------- everything the screen needs ----------
    def view(self):
        with self.lock:
            rolls = self.rows("SELECT * FROM rolls ORDER BY number")
            slots = self.rows("SELECT * FROM slots ORDER BY slot")
            where = {s["roll"]: s["slot"] for s in slots if s["roll"]}
            for r in rolls:
                r["temps"] = json.loads(r["temps"] or "[]")
                r["left"] = round(self.left(r["number"]), 1)
                r["slot"] = where.get(r["number"])
                r["low"] = not r["finished"] and r["left"] <= (r["low_g"] or 0)
            price = {r["number"]: (r["price"] or 0) / r["full_g"] for r in rolls}
            gone = {r["number"]: r["was"] for r in rolls if r["deleted"]}
            rolls = [r for r in rolls if not r["deleted"]]
            jobs = self.rows("SELECT * FROM jobs ORDER BY id DESC LIMIT 300")
            uses = {}
            for u in self.rows("SELECT * FROM uses ORDER BY id"):
                uses.setdefault(u["job"], []).append(u)
            for j in jobs:
                j["plan"] = json.loads(j["plan"])
                j["uses"] = uses.get(j["id"], [])
                j["g"] = sum(u["g"] for u in j["uses"])
                j["cost"] = sum(u["g"] * price.get(u["roll"], 0) for u in j["uses"])
            warnings = []
            left = {r["number"]: r["left"] for r in rolls}
            current = next((j for j in jobs if j["ended"] is None), None)
            if current:
                share = max(0, 1 - current["progress"])
                total = sum(current["plan"].values())
                rest = max(0, total - current["g"]) if current["from_start"] else total * share
                for slot, g in current["plan"].items():
                    used = sum(u["g"] for u in current["uses"] if u["slot"] == int(slot))
                    need = max(0, g - used) if current["from_start"] else g * share
                    n = next((s["roll"] for s in slots if s["slot"] == int(slot)), None)
                    if n and current["shared"]:
                        if rest > left[n]:
                            warnings.append(f"{name(n)} may run out. It has {max(0, left[n]):.0f} g left and this "
                                            f"print needs about {rest:.0f} g more across all its colors.")
                    elif n and need > left[n]:
                        warnings.append(f"{name(n)} has {max(0, left[n]):.0f} g left and this print "
                                        f"still needs about {need:.0f} g. Have another roll ready.")
            return {"rolls": rolls, "next": self.next_number(), "next_sample": self.next_number(True), "gone": gone, "slots": slots, "jobs": jobs, "warnings": warnings,
                    "changes": self.rows("SELECT * FROM changes WHERE roll>0 ORDER BY id DESC")}


class _Atomic:
    """Nested-safe transaction: only the outermost block commits."""

    def __init__(self, tracker):
        self.t = tracker

    def __enter__(self):
        self.t.lock.acquire()
        self.outer = not self.t.db.in_transaction
        if self.outer:
            self.t.db.execute("BEGIN")

    def __exit__(self, kind, *_):
        try:
            if self.outer:
                self.t.db.execute("ROLLBACK" if kind else "COMMIT")
        finally:
            self.t.lock.release()
