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
