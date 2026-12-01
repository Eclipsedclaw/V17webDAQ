# Changelog

What changed in each version of V17webDAQ. Write the notes of the next version under "Unreleased"; `./version.sh patch|minor|major` (or `commit`) moves them under the new version.

## Unreleased

## v0.0.2 (2026-12-01)

- The V1718's device: a group, never one account. On the lab's server a udev rule gave `/dev/v1718_0` to one account (`OWNER:=`, `MODE:="0600"`), and everybody else got CAEN's `DEVICE_NOT_FOUND`; CAEN's own rule had gone with a `dkms remove`. The new `v1718_access.sh` (`build.sh` runs it on every build) makes the group `caen`, puts the service account in it and installs V17webDAQ's own rule `70-v17webdaq-v1718.rules` (every V1718 `root:caen 0660`, final, with the link `/dev/usb/v1718_N`), applied with `udevadm trigger --action=add` (a plain trigger does not set permissions again); the service gets the group itself (`SupplementaryGroups=`), so it never runs on with the groups it started with. Other rules that give the V1718 away are reported, never changed; the driver is checked (loaded, in DKMS for the running kernel, headers for the next one) and the fix printed. `build.sh --device-group NAME`, `--no-device`.
- `v1718_access.sh --check` (no sudo): why a board cannot be reached, with what to do for each problem.
- A board that does not open on a USB link: the DAQ program's message says why after CAEN's error (no driver, no V1718, no `/dev/usb` link, the device's owner, group and mode, an account outside the group, a program that started before its account joined the group).
- INSTALL.md and README: the V1718's group, and what to do about `DEVICE_NOT_FOUND`.

## v0.0.1 (2026-11-12)

- Installation guide: INSTALL.md takes a new DAQ computer step by step through the computer's packages, the CAEN libraries, the V1718's USB driver (DKMS, its udev rule, Secure Boot), the boards (firmware, PLL file, SW2), the code, `setup.sh` before `build.sh`, the service account, the page through ssh, the first run with the boards, updates, removal, and what each error message means.
- `build.sh` checks the Python it builds with before it changes anything: 3.11 or newer, and the packages in `wheels/` made for that version. Before, a `setup.sh` run with another Python (e.g. in a conda environment) made the build stop halfway with pip's *no matching distribution*. In a new clone without `wheels/` it says what to do.

## v0.0.0 (2026-11-12)

- The first version: a web DAQ for CAEN V1725 and V1730 digitizers (V, VX, DT and N forms) with the waveform recording firmware on a V1718 VME–USB bridge (also PCI optical links, A4818, V4718), made from the code of Vx27webDAQ v0.1.34 (the web server, the page, accounts, sequences, files and ROOT), with a new DAQ core for these boards.
- WaveDump's settings: every board has WaveDump's settings with their names and meanings (OPEN, RECORD_LENGTH, POST_TRIGGER, PULSE_POLARITY, EXTERNAL_TRIGGER, FPIO_LEVEL, TEST_PATTERN, MAX_NUM_EVENTS_BLT, SKIP_STARTUP_CALIBRATION, OUTPUT_FILE_FORMAT, OUTPUT_FILE_HEADER, WRITE_REGISTER; per channel ENABLE_INPUT, BASELINE_LEVEL or DC_OFFSET, TRIGGER_THRESHOLD, CHANNEL_TRIGGER), programmed with CAENDigitizer calls in WaveDump 3.12's order, BASELINE_LEVEL found by WaveDump's loop at the start, the ADC calibration as WaveDump does it. WaveDump configuration files are imported into a board or as a new board, and exported (`core/wdconfig.py`).
- Several boards: the clocks independent or chained (CLK-OUT → CLK-IN: clock source and PLL checked, clock sync from the first board to the last, then the calibration); the start one after another, on the first TRG-IN pulse (the master's start pulse), with RUN on TRG-OUT → S-IN, or one S-IN gate, with the run start delays; the trigger setups each board as its WaveDump settings say, the master self-triggers and the others follow, a common external trigger (chained or through a fan-out), software triggers (to each board or to the first), or an OR in a logic unit. The configuration check says what cannot work, and the DAQ program refuses a configuration with errors itself.
- Data: each board's stream exactly as CAEN_DGTZ_ReadData gives it, in `.raw` files (`V17RAW01`), with the 48-bit extended trigger time tag; ROOT files with WaveDump's event numbers and time tags; `RUN_built.root` with every board per trigger, matched by event counter and time with each board's clock mapped onto the first's (also on independent clocks); each board's WaveDump output files (`wave0.txt` … or `.dat`, with or without the header) after the run or from the Data file tool.
- The page: the Configuration page with WaveDump's settings, the clocks and the start, the trigger editor, WRITE_REGISTER and *What this board gets* (the exact calls); the Run page's Setup drawing of the V17 cables, the sync check by event counter, the statistics (memory, clock, PLL, Δt), live tuning of the DC offset (DAC) and threshold (ADC level); Tools: the board facts and registers with a register manual controller (read, write, commands), housekeeping of ADC temperatures, status bits, failures and memory; English, Chinese and Japanese.
- The simulator: a crate of simulated 725/730 boards that keeps their registers, shares what the run's cables share (clocks with drift, the trigger chain, the logic unit, S-IN), finds baselines through the DC offset, and imitates failures for the tests.

