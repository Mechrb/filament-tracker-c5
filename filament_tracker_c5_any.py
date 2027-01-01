# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Filament Tracker for Creator 5 Pro"
# description = "Numbered filament rolls for the Flashforge Creator 5 Pro. Shows what is left on each roll after every print."
# author = "Mechrb79"
# version = "1.1.1"
# ///
"""Filament Tracker for the Flashforge Creator 5 Pro.

Only reads from the printer, never sends it a command. Rolls, prints and the printer's connection
details are kept on this computer and go nowhere but to the printer itself.

Copyright (c) 2026 Mechrb79. MIT License: free to use, change and share with this notice kept.
Provided as is, without warranty of any kind.
"""
import csv
import http.client
import ipaddress
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.request
import uuid

import orca

VERSION = "1.1.1"
POLL_SECONDS = 5

# ==================== rolls and prints ====================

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
            self.t.db.execute("BEGIN IMMEDIATE")

    def __exit__(self, kind, *_):
        try:
            if self.outer:
                self.t.db.execute("ROLLBACK" if kind else "COMMIT")
        finally:
            self.t.lock.release()


# ==================== the plugin ====================

SETTINGS_FIELDS = ("host", "serial", "check_code")
NEIGHBOUR = ("flashforge-c5", "settings.json")   # the FlashForge Creator 5 Device Tab plugin


class Offline(Exception):
    """A message about the connection that holds no address or code."""


def data_home():
    """A folder beside orca_plugins, because Orca replaces the plugin's own folder on an update."""
    path = os.path.dirname(os.path.abspath(__file__))
    while True:
        parent, leaf = os.path.split(path)
        if leaf == "orca_plugins":
            return os.path.join(parent, "orca_plugin_data", "filament-tracker")
        if not parent or parent == path:
            return os.path.join(os.path.dirname(os.path.abspath(__file__)), "filament-tracker")
        path = parent


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path, data):
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(path + ".tmp", path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def clean_connection(c):
    try:
        host = ipaddress.IPv4Address(str(c.get("host") or "").strip())
    except ValueError:
        raise Problem("Enter the printer's IP address, such as 192.168.1.50.") from None
    if not host.is_private or host.is_loopback or host.is_unspecified:
        raise Problem("That address is not on a home network. Check it on the printer's screen.")
    out = {"host": str(host)}
    for key, label in (("serial", "serial number"), ("check_code", "access code")):
        out[key] = str(c.get(key) or "").strip()
        if not re.fullmatch(r"[!-~]{1,128}", out[key]):
            raise Problem(f"Enter the {label} shown on the printer.")
    return out


class Printer:
    """Read-only: asks for the status and the file list, nothing else."""

    def __init__(self, connection):
        self.c = connection
        self.files, self.files_at = [], 0
        # No proxy: the access code must only ever go straight to the printer.
        self.web = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def ask(self, what, timeout=10):
        body = json.dumps({"serialNumber": self.c["serial"], "checkCode": self.c["check_code"]})
        request = urllib.request.Request(f"http://{self.c['host']}:8898/{what}", body.encode(),
                                         {"Content-Type": "application/json"})
        try:
            with self.web.open(request, timeout=timeout) as r:
                reply = json.loads(r.read(8_000_000))
        except PermissionError:
            raise Offline("OrcaSlicer blocked the connection. Try again and choose Yes when it asks.") from None
        except (OSError, http.client.HTTPException, ValueError):
            raise Offline("Can't reach the printer. Check that it is on and on the same network.") from None
        if not isinstance(reply, dict) or reply.get("code") != 0:
            raise Offline("The printer refused the connection. Check the serial number and access code, "
                          "and that LAN-only mode is on.")
        return reply

    def detail(self, timeout=10):
        d = self.ask("detail", timeout).get("detail")
        if not isinstance(d, dict) or not isinstance(d.get("status"), str):
            raise Offline("The printer sent an answer that could not be read.")
        return d

    def refresh_files(self):
        files = []
        for f in self.ask("gcodeList").get("gcodeListDetail") or []:
            try:
                plan = {}
                for t in f.get("gcodeToolDatas") or []:
                    slot = int(t.get("slotId") or t["toolId"] + 1)
                    plan[slot] = plan.get(slot, 0) + float(t["filamentWeight"])
                total = float(f.get("totalFilamentWeight") or 0)
                if 0 < total * 1.05 < sum(plan.values()):
                    # The printer repeated the whole print's weight for every color.
                    plan = Shared({slot: total / len(plan) for slot in plan})
                files.append({"name": str(f["gcodeFileName"]), "secs": f.get("printingTime") or 0,
                              "plan": plan if sum(plan.values()) > 0 else {},
                              "shared": isinstance(plan, Shared)})
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        self.files, self.files_at = files, time.time()

    def plan_for(self, name):
        return next((f["plan"] for f in self.files if f["name"] == name), {})


class Service:
    """Watches the printer in the background and answers the page."""

    def __init__(self, home):
        self.home = home
        os.makedirs(home, exist_ok=True)
        self.settings_path = os.path.join(home, "settings.json")
        self.tracker = Tracker(os.path.join(home, "filament.db"))
        self.token = uuid.uuid4().hex
        self.wake = threading.Event()
        self.thread = None
        self.stopped = False
        self.live = {"online": False, "message": "Connecting to the printer."}
        self.printer = None
        self.load_connection()

    def load_connection(self):
        try:
            self.printer = Printer(clean_connection(read_json(self.settings_path)))
        except Problem:
            self.printer = None

    # ---------- background ----------
    def start(self):
        if self.stopped or (self.thread and self.thread.is_alive()):
            return
        # A plugin that is reloaded can leave its old thread behind: the newest one wins.
        sys._filament_tracker_c5 = self.token
        thread = threading.Thread(target=self.poll, name="filament-tracker", daemon=True)
        thread.start()
        self.thread = thread

    def stop(self):
        self.stopped = True
        self.wake.set()

    def leading(self, now):
        """Only one OrcaSlicer window may count, or filament would be counted twice."""
        with self.tracker.atomic():
            lease = self.tracker.get("lease") or {}
            # Slightly negative is normal: the other window can renew while this one waits its turn.
            if lease.get("by") != self.token and -60 < now - lease.get("ts", 0) < 25:
                return False
            self.tracker.put("lease", {"by": self.token, "ts": now})
            return True

    def poll(self):
        while not self.stopped and getattr(sys, "_filament_tracker_c5", None) == self.token:
            try:
                self.step()
            except Offline as e:
                self.live = {"online": False, "message": str(e)}
            except Exception as e:  # keep tracking; the type alone holds nothing private
                self.live = {"online": False,
                             "message": f"Tracking hit a problem ({type(e).__name__}). Retrying."}
            self.wake.wait(POLL_SECONDS)
            self.wake.clear()
        try:
            with self.tracker.atomic():
                if (self.tracker.get("lease") or {}).get("by") == self.token:
                    self.tracker.put("lease", {})
        except sqlite3.Error:
            pass

    def step(self):
        printer = self.printer
        if not printer:
            self.live = {"online": False, "message": "Connect your printer in Settings."}
            return
        # Everything slow happens before the database is locked, so the page never waits on the network.
        d = printer.detail()
        name = d.get("printFileName") or ""
        job = self.tracker.open_job()
        if time.time() - printer.files_at > 60 or (name and (not job or job["file"] != name)
                                                   and (time.time() - printer.files_at > 4
                                                        or not printer.plan_for(name))):
            try:
                printer.refresh_files()
            except Offline:
                pass
        if self.printer is not printer or not self.leading(time.time()):
            pass  # another window is counting; still show the printer's state
        else:
            self.tracker.observe(d, printer.plan_for)
            self.backup()
        done, secs = d.get("printProgress") or 0, d.get("printDuration") or 0
        self.live = {"online": True, "status": d["status"].lower(), "file": name, "progress": done,
                     # The printer's own estimatedTime is really elapsed time.
                     "remaining": secs * (1 - done) / done if done > 0.05 else 0}

    def backup(self):
        folder = os.path.join(self.home, "backups")
        target = os.path.join(folder, time.strftime("filament-%Y-%m-%d.db"))
        if os.path.exists(target):
            return
        os.makedirs(folder, exist_ok=True)
        with self.tracker.lock:
            copy = sqlite3.connect(target)
            try:
                self.tracker.db.backup(copy)
            finally:
                copy.close()
        for old in sorted(f for f in os.listdir(folder) if re.fullmatch(r"filament-[\d-]+\.db", f))[:-14]:
            os.remove(os.path.join(folder, old))

    # ---------- page ----------
    def neighbour(self):
        return os.path.join(os.path.dirname(self.home), *NEIGHBOUR)

    @staticmethod
    def desktop_version():
        return os.path.join(os.path.expanduser("~"), "FilamentTracker", "filament.db")

    def state(self):
        saved = self.printer.c if self.printer else {}
        view = self.tracker.view()
        return {**view, "printer": self.live, "files": self.printer.files if self.printer else [],
                # The serial number and access code never go back to the page, so screenshots are safe.
                "setup": {"ready": bool(self.printer), "host": saved.get("host", ""), "neighbour": os.path.exists(self.neighbour()),
                          "desktop": not view["rolls"] and not view["gone"] and os.path.exists(self.desktop_version())},
                "version": VERSION}

    def connect(self, c):
        """Runs on Orca's main thread on purpose: that is where Orca can ask for permission."""
        old = read_json(self.settings_path)
        c = {**c, "serial": c.get("serial") or old.get("serial")}
        if not c.get("check_code") and c["serial"] == old.get("serial"):
            c = {**c, "check_code": old.get("check_code")}
        c = clean_connection(c)
        printer = Printer(c)
        try:
            d = printer.detail(timeout=6)
        except Offline as e:
            raise Problem(str(e)) from None
        model = str(d.get("model") or "")
        if not model.lower().startswith("creator 5"):
            raise Problem("This plugin is made for the Flashforge Creator 5 Pro. "
                          f"The printer at that address says it is a {model or 'different model'}.")
        with self.tracker.atomic():
            if old.get("serial") and old["serial"] != c["serial"]:
                # Another machine: its counter and slots mean nothing for the old one.
                self.tracker.run("DELETE FROM kv WHERE k IN ('meter','ts')")
                self.tracker.run("DELETE FROM slots")
                self.tracker.run("UPDATE jobs SET ended=?, state='stopped' WHERE ended IS NULL", time.time())
            write_json(self.settings_path, c)
            self.printer = printer
        self.live = {"online": False, "message": "Connecting to the printer."}
        self.wake.set()

    def connect_like_neighbour(self):
        s = read_json(self.neighbour())
        printers = [p for p in s.get("printers") or [] if isinstance(p, dict) and p.get("host")]
        pick = next((p for p in printers if str(p.get("id")) == str(s.get("active"))), None)
        self.connect(pick or (printers[0] if printers else s))

    def bring_in(self):
        """Copy rolls and prints from the stand-alone Filament Tracker."""
        if self.tracker.one("SELECT 1 FROM rolls"):
            raise Problem("There have already been rolls here, so nothing was copied.")
        copy = os.path.join(self.home, "import.db")
        try:
            with open(self.desktop_version(), "rb") as src, open(copy, "wb") as dst:
                dst.write(src.read())
            source = sqlite3.connect(copy)
            try:
                if source.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError
                tables = {n: [r[1] for r in source.execute(f"PRAGMA table_info({n})")]
                          for n in ("rolls", "changes", "slots", "jobs", "uses", "kv")}
                with self.tracker.atomic():
                    for name, columns in tables.items():
                        self.tracker.run(f"DELETE FROM {name}")
                        rows = source.execute(f"SELECT {','.join(columns)} FROM {name}").fetchall()
                        self.tracker.db.executemany(
                            f"INSERT INTO {name}({','.join(columns)}) VALUES({','.join('?' * len(columns))})", rows)
                    self.tracker.put("lease", {"by": self.token, "ts": time.time()})
            finally:
                source.close()
        except (OSError, sqlite3.Error):
            raise Problem("The rolls could not be copied. If OrcaSlicer asked for permission, "
                          "choose Yes and try again.") from None
        finally:
            if os.path.exists(copy):
                os.remove(copy)

    def save_csv(self):
        def safe(v):  # stop a spreadsheet from running text as a formula
            return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@") else v
        folder = os.path.join(os.path.expanduser("~"), "Downloads")
        if not os.path.isdir(folder):
            folder = os.path.expanduser("~")
        name = time.strftime("Filament rolls %Y-%m-%d %H.%M.%S.csv")
        try:
            with open(os.path.join(folder, name), "x", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(["Roll", "Brand", "Material", "Color", "Grams left", "Full roll g", "Slot",
                            "Price", "Nozzle C", "Nozzle C by speed", "Bed C", "Bed max C",
                            "Spool limit C", "Last dried", "Finished", "Notes"])
                for r in self.tracker.view()["rolls"]:
                    w.writerow([safe(v) for v in (
                        tag(r["number"]), r["brand"], r["material"], r["color"], r["left"], r["full_g"],
                        r["slot"] or "", r["price"], r["nozzle"],
                        "; ".join(f"{c:g}-{d:g} at {a:g}-{b:g} mm/s" for a, b, c, d in r["temps"]),
                        r["bed"], r["bed_max"], r["spool_max"], r["dried"],
                        "yes" if r["finished"] else "", r["notes"])])
        except OSError:
            raise Problem("The spreadsheet was not saved. If OrcaSlicer asked for permission, "
                          "choose Yes and try again.") from None
        return {"saved": f"Saved in {os.path.basename(folder)} as {name}"}

    def act(self, path, b):
        t = self.tracker
        slot = b.get("slot")
        if slot is not None and type(slot) is not int:
            raise Problem("Pick a slot.")
        if path == "state":
            return {}
        if path == "roll/new":
            return {"number": t.new_roll(b, slot)}
        if path == "csv":
            return self.save_csv()
        if path == "slot/assign":
            t.assign(slot, b.get("roll"))
        elif path == "slot/ask":
            t.ask_again(slot)
        elif path == "roll/edit":
            t.edit_roll(b.get("roll"), b)
        elif path == "roll/weigh":
            t.set_left(b.get("roll"), b.get("grams"), bool(b.get("on_scale")))
        elif path == "roll/use":
            t.log_use(b.get("roll"), b.get("grams"), b.get("note"))
        elif path == "roll/finish":
            t.finish_roll(b.get("roll"), bool(b.get("finished")))
        elif path == "roll/delete":
            t.delete_roll(b.get("roll"))
        elif path == "use/move":
            t.move_use(b.get("use"), b.get("roll"))
        elif path == "use/grams":
            t.set_use(b.get("use"), b.get("grams"))
        elif path == "job/void":
            t.void_job(b.get("job"), b.get("void"))
        elif path == "connect":
            self.connect(b)
        elif path == "connect/neighbour":
            self.connect_like_neighbour()
        elif path == "import":
            self.bring_in()
        else:
            raise Problem("Unknown action.")
        return {}


class FilamentTrackerPage(orca.pages.PagesPluginCapabilityBase):
    def __init__(self):
        super().__init__()
        self.service, self.trouble, self.told = None, "", set()
        self.on_load()

    def on_load(self, *args):
        """Start watching when OrcaSlicer opens, before anyone clicks the tab."""
        try:
            if self.service is None:
                self.service = Service(data_home())
            self.service.start()
            self.trouble = ""
        except Exception as e:  # never stop OrcaSlicer from loading
            self.trouble = f"Tracking could not start ({type(e).__name__}). Restart OrcaSlicer and allow the plugin."

    def on_unload(self, *args):
        if self.service:
            self.service.stop()
            self.service = None

    def get_name(self):
        return "Filament"

    def get_ui(self):
        return PAGE

    def on_message(self, m):
        if not isinstance(m, dict) or not isinstance(m.get("do"), str):
            return
        self.on_load()
        reply = {"id": m.get("id")}
        if not self.service:
            self.post_message({**reply, "error": self.trouble})
            return
        body = m.get("body") if isinstance(m.get("body"), dict) else {}
        try:
            reply.update(self.service.act(m["do"], body))
            reply["state"] = self.service.state()
        except Problem as e:
            reply["error"] = str(e)
        except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
            reply["error"] = "That could not be saved. Try again."
        self.post_message(reply)
        if "state" in reply:
            self.tell(reply["state"]["slots"])

    def tell(self, slots):
        """Say it in OrcaSlicer's own window too, in case another tab is in front."""
        for s in slots:
            key = (s["slot"], s["since"])
            if s["ask"] and key not in self.told:
                self.told.add(key)
                try:
                    ui = orca.host.ui
                    ui.push_notification(ui.NotificationLevel.RegularNotificationLevel,
                                         f"Which roll is in slot {s['slot']}? Answer in the Filament tab.")
                except Exception:
                    pass


PAGE = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Filament Tracker</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><circle cx='16' cy='16' r='15' fill='%23235a78'/><circle cx='16' cy='16' r='5' fill='white'/></svg>">
<style>
:root{
  --bench:#e6ebee; --sheet:#fafcfd; --ink:#18262f; --soft:#526570; --line:#c5d0d6;
  --act:#1d5876; --act-ink:#fff; --ask:#ffe9a8; --ask-ink:#3d2e00; --bad:#a32018; --flange:#cfd9de; --hub:#fafcfd;
  color-scheme:light dark;
}
@media (prefers-color-scheme:dark){:root:not([data-orca-theme=light]){
  --bench:#1b262d; --sheet:#24323a; --ink:#e8eff2; --soft:#a5b6bf; --line:#40525c;
  --act:#8cc6e4; --act-ink:#10222c; --ask:#4d3f13; --ask-ink:#ffeebb; --bad:#ff9d92; --flange:#3b4c56; --hub:#24323a;
}}
:root[data-orca-theme=dark]{
  --bench:#1b262d; --sheet:#24323a; --ink:#e8eff2; --soft:#a5b6bf; --line:#40525c;
  --act:#8cc6e4; --act-ink:#10222c; --ask:#4d3f13; --ask-ink:#ffeebb; --bad:#ff9d92; --flange:#3b4c56; --hub:#24323a;
color-scheme:dark}
:root[data-orca-theme=light]{color-scheme:light}
*{box-sizing:border-box}
body{margin:0;background:var(--bench);color:var(--ink);font:16px/1.45 "Segoe UI Variable Text","Segoe UI",system-ui,sans-serif}
h1,h2,h3,.num,button,.tabs{font-family:Bahnschrift,"DIN Alternate","Segoe UI",sans-serif}
h1{font-size:1.5rem;margin:0;font-weight:600}
h2{font-size:1.45rem;margin:0 0 .3rem;font-weight:600}
h3{font-size:1.1rem;margin:1.4rem 0 .4rem;font-weight:600}
main,header{max-width:1120px;margin:0 auto;padding:0 20px}
header{padding-top:20px;display:flex;flex-wrap:wrap;gap:4px 24px;align-items:baseline;justify-content:space-between}
#printer{color:var(--soft)}
.soft{color:var(--soft)} .bad{color:var(--bad);font-weight:600}
button,.btn{font-size:1rem;padding:.5rem .95rem;border-radius:6px;border:1px solid var(--act);background:var(--act);color:var(--act-ink);cursor:pointer;text-decoration:none;display:inline-block}
button.quiet,.btn.quiet{background:transparent;color:var(--act)}
button.link{border:0;background:none;color:var(--act);padding:.2rem 0;text-decoration:underline;text-underline-offset:3px}
:focus-visible{outline:3px solid var(--act);outline-offset:2px}
input,select,textarea{font:inherit;color:var(--ink);background:var(--sheet);border:1px solid var(--soft);border-radius:6px;padding:.45rem .6rem;width:100%}
input[type=color]{padding:3px;height:2.6rem} input[type=checkbox]{width:auto}
.hex{font-size:.92rem} .hex>span{display:block;margin-bottom:3px} .hex>div{display:flex;gap:6px} .hex input[type=color]{width:48px;flex:none;height:auto} .hex input[type=text]{min-width:0}
label{display:block;font-size:.92rem} label>span{display:block;margin-bottom:3px}

#warn p{background:var(--ask);color:var(--ask-ink);padding:.7rem 1rem;border-radius:6px;margin:14px 0 0}
#rack{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin:22px 0 30px}
.slot{padding:10px 8px 14px;text-align:center;border-radius:10px;min-width:0}
.slot.asking{background:var(--ask);color:var(--ask-ink)} .slot.asking .soft{color:inherit}
.slot svg{width:min(100%,190px);display:block;margin:4px auto 8px}
.slot .g{font:600 1.7rem/1.1 Bahnschrift,"Segoe UI",sans-serif}
.slot p{margin:.15rem 0;overflow-wrap:anywhere}
.slot button{margin-top:.5rem}
.slot.asking button{background:var(--ask-ink);color:var(--ask);border-color:var(--ask-ink)}
@media (max-width:760px){#rack{grid-template-columns:1fr 1fr}}

.tabs{display:flex;gap:4px;flex-wrap:wrap}
.tabs button{background:transparent;color:var(--ink);border-color:transparent;border-radius:8px 8px 0 0}
.tabs button[aria-selected=true]{background:var(--sheet)}
#panel{background:var(--sheet);border-radius:0 10px 10px 10px;padding:20px;margin-bottom:40px}
.bar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:12px}
.bar input{max-width:300px}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%} th{text-align:left;font-weight:600;color:var(--soft);font-size:.92rem}
th,td{padding:.55rem .6rem;border-bottom:1px solid var(--line);vertical-align:top}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.dot{display:inline-block;width:1em;height:1em;border-radius:50%;border:1px solid var(--soft);vertical-align:-.12em;margin-right:.45em}
tr.void td{text-decoration:line-through;color:var(--soft)} tr.void td:last-child{text-decoration:none}

dialog{border:0;border-radius:12px;padding:24px;width:min(640px,calc(100vw - 24px));max-height:92vh;background:var(--sheet);color:var(--ink)}
dialog::backdrop{background:rgba(15,28,36,.6)}
.choice{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:18px 0}
.choice button{padding:1.3rem 1rem;font-size:1.2rem}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:14px 0}
.wide{grid-column:1/-1}
.speed{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:8px} .speed input{width:5.2rem}
.big{font:600 2.4rem/1 Bahnschrift,sans-serif;max-width:170px;text-align:center}
.row{display:flex;gap:10px;flex-wrap:wrap;margin-top:16px;align-items:center}
.head{display:flex;gap:18px;align-items:center} .head svg{width:120px;flex:none}
dl{display:grid;grid-template-columns:max-content 1fr;gap:.25rem 1rem;margin:14px 0} dt{color:var(--soft)} dd{margin:0;overflow-wrap:anywhere}
#error{min-height:1.4em;margin:.8rem 0 0}
</style>
</head>
<body>
<header><h1>Filament Tracker</h1><div id="printer" role="status">Connecting to the printer.</div></header>
<main>
  <div id="warn" role="status"></div>
  <section id="rack" aria-label="Rolls on the printer"></section>
  <div class="tabs" role="tablist"></div>
  <section id="panel" role="tabpanel"></section>
</main>
<dialog id="dlg"><div id="box"></div><p id="error" class="bad" role="alert"></p></dialog>
<script>
"use strict";
const $=s=>document.querySelector(s);
// Text always goes in as text, never as HTML, so file names and notes can't break the page.
function h(tag,attrs,...kids){
  const e=document.createElement(tag);
  for(const[k,v]of Object.entries(attrs||{})){
    if(k.startsWith("on"))e.addEventListener(k.slice(2),v);
    else if(k==="style")e.style.cssText=v;
    else if(v===true)e.setAttribute(k,"");
    else if(v!==false&&v!=null)e.setAttribute(k,v);
  }
  e.append(...kids.flat().filter(k=>k!=null&&k!==false));return e;
}
const g=n=>Math.max(0,Math.round(n)).toLocaleString()+" g";
const g1=n=>(n<10?n.toFixed(1):Math.round(n).toLocaleString())+" g";
const money=n=>n?"$"+n.toFixed(2):"";
const when=t=>new Date(t*1000).toLocaleString([], {month:"short",day:"numeric",hour:"numeric",minute:"2-digit"});
const okHex=c=>/^#[0-9a-f]{6}$/i.test(c||"")?c:"#888888";
const dot=c=>h("span",{class:"dot",style:"background:"+okHex(c)});
const title=r=>[r.brand,r.color,r.material].filter(Boolean).join(" ")||"No details yet";
const byNo=n=>S.rolls.find(r=>r.number===n);
// Samples are kept from a million up and shown as S1, S2, so they never use up roll numbers.
const SAMPLES=1e6,isSample=n=>n>SAMPLES,tag=n=>isSample(n)?"S"+(n-SAMPLES):String(n);
const kind=n=>isSample(n)?"sample":"roll",low=n=>kind(n)+" "+tag(n),name=n=>(isSample(n)?"Sample ":"Roll ")+tag(n);
const toNo=t=>{const m=/^#?\s*(s?)\s*(\d+)$/i.exec(String(t).trim());return m?+m[2]+(m[1]?SAMPLES:0):NaN};
const niceFile=f=>f.replace(/(\.gcode)?(\.3mf)?$/i,"").replace(/_/g," ");
const dur=s=>{const m=Math.round(s/60);return m<60?m+" min":Math.floor(m/60)+" h "+m%60+" min"};
let S=null,first=true,tab="Rolls",find="",showDone=false;

const waiting=new Map();let nextId=1;
orca.onMessage(m=>{const w=m&&waiting.get(m.id);if(!w)return;waiting.delete(m.id);clearTimeout(w.timer);m.error?w.no(Error(m.error)):w.yes(m)});
function ask(what,body){return new Promise((yes,no)=>{
  const id=nextId++;waiting.set(id,{yes,no,timer:setTimeout(()=>{waiting.delete(id);no(Error("OrcaSlicer did not answer. Try again."))},45000)});
  orca.postMessage({id,do:what,body:body||{}});
})}
async function post(path,body){const r=await ask(path,body);show(r.state);return r}
const act=fn=>async ev=>{ev&&ev.preventDefault();$("#error").textContent="";try{await fn()}catch(e){if(!$("#dlg").open)open(h("h2",{},"That didn't work"),h("div",{class:"row"},closeBtn("Close")));$("#error").textContent=e.message}};
function open(...kids){$("#error").textContent="";$("#box").replaceChildren(...kids.flat().filter(k=>k!=null&&k!==false));if(!$("#dlg").open)$("#dlg").showModal()}
const close=()=>$("#dlg").close();
const closeBtn=t=>h("button",{class:"quiet",type:"button",onclick:close},t||"Cancel");

// The wound filament shrinks toward the hub the way it does on a real spool.
function spool(num,frac,color,note){
  if(typeof num==="number")num=tag(num);
  const NS="http://www.w3.org/2000/svg",s=document.createElementNS(NS,"svg");
  s.setAttribute("viewBox","0 0 200 200");s.setAttribute("role","img");s.setAttribute("aria-label",note);
  const add=(t,a,txt)=>{const e=document.createElementNS(NS,t);for(const k in a)e.setAttribute(k,a[k]);if(txt!=null)e.textContent=txt;s.append(e)};
  const hub=40,full=88,f=Math.min(1,Math.max(0,frac)),r=Math.sqrt(hub*hub+f*(full*full-hub*hub));
  add("circle",{cx:100,cy:100,r:97,fill:"var(--flange)"});
  if(f>0){add("circle",{cx:100,cy:100,r,fill:okHex(color),stroke:"var(--soft)","stroke-width":1});
    for(let q=hub+7;q<r-2;q+=7)add("circle",{cx:100,cy:100,r:q,fill:"none",stroke:"#000","stroke-opacity":.13})}
  add("circle",{cx:100,cy:100,r:full,fill:"none",stroke:"var(--soft)","stroke-width":1,"stroke-dasharray":"2 5"});
  add("circle",{cx:100,cy:100,r:hub,fill:"var(--hub)",stroke:"var(--soft)"});
  add("text",{x:100,y:100,"text-anchor":"middle","dominant-baseline":"central",fill:"var(--ink)","font-family":"Bahnschrift,Segoe UI,sans-serif","font-weight":600,"font-size":String(num).length>2?34:46},num);
  return s;
}

function rack(){
  if(!S.setup.ready&&!S.slots.length)return $("#rack").replaceChildren();
  $("#rack").replaceChildren(...S.slots.map(s=>{
    const r=s.roll&&byNo(s.roll);
    if(r)return h("div",{class:"slot"},h("div",{class:"soft"},"Slot "+s.slot),
      spool(r.number,r.left/r.full_g,r.hex,`${name(r.number)}, ${g(r.left)} left`),
      h("div",{class:"g"},g(r.left)),h("p",{},title(r)),r.low&&h("p",{class:"bad"},"Running low"),
      h("button",{class:"link",onclick:()=>rollDlg(r.number)},"Details"),"\u2003",
      h("button",{class:"link",onclick:act(async()=>{await post("slot/ask",{slot:s.slot});if(S.slots.find(x=>x.slot===s.slot)?.ask)askDlg(s.slot)})},"Swap roll"));
    if(s.present)return h("div",{class:"slot asking"},h("div",{},"Slot "+s.slot),
      spool("?",1,s.hex,"Unknown roll"),h("p",{},"Which roll is this?"),h("p",{},s.material),
      h("button",{onclick:()=>askDlg(s.slot)},"Tell me the roll"));
    return h("div",{class:"slot"},h("div",{class:"soft"},"Slot "+s.slot),spool("–",0,"","Empty slot"),h("p",{class:"soft"},"Nothing loaded"));
  }));
}

// ---- loading a roll: new or assigned? ----
function askDlg(slot){
  const s=S.slots.find(x=>x.slot===slot),prev=s.prev&&byNo(s.prev);
  open(h("h2",{},`Which roll is in slot ${slot}?`),h("p",{class:"soft"},dot(s.hex),"The printer has this slot set to "+(s.material||"no material")+"."),
    h("div",{class:"choice"},
      h("button",{onclick:()=>newDlg(slot)},"New roll or sample"),
      h("button",{onclick:()=>assignedDlg(slot)},"Already has a number")),
    prev&&h("p",{},h("button",{class:"link",onclick:act(async()=>{await post("slot/assign",{slot,roll:prev.number});next()})},`It's still ${low(prev.number)}, ${title(prev)}`)),
    h("div",{class:"row"},closeBtn("Answer later")));
}
function next(){const s=S.slots.find(x=>x.ask);s?askDlg(s.slot):close()}
function assignedDlg(slot){
  const s=S.slots.find(x=>x.slot===slot),out=h("div",{style:"min-height:130px;margin-top:14px"});
  const inp=h("input",{class:"big",autocomplete:"off","aria-label":"Roll number",oninput:show});
  function show(){
    $("#error").textContent="";
    const n=toNo(inp.value),r=byNo(n);out.replaceChildren();
    if(!inp.value)return;
    if(!r)return out.append(h("p",{},`Nothing here has the number ${inp.value}. Check the label. Samples start with S, such as S1.`));
    const diff=s.material&&r.material&&baseType(s.material)!==baseType(r.material);
    out.append(h("div",{class:"head"},spool(r.number,r.left/r.full_g,r.hex,name(r.number)),h("div",{},h("strong",{},title(r)),h("div",{},g(r.left)+" left"),
      r.slot&&r.slot!==slot&&h("div",{class:"bad"},`This ${kind(n)} is recorded in slot ${r.slot}. It will move here.`),
      diff&&h("div",{class:"bad"},`This ${kind(n)} is ${r.material}, but the printer has the slot set to ${s.material}.`))));
  }
  open(h("form",{onsubmit:act(async()=>{await post("slot/assign",{slot,roll:inp.value});next()})},
    h("h2",{},"What number is on the label?"),h("div",{style:"margin-top:14px"},inp),out,
    h("div",{class:"row"},h("button",{},"Load it"),h("button",{class:"quiet",type:"button",onclick:()=>askDlg(slot)},"Back"))));
  inp.focus();
}
const FIELDS=[["brand","Brand","text"],["material","Material","pick"],["color","Color name","text"],["hex","Color","color"],
  ["full_g","Full roll holds (g)","number"],["left","Left on it now (g)","number"],["spool_g","Empty spool weighs (g)","number"],["price","Price paid ($)","number"],
  ["nozzle","Nozzle temp (°C)","number"],["bed","Bed temp (°C)","number"],["bed_max","Highest bed temp (°C)","number"],["spool_max","Spool heat limit (°C)","number"],["low_g","Warn me at (g)","number"],["dried","Last dried","date"]];
// A swatch to click and a box to type or paste a code into. Each updates the other.
function hexField(value){
  const pick=h("input",{name:"hex",type:"color",value:okHex(value),"aria-label":"Pick a color"});
  const code=h("input",{type:"text",value:okHex(value).toUpperCase(),maxlength:9,spellcheck:"false",autocomplete:"off","aria-label":"Color hex code"});
  code.addEventListener("input",()=>{
    let c=code.value.trim().replace(/^#/,"");
    if(/^[0-9a-f]{3}$/i.test(c))c=[...c].map(x=>x+x).join("");
    const ok=/^[0-9a-f]{6}$/i.test(c);
    code.setCustomValidity(ok?"":"Enter a 6-character hex code, such as #7A6A5F.");
    if(ok)pick.value="#"+c.toLowerCase();
  });
  pick.addEventListener("input",()=>{code.value=pick.value.toUpperCase();code.setCustomValidity("")});
  return h("div",{class:"hex"},h("span",{},"Color (hex code)"),h("div",{},pick,code));
}
// Every type OrcaSlicer 2.5.4 knows, plus names shops commonly use.
const MATERIALS={
  "PLA":"PLA,PLA+,PLA Matte,PLA Silk,PLA High Speed,PLA Wood,PLA Glow,PLA-CF,PLA-AERO",
  "PETG and PET":"PETG,PETG Matte,PETG High Speed,PETG-CF,PETG-GF,PCTG,PET,PET-CF,PET-GF,CoPE",
  "ABS and ASA":"ABS,ABS-CF,ABS-GF,ASA,ASA-CF,ASA-GF,ASA-AERO",
  "Flexible":"TPU,TPU High Speed,TPE,TPS,PEBA,FLEX,EVA,SBS",
  "Support":"PVA,BVOH,HIPS",
  "Nylon":"PA,PA-CF,PA-GF,PA6,PA6-CF,PA6-GF,PA11,PA11-CF,PA11-GF,PA12,PA12-CF,PA12-GF,PAHT,PAHT-CF,PAHT-GF,PPA,PPA-CF,PPA-GF",
  "Polycarbonate":"PC,PC-ABS,PC-CF,PC-PBT",
  "PP and PE":"PP,PP-CF,PP-GF,PE,PE-CF,PE-GF",
  "Very high temperature":"PPS,PPS-CF,PPSU,PSU,PES,PEEK,PEEK-CF,PEEK-GF,PEKK,PEKK-CF,PEI-1010,PEI-1010-CF,PEI-1010-GF,PEI-9085,PEI-9085-CF,PEI-9085-GF,PI,TPI",
  "Less common":"PCL,PHA,POM,PVB,PVDF"
};
const baseType=m=>(m||"").toUpperCase().split(/[^A-Z0-9]/)[0];
function materialField(value){
  value=value||"";
  const all=Object.values(MATERIALS).flatMap(t=>t.split(",")),known=all.find(m=>m.toUpperCase()===value.toUpperCase());
  // Names already on a roll or sent by the printer stay available, even if they aren't in the list.
  const mine=[...new Set([...S.rolls.map(r=>r.material),known?"":value])].filter(m=>m&&!all.includes(m));
  const opt=m=>h("option",{value:m,selected:m===(known||value)},m);
  const own=h("input",{type:"text",maxlength:80,placeholder:"Type the material","aria-label":"Material name",style:"margin-top:6px",hidden:true});
  const pick=h("select",{name:"material",onchange:()=>{
      const other=pick.value==="other:";own.hidden=!other;own.required=other;
      if(other){pick.removeAttribute("name");own.name="material";own.focus()}else{pick.name="material";own.removeAttribute("name")}
    }},!value&&h("option",{value:"",selected:true},"Not set"),mine.length>0&&h("optgroup",{label:"Yours"},mine.map(opt)),
    Object.entries(MATERIALS).map(([k,t])=>h("optgroup",{label:k},t.split(",").map(opt))),h("option",{value:"other:"},"Not listed, type it in"));
  return h("div",{},h("label",{},h("span",{},"Material"),pick),own);
}
// Fast-printing filament needs a hotter nozzle, so its label lists a temp range for each speed range.
const span=(a,b)=>a===b?`${a}`:`${a}–${b}`;
function speedField(temps){
  const list=h("div",{}),add=(t=[])=>{
    const box=(i,l)=>h("input",{type:"number",min:0,step:"any",value:t[i]??"","aria-label":l});
    const row=h("div",{class:"speed"},box(0,"Speed from, mm/s"),"to",box(1,"Speed to, mm/s"),"mm/s:",box(2,"Nozzle temp from, °C"),"to",box(3,"Nozzle temp to, °C"),"°C",
      h("button",{class:"link",type:"button",onclick:()=>row.remove()},"Remove"));
    list.append(row);return row;
  };
  (temps||[]).forEach(t=>add(t));
  return h("div",{class:"wide speeds",role:"group","aria-label":"Nozzle temp by print speed"},h("div",{style:"font-size:.92rem;margin-bottom:6px"},"Nozzle temp by print speed, if the label lists it"),list,
    h("button",{class:"link",type:"button",onclick:()=>add().querySelector("input").focus()},"Add a speed range"));
}
const NOT_SAMPLE=["spool_g","spool_max","low_g"];
function fields(v,skip,sample){
  return h("div",{class:"grid"},FIELDS.filter(f=>f[0]!==skip&&!(sample&&NOT_SAMPLE.includes(f[0]))).map(f=>sample&&f[0]==="full_g"?[f[0],"Sample holds (g)",f[2]]:f).map(([k,l,t])=>k==="hex"?hexField(v.hex):k==="material"?materialField(v.material):h("label",{},h("span",{},l),
    h("input",{name:k,type:t,value:v[k]??"",min:t==="number"?0:null,step:t==="number"?"any":null,list:k==="brand"?"l-brand":null}))),
    speedField(v.temps),h("label",{class:"wide"},h("span",{},"Notes"),Object.assign(h("textarea",{name:"notes",rows:2}),{value:v.notes||""})),
    h("datalist",{id:"l-brand"},[...new Set(S.rolls.map(r=>r.brand))].filter(Boolean).map(x=>h("option",{value:x}))));
}
const read=f=>{
  const out=Object.fromEntries(new FormData(f)),s=f.querySelector(".speeds");
  if(s)out.temps=[...s.querySelectorAll(".speed")].map(r=>[...r.querySelectorAll("input")].map(i=>i.value));
  return out;
};
function newDlg(slot,like,draft){
  const sample=draft?draft.sample:!!like&&isSample(like.number);
  const s=slot&&S.slots.find(x=>x.slot===slot),num=sample?S.next_sample:S.next;
  // Switching keeps what was typed, and swaps the weight only if it was still the usual one.
  const change=to=>{if(to===sample)return;const f=read($("#box form")),usual=n=>+n===(sample?10:1000)?(to?10:1000):n;
    newDlg(slot,null,{low_g:150,...f,full_g:usual(f.full_g),left:usual(f.left),sample:to})};
  const kindBtn=(to,label)=>h("button",{type:"button",class:to===sample?"":"quiet","aria-pressed":String(to===sample),onclick:()=>change(to)},label);
  const v=draft||(like?{...like,left:like.full_g,dried:""}:{material:s?.material||"PLA",hex:okHex(s?.hex).toLowerCase(),full_g:1000,left:1000,low_g:150});
  const job=S.jobs.find(j=>!j.ended),used=s&&job?job.uses.filter(u=>u.slot===slot&&!u.roll).reduce((a,u)=>a+u.g,0):0;
  open(h("form",{onsubmit:async ev=>{ev.preventDefault();const f=read(ev.target);await act(async()=>{const r=await post("roll/new",{...f,sample,slot:slot||null});doneDlg(r.number)})()}},
    h("h2",{},`New ${kind(num)}, number ${tag(num)}`),
    h("div",{class:"row",style:"margin:0 0 14px",role:"group","aria-label":"Is this a roll or a sample?"},h("span",{},"Is this a roll or a sample?"),kindBtn(false,"Roll"),kindBtn(true,"Sample")),
    S.rolls.length>0&&h("label",{},h("span",{},"Copy details from a roll you already have"),h("select",{onchange:e=>newDlg(slot,byNo(+e.target.value))},h("option",{},"Start blank"),S.rolls.map(r=>h("option",{value:r.number,selected:like?.number===r.number},`${tag(r.number)}: ${title(r)}`)))),
    fields(v,null,sample),
    used>.5&&h("p",{class:"soft"},`About ${g1(used)} has come off since this was loaded. Enter what was on it before that, and the ${g1(used)} is taken off for you.`),
    h("div",{class:"row"},h("button",{},`Save as ${low(num)}`),h("button",{class:"quiet",type:"button",onclick:()=>slot?askDlg(slot):close()},slot?"Back":"Cancel"))));
}
function doneDlg(n){
  const r=byNo(n);
  open(h("h2",{},`This is ${low(n)}`),h("p",{},`Write ${tag(n)} on the ${isSample(n)?"sample":"spool"}. Enter it whenever you load this ${kind(n)} again.`),
    h("div",{class:"head"},spool(n,r.left/r.full_g,r.hex,name(n)),h("div",{},h("strong",{},title(r)),h("div",{},g(r.left)+" left"))),
    h("div",{class:"row"},h("button",{onclick:next},S.slots.some(s=>s.ask)?"Next slot":"Done"))); 
}
// ---- one roll, all its details ----
function rollDlg(n){
  const r=byNo(n),val=(l,v)=>v||v===0?[h("dt",{},l),h("dd",{},v)]:[];
  const log=[...S.changes.filter(c=>c.roll===n).map(c=>({t:c.ts,what:c.note,d:c.delta})),
    ...S.jobs.filter(j=>!j.void).flatMap(j=>j.uses.filter(u=>u.roll===n).map(u=>({t:j.started,what:niceFile(j.file),d:-u.g})))].sort((a,b)=>b.t-a.t);
  const grams=h("input",{type:"number",min:0,step:"any",required:true,"aria-label":"Grams"}),scale=h("input",{type:"checkbox"});
  open(h("div",{class:"head"},spool(n,r.left/r.full_g,r.hex,name(n)),h("div",{},h("h2",{},name(n)),h("div",{},title(r)),h("div",{class:r.low?"bad":""},`${g(r.left)} left of ${g(r.full_g)}`),
      h("div",{class:"soft"},r.finished?"Finished":r.slot?"In slot "+r.slot:"On the shelf"))),
    h("dl",{},val("Length left","about "+Math.max(0,Math.round(r.left/2.98))+" m (as PLA)"),val("Price",money(r.price)),val("Nozzle",r.nozzle&&r.nozzle+" °C"),val("Nozzle by speed",r.temps.length>0&&r.temps.map(([a,b,c,d])=>h("div",{},`${span(c,d)} °C at ${span(a,b)} mm/s`))),
      val("Bed",(r.bed||r.bed_max)&&(r.bed&&r.bed_max?span(r.bed,r.bed_max):r.bed||"up to "+r.bed_max)+" °C"),
      val("Spool heat limit",r.spool_max&&`Keep the spool below ${r.spool_max} °C, including in a dryer`),
      val("Empty spool",r.spool_g&&g(r.spool_g)),val("Last dried",r.dried),val("Added",when(r.created)),val("Notes",r.notes)),
    h("div",{class:"row"},h("button",{onclick:()=>editDlg(n)},"Edit details"),
      !r.slot&&h("button",{class:"quiet",onclick:act(async()=>{await post("roll/finish",{roll:n,finished:!r.finished});rollDlg(n)})},r.finished?"Not finished after all":"Mark finished"),h("button",{class:"quiet",onclick:()=>deleteDlg(n)},"Delete "+kind(n)),closeBtn("Close")),
    h("h3",{},"Correct what's left"),
    h("form",{onsubmit:act(async()=>{await post("roll/weigh",{roll:n,grams:grams.value,on_scale:scale.checked});rollDlg(n)})},
      h("div",{class:"row",style:"margin-top:0"},h("div",{style:"width:130px"},grams),"grams",h("button",{class:"quiet"},"Save weight")),
      h("label",{style:"margin-top:8px"},scale," I weighed it with the spool on")),
    h("h3",{},"History"),h("div",{class:"scroll"},h("table",{},h("tbody",{},log.slice(0,100).map(x=>h("tr",{},h("td",{class:"soft"},when(x.t)),h("td",{},x.what),h("td",{class:"n"},(x.d<0?"−":"+")+g1(Math.abs(x.d)))))))));
}
function deleteDlg(n){
  const r=byNo(n);
  open(h("h2",{},`Delete ${low(n)}?`),h("div",{class:"head"},spool(n,r.left/r.full_g,r.hex,name(n)),h("div",{},h("strong",{},title(r)),h("div",{},g(r.left)+" left"))),
    h("p",{},"Use this for one added by mistake or one you don't want to track. You can't undo it."),
    h("p",{class:"soft"},`Prints that used it stay in your history. If ${tag(n)} is written on it, cross it out, because a new ${kind(n)} may get that number.`+(r.slot?` Slot ${r.slot} will ask which roll is loaded.`:"")),
    h("div",{class:"row"},h("button",{style:"background:var(--bad);border-color:var(--bad);color:var(--sheet)",onclick:act(async()=>{await post("roll/delete",{roll:n});close()})},`Delete ${low(n)}`),
      h("button",{class:"quiet",onclick:()=>rollDlg(n)},"Keep it")));
}
function editDlg(n){
  open(h("form",{onsubmit:async ev=>{ev.preventDefault();const f=read(ev.target);await act(async()=>{await post("roll/edit",{...f,roll:n});rollDlg(n)})()}},
    h("h2",{},"Edit "+low(n)),fields(byNo(n),"left",isSample(n)),h("div",{class:"row"},h("button",{},"Save details"),h("button",{type:"button",class:"quiet",onclick:()=>rollDlg(n)},"Back"))));
}
function useDlg(j,u){
  const roll=h("input",{value:byNo(u.roll)?tag(u.roll):"",placeholder:u.roll<0?"Deleted":null,required:!(u.roll<0)}),gr=h("input",{type:"number",min:0,step:"any",value:u.g.toFixed(1),disabled:!j.ended});
  open(h("form",{onsubmit:act(async()=>{if(roll.value&&toNo(roll.value)!==u.roll)await post("use/move",{use:u.id,roll:roll.value});if(j.ended&&gr.value!==u.g.toFixed(1))await post("use/grams",{use:u.id,grams:gr.value});close()})},
    h("h2",{},niceFile(j.file)),h("p",{class:"soft"},u.slot?"Filament from slot "+u.slot:"The slot isn't known"),
    h("div",{class:"grid"},h("label",{},h("span",{},"Roll or sample number"),roll),h("label",{},h("span",{},"Grams used"),gr)),
    h("div",{class:"row"},h("button",{},"Save correction"),closeBtn())));
}

// ---- tabs ----
const STATE={done:"Finished",stopped:"Stopped early",missed:"Tracker was closed",printing:"Printing now",paused:"Paused"};
const tabs={
  "Rolls"(){
    const list=S.rolls.filter(r=>(showDone||!r.finished)&&(`${name(r.number)} ${title(r)} ${r.notes}`).toLowerCase().includes(find.toLowerCase()));
    const inUse=S.rolls.filter(r=>!r.finished&&!isSample(r.number)),bits=S.rolls.filter(r=>!r.finished&&isSample(r.number));
    const sum=(l,k)=>l.length?`${l.length} ${k}${l.length===1?"":"s"}, ${g(l.reduce((a,r)=>a+Math.max(0,r.left),0))}`:"";
    return[h("div",{class:"bar"},h("input",{id:"find",type:"search",placeholder:"Find by number, color, brand","aria-label":"Find a roll",value:find,oninput:e=>{find=e.target.value;panel();const f=$("#find");f.focus();f.setSelectionRange(find.length,find.length)}}),
        h("button",{onclick:()=>newDlg(null)},"Add a roll or sample"),h("button",{class:"quiet",onclick:act(async()=>{const r=await post("csv",{});open(h("h2",{},"Spreadsheet saved"),h("p",{},r.saved),h("div",{class:"row"},closeBtn("Close")))})},"Save as spreadsheet"),
        h("label",{},h("input",{type:"checkbox",checked:showDone,onchange:e=>{showDone=e.target.checked;panel()}})," Show finished rolls")),
      list.length?h("div",{class:"scroll"},h("table",{},h("thead",{},h("tr",{},h("th",{class:"n"},"Roll"),h("th",{},"Filament"),h("th",{},"Where"),h("th",{class:"n"},"Left"),h("th",{},""))),
        h("tbody",{},list.map(r=>h("tr",{},h("td",{class:"n"},h("strong",{},tag(r.number))),h("td",{},dot(r.hex),title(r)),h("td",{},r.finished?"Finished":r.slot?"Slot "+r.slot:"Shelf"),
          h("td",{class:"n"},g(r.left),r.low&&h("div",{class:"bad"},"Low")),h("td",{},h("button",{class:"link",onclick:()=>rollDlg(r.number)},"Details"))))))):
        h("p",{},S.rolls.length?"No rolls match.":"No rolls yet. Answer the question on each loaded slot above, or add rolls from your shelf."),
      inUse.length+bits.length>0&&h("p",{class:"soft"},[sum(inUse,"roll"),sum(bits,"sample")].filter(Boolean).join(". "))];
  },
  "Prints"(){
    if(!S.jobs.length)return[h("p",{},"Prints appear here by themselves as the printer runs them.")];
    return[h("div",{class:"scroll"},h("table",{},h("thead",{},h("tr",{},h("th",{},"Print"),h("th",{},"Filament used"),h("th",{class:"n"},"Total"),h("th",{class:"n"},"Cost"),h("th",{},""))),
      h("tbody",{},S.jobs.map(j=>h("tr",{class:j.void?"void":""},h("td",{},niceFile(j.file),h("div",{class:"soft"},`${when(j.started)}. ${STATE[j.state]||j.state}`,!j.from_start&&j.state!=="missed"?". Tracked from part-way":"")),
        h("td",{},j.uses.map(u=>h("div",{},u.roll?[dot(byNo(u.roll)?.hex),`${byNo(u.roll)?name(u.roll):name(S.gone[u.roll])+" (deleted)"}: ${g1(u.g)} `]:h("span",{class:"bad"},`Which roll? ${g1(u.g)} `),!j.void&&h("button",{class:"link",onclick:()=>useDlg(j,u)},"Correct")))),
        h("td",{class:"n"},g1(j.g)),h("td",{class:"n"},money(j.cost)),
        h("td",{},j.ended&&h("button",{class:"link",onclick:act(()=>post("job/void",{job:j.id,void:!j.void}))},j.void?"Count it":"Don't count")))))))];
  },
  "Will it fit?"(){
    return[h("p",{},"Files on the printer, checked against the rolls loaded now."),h("div",{class:"scroll"},h("table",{},h("thead",{},h("tr",{},h("th",{},"File"),h("th",{},"Needs"),h("th",{},"Enough filament?"))),
      h("tbody",{},S.files.map(f=>{
        const p=Object.entries(f.plan);let bad=[],unknown=!p.length;
        const total=p.reduce((a,[,w])=>a+w,0),on=p.map(([s])=>byNo(S.slots.find(x=>x.slot===+s)?.roll));
        if(f.shared){
          // Only the total is known: sure if every roll could do it alone, or if all of them together can't.
          const sum=on.reduce((a,r)=>a+Math.max(0,r?r.left:0),0);unknown=on.some(r=>!r||r.left<total);
          if(on.every(Boolean)&&sum<total)bad.push(`These rolls are ${g1(total-sum)} short`);
        }else for(const[s,w]of p){const r=byNo(S.slots.find(x=>x.slot===+s)?.roll);if(!r)unknown=true;else if(r.left<w)bad.push(`${name(r.number)} is ${g1(w-r.left)} short`)}
        return h("tr",{},h("td",{},niceFile(f.name),f.secs>0&&h("div",{class:"soft"},dur(f.secs))),h("td",{},f.shared?`${g1(total)} in total from slots ${p.map(([s])=>s).join(", ")}`:p.length?p.map(([s,w])=>h("div",{},`${g1(w)} from slot ${s}`)):"The file doesn't say"),
          h("td",{class:bad.length?"bad":""},bad.length?bad.join(". "):unknown?"Can't tell yet":"Yes"));}))))];
  },
  "Settings"(){
    const c=S.setup;
    return[c.desktop&&h("div",{class:"bar"},h("button",{onclick:act(()=>post("import",{}))},"Bring in my rolls"),h("span",{},"from the Filament Tracker desktop app. Close that app first, then use only this one.")),
      connectForm(),
      h("h3",{},"How it tracks"),h("p",{class:"soft"},"Tracking runs while OrcaSlicer is open. When you open it again, filament used in between is worked out from the printer's own counter. You may be asked which roll it came from."),
      h("h3",{},"Your data"),h("p",{class:"soft"},"Rolls, prints and the printer's access code are saved unencrypted on this computer, with a backup for each of the last 14 days it ran. They are only ever sent to your printer. Version "+S.version+".")];
  }
};
function connectForm(){
  const c=S.setup;
  return h("form",{onsubmit:async ev=>{ev.preventDefault();const f=read(ev.target);await act(async()=>{await post("connect",f);connected()})()}},
    h("h2",{},c.ready?"Printer connection":"Connect your Creator 5 Pro"),
    h("p",{class:"soft"},"Turn on LAN-only mode on the printer, then enter what its network screen shows. OrcaSlicer may ask if this plugin can connect to that address. Choose Yes."),
    c.neighbour&&h("p",{},h("button",{class:"quiet",type:"button",onclick:act(async()=>{await post("connect/neighbour",{});connected()})},"Use the connection from the FlashForge C5 tab")),
    h("div",{class:"grid"},h("label",{},h("span",{},"IP address"),h("input",{name:"host",value:c.host,required:true,placeholder:"192.168.1.50",autocomplete:"off"})),
      h("label",{},h("span",{},"Serial number"),h("input",{name:"serial",required:!c.ready,placeholder:c.ready?"Saved":"",autocomplete:"off"})),
      h("label",{},h("span",{},"Access code"),h("input",{name:"check_code",type:"password",required:!c.ready,placeholder:c.ready?"Saved":"",autocomplete:"off"}))),
    h("div",{class:"row"},h("button",{},c.ready?"Save connection":"Connect")));
}
function connected(){tab="Rolls";close();panel()}
function panel(){
  $(".tabs").replaceChildren(...Object.keys(tabs).map(t=>h("button",{role:"tab","aria-selected":String(t===tab),onclick:()=>{tab=t;panel()}},t)));
  $("#panel").replaceChildren(...tabs[tab]().filter(Boolean));
}
function head(){
  const p=S.printer;let t=p.message;
  if(p.online){t=p.status==="printing"?`Printing ${niceFile(p.file)}, ${Math.round(p.progress*100)}%`+(p.remaining?`, about ${dur(p.remaining)} left`:""):"Printer is "+({ready:"ready",completed:"done printing",heating:"heating up",pause:"paused",paused:"paused",cancel:"stopped"}[p.status]||p.status.replace(/_/g," "))}
  $("#printer").textContent=t;$("#printer").className=p.online?"":"bad";
  const n=S.slots.filter(s=>s.ask).length;
  document.title=(n?`(${n}) Which roll? `:"")+"Filament Tracker";
  $("#warn").replaceChildren(...S.warnings.map(w=>h("p",{},w)));
}
let shown="",seen="",asked=new Set();
async function load(){show((await ask("state")).state)}
function show(state){
  S=state;
  if(first){first=false;if(!S.setup.ready)tab="Settings"}
  head();
  const now=JSON.stringify([S.rolls,S.slots,S.jobs,S.files,S.setup]);
  const typing=$("#panel").contains(document.activeElement)&&document.activeElement.tagName==="INPUT";
  if(now!==seen&&!typing){seen=now;const f=document.activeElement,i=f&&f!==document.body?[...document.querySelectorAll("main button")].indexOf(f):-1;rack();const setup=JSON.stringify([S.setup,tab]);if(tab!=="Settings"||setup!==shown)panel();shown=setup;if(i>=0)document.querySelectorAll("main button")[i]?.focus()}
  const fresh=S.slots.filter(s=>s.ask&&!asked.has(s.slot+":"+s.since));
  S.slots.filter(s=>s.ask).forEach(s=>asked.add(s.slot+":"+s.since));
  if(fresh.length&&!$("#dlg").open)askDlg(fresh[0].slot);
}
async function tick(){
  try{await load()}catch(e){$("#printer").textContent=e.message;$("#printer").className="bad"}
  setTimeout(tick,4000);
}
tick();
</script>
</body>
</html>
'''


@orca.plugin
class FilamentTrackerPlugin(orca.base):
    def register_capabilities(self):
        host = read_json(os.path.join(data_home(), "settings.json")).get("host")
        try:
            # Everything the plugin uses: its own data folder, one background thread, one printer.
            orca.request_permissions(threading=True, fs_readwrite=[data_home()],
                                     network_http=[f"http://{host}"] if host else [])
        except (AttributeError, TypeError):
            pass  # an OrcaSlicer without up-front permissions asks when needed
        orca.register_capability(FilamentTrackerPage)

