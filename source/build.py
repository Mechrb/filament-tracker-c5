"""Joins the engine, the page and the Orca part into the one file OrcaSlicer installs."""
import pathlib, re
here = pathlib.Path(__file__).parent
VERSION = "1.1.0"
page = (here / "page.html").read_text("utf-8")
engine = (here / "engine.py").read_text("utf-8")
shell = (here / "shell.py").read_text("utf-8")
engine = re.sub(r'\A""".*?"""\n', "", engine, flags=re.S)
engine = re.sub(r"^import .*\n", "", engine, flags=re.M).strip()
# Another OrcaSlicer window may have the same file open, so take the write lock up front.
assert engine.count('execute("BEGIN")') == 1
engine = engine.replace('execute("BEGIN")', 'execute("BEGIN IMMEDIATE")')
assert "'''" not in page
head = f'''# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Filament Tracker for Creator 5 Pro"
# description = "Numbered filament rolls for the Flashforge Creator 5 Pro. Shows what is left on each roll after every print."
# author = "Mechrb79"
# version = "{VERSION}"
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

VERSION = "{VERSION}"
POLL_SECONDS = 5

# ==================== rolls and prints ====================

'''
out = here.parent / "filament_tracker_c5_any.py"
out.write_text(head + engine + "\n\n\n" + shell + "\n", "utf-8", newline="\n")
text = out.read_text("utf-8")
marker = "\n@orca.plugin\n"
assert text.count(marker) == 1
out.write_text(text.replace(marker, "\nPAGE = r'''" + page.replace("\r\n", "\n") + "'''\n\n" + marker), "utf-8", newline="\n")
compile(out.read_text("utf-8"), str(out), "exec")
print(out.name, out.stat().st_size, "bytes")
