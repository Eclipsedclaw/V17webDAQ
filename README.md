# V17webDAQ

A web page for multi-board data taking with CAEN **V1725** and **V1730** digitizers (also VX17xx, DT57xx and N67xx) running the **waveform recording firmware**, the one CAEN's WaveDump uses, on a **V1718** VME–USB bridge (or an optical link). It sets the boards up with WaveDump's own settings (and reads and writes WaveDump's configuration files), runs several boards together, shows the run live, keeps every board's data losslessly, and converts them to ROOT, to one ROOT file of every board per trigger, and to WaveDump's own output files. One server runs on the DAQ computer; everyone opens it in their own browser.

**State (v0.0.0, 2026-11-12):** complete and tested with simulated boards; **not yet tried on the real boards**. What still has to be checked on them: [daq/README.md](src/v17webdaq/daq/README.md#on-the-real-boards).

## Install and update (on the DAQ computer)

```bash
git clone https://github.com/Eclipsedclaw/V17webDAQ.git && cd V17webDAQ
./setup.sh                                          # first, as yourself (no sudo): packages and Python environment
sudo ./build.sh --service-user ACCOUNT --admin NAME # the first build: /opt/V17webDAQ + the service v17webdaq
git pull && ./setup.sh && sudo ./build.sh           # every update (a run that is going goes on)
```

The CAEN libraries (CAENVMELib, CAENComm, CAENDigitizer) and the V1718's USB driver come from CAEN's site; without them only the simulator runs. Accounts: `sudo -u ACCOUNT v17webdaq user add NAME --role operator`. **A new computer step by step** (the packages, the CAEN software and the V1718's driver, the boards, the service, the first run, and what each error message means): [INSTALL.md](INSTALL.md).

## Open the page

```bash
ssh -L 8780:localhost:8780 DAQ-COMPUTER          # on your computer; keep it open
```

Then open **http://localhost:8780** (VS Code Remote-SSH: add port 8780 on the **Ports** tab). Without signing in you watch; **Sign in** (top right) gives you your account's role:

| Role | May |
|---|---|
| **viewer** | watch everything, open data files, convert a file to ROOT |
| **operator** | also check the boards, start and stop runs, edit the configuration and the settings |
| **admin** | also manage the accounts and read the activity log |

## A run in five steps

1. **Configuration** page: the boards in the order of their cables (the first is the master), how their clocks run (each its own, or the CLK-OUT → CLK-IN chain), how they start and how they are triggered, and each board's WaveDump settings (RECORD_LENGTH, POST_TRIGGER, the channels' BASELINE_LEVEL, TRIGGER_THRESHOLD, CHANNEL_TRIGGER, …). **Import…** on a board reads a WaveDump configuration file; **Export** writes one. Edits are kept on the server; **Save** writes them to a `.json` file.
2. **Run** page → **Check boards**: every board's row turns green with its model, serial, firmware and clock.
3. **Send to boards** (optional): each board is reset and programmed now, calibrated, and its baselines are found, as WaveDump does at its start. *Start run* does the same anyway, so a run always uses the configuration on the page.
4. **Start run** (with a note about the run). Watch it on the tabs **Plot** (waveforms), **Progress** (rates, sync check, statistics) and **Setup** (the boards and their cables). **Stop** ends it cleanly: every board is read to its end.
5. The data: `~/V17webDAQ_data/runNNNNN_BOARD.raw` (the service account's home), converted to `.root` after the run, with `runNNNNN_built.root` (every board per trigger) and each board's WaveDump files in `runNNNNN_BOARD_wavedump/`. Open them on the Run page (**Source: File**) or in **Tools → Data file**.

**Without boards:** Settings → *simulator* on → Save settings. Every run then says that it is simulated, and its data go to `DATA_FOLDER/simulated/`.

## The pages

| Page | Use it to |
|---|---|
| **Run** | check the boards, send them the configuration, start and stop runs, run sequences (repeats or scans), force a trigger; waveforms (one board's channels, or several boards in one plot), FFT, histograms, measurements, live tuning of thresholds and DC offsets |
| **Configuration** | the run, the clocks and the start, the trigger setup, every board and channel with WaveDump's settings, WRITE_REGISTER; *What this board gets* lists the exact CAENDigitizer calls in WaveDump's order |
| **Tools** | overview of all channels, board housekeeping (ADC temperatures, status, memory, rates), data files (ROOT, every board per trigger, WaveDump files, text export), the boards' registers and a manual controller, the conversions |
| **Settings** | the server's settings (CAEN library folder, simulator, folders, ROOT after the run) and this browser's theme and language (English, 中文, 日本語) |
| **Users** | (admins) the accounts and the activity log |

Every control in detail: [src/v17webdaq/web/README.md](src/v17webdaq/web/README.md).

## Where things are

| What | Where |
|---|---|
| Each board's data | `DATA_FOLDER/RUN_BOARD.raw` (default `~/V17webDAQ_data/`), its settings in `RUN_BOARD.json` next to it |
| ROOT files | `RUN_BOARD.root` next to it; every board per trigger: `RUN_built.root` |
| WaveDump's files | `RUN_BOARD_wavedump/wave0.txt …` (or `.dat`), as the board's OUTPUT_FILE_FORMAT and OUTPUT_FILE_HEADER say |
| Board housekeeping | `RUN_BOARD_hk.csv` next to the data |
| Run records | `~/V17webDAQ_data/<date>_<time>/` (configuration, DAQ log, `run.json`) |
| Simulated runs | `DATA_FOLDER/simulated/` |
| The configuration opened first | `~/V17webDAQ_data/v17webdaq.json` |

The file formats: [src/v17webdaq/core/README.md](src/v17webdaq/core/README.md).

## If something goes wrong

| What you see | What to do |
|---|---|
| The page does not open | Is the `ssh -L` still open? Does the server run: `sudo systemctl status v17webdaq`? |
| A board stays red after **Check boards** | Tools → Boards shows why. Check the address (the board's rotary switches + `0000`), the V1718 link number, the crate's power and the USB cable (`lsusb`; the driver: `lsmod \| grep CAENUSBdrvB`) |
| `DEVICE_NOT_FOUND` or *CommError* when a board is opened | CAEN's libraries say that also when the V1718 is there but this account may not open it; the message after it says which. `/opt/V17webDAQ/v1718_access.sh --check` (no sudo) checks the driver (also for the next kernel), the V1718 on the USB bus, `/dev/usb/v1718_0`, the account in the group `caen`, the running service, and udev rules that give the V1718 to one account; each FIX line says what to do. `build.sh` gives the V1718 to the group `caen` on every build; others who use it join with `sudo usermod -aG caen NAME`. More: [INSTALL.md](INSTALL.md#when-something-goes-wrong) |
| *started before …, so it does not have the group* | A program keeps the groups it started with: `sudo systemctl restart v17webdaq` (a run that is going goes on); for yourself, log in again |
| *it runs a DPP firmware* | The board needs the waveform recording firmware (the lab's runbook, step 3) |
| *its PLL is not locked* | The message names what to check for the board's place: its own clock (SW2 = INT, a `ref50` PLL file, CLK IN off) or fed by the chain (the CLK-OUT → CLK-IN cable from the board before it, SW2 = EXT, `ref62_5_pll_out62_5`, CLK IN on); the runbook, steps 0, 4, 5. A lock lost for a moment at the clock sync is normal: the DAQ waits for it up to the *PLL lock wait* (1 s) |
| "the board at … said it has 8 channels, not 16" | **Use what the boards said** on the Configuration page |
| "… no data 10 s after the start" | Does anything trigger it? With a start pulse or an S-IN start: did it start (its RUN LED)? |
| *the configuration has an error* in the DAQ output | The Check box of the Configuration page says what to change |
| A button or change is not there after an update | The page loads again by itself when the server is back after `build.sh` (the top bar shows the version the page runs). When it shows two versions, press Ctrl+Shift+R |
| A red ROOT line | The `.raw` file is fine: see `rootconv.log` in the run folder and convert it again in Tools |

More: [how a run works, the setups and the real boards](src/v17webdaq/daq/README.md) · [tests](tests/README.md) · [what changed](CHANGELOG.md) · [how it works, explained for kids](docs/HOW_IT_WORKS_FOR_KIDS.md)
