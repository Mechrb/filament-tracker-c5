# Filament Tracker for Creator 5 Pro

**Know what's left on every roll, after every print.**

Filament Tracker adds a Filament tab to OrcaSlicer for the Flashforge Creator 5 Pro. Every roll gets its own number. Write it on the spool, and when that roll goes back on the printer, type the number and all its details come back.

## What it does

- **Asks when you load a roll.** Is it new, or does it already have a number? New rolls get the next number. For one you've used before, type its number.
- **Tracks samples too.** They get their own numbers (S1, S2, S3), so they don't use up roll numbers.
- **Subtracts every print.** Finished prints use the sliced weight when the printer knows it (`.gcode.3mf` files). Plain `.gcode` files and stopped prints use the printer's own filament counter.
- **Handles a roll change in the middle of a print** by splitting the filament between the two rolls.
- **Warns you** when a roll is low, or won't last through the current print.
- **Will it fit?** checks the files on your printer against the rolls you have loaded.
- **Keeps the details:** brand, material, color, price, drying date, notes, history and cost per print.
- **Keeps the label's temperatures:** nozzle temps for each print speed, the bed temp range, and how much heat the spool can take.
- **Pick the material from a list** of 88 types, or type in your own.
- **Delete** a roll or sample you added by mistake. Your past prints stay in the history.

## New in 1.1.1

- A print you cancel is always recorded as stopped, and takes off only what it used. Before, canceling near the end could count as a full print.
- Printing the same file again after canceling it is counted in full.
- Pressing Swap roll twice no longer leaves some filament without a roll.

## New in 1.1.0

- Nozzle temps by print speed, a bed temp range and a spool heat limit for each roll.
- A material list to pick from.
- Samples, with their own numbers.
- A delete button.

Updating keeps your saved rolls, weights and prints.

## Install it

Get it from the Plugin Hub in OrcaSlicer, or download `filament_tracker_c5_any.py` from this page. Then open **Plugins** in OrcaSlicer, choose **Install local plugin** from the arrow beside the install button, and pick the file.

## Set it up

1. Turn on LAN-only mode on the printer.
2. Open the Filament tab and enter the printer's IP address, serial number and access code.
3. Choose Yes if OrcaSlicer asks whether the plugin can connect to the printer.
4. Tell it which roll is in each slot.

## Good to know

- You need OrcaSlicer 2.5 or newer.
- For multicolor prints, the printer only reports one total weight. The plugin splits it by watching which slot is printing, so the total is exact but each color is a close estimate.
- OrcaSlicer may ask for permission again the first time you restart it.
- Tracking runs while OrcaSlicer is open. When you open it again, filament used in between is worked out from the printer's counter, and you may be asked which roll it came from.
- It's made for the Creator 5 Pro. The regular Creator 5 is untested.
- It has been tested on Windows. Mac and Linux are untested.

## What it can access, and why

- **Your printer, on your home network.** It asks for the printer's IP address, serial number and access code because the printer won't share its status or file list without them. It only reads, and never sends print or control commands.
- **Its own data folder,** where your rolls, prints and connection details are saved. The access code is saved there unencrypted.
- **Your Downloads folder,** only when you click Save as spreadsheet.
- **The FlashForge C5 tab's saved connection, or rolls from the older Filament Tracker desktop app,** only if you choose to bring them in.

## Privacy

Your rolls, prints and printer details stay on your computer. The plugin contacts only your printer. It has no ads, accounts or usage tracking.

## Help and security reports

Ask a question or report a problem: open the **Issues** tab at the top of this page.

Never post your printer's serial number or access code. To report a security problem privately, open the **Security** tab and choose **Report a vulnerability**.

## For developers

Edit the files in `source`, then run `build.py` to make the plugin file. `test_engine.py` and `test_plugin.py` run without OrcaSlicer or a printer.

This is an independent project, not made or endorsed by Flashforge or OrcaSlicer.

Made by Mechrb79. Free to use and share under the MIT License.
