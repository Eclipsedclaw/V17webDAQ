# The DAQ program: how a run works

Back to the [README](../../../README.md). The code here: `engine.py` (one run of all boards), `caendgtz.py` (CAENDigitizer through ctypes), `boards.py` (a board: its calls, registers and status), `sim.py` (the simulated boards), `sync.py` (the sync check), `__main__.py` (the commands).

## The commands

The web server never talks to the boards itself; it starts these, each a process of its own (so a problem of the CAEN library never touches the server). One process at a time has the V1718.

| Command | Used by |
|---|---|
| `python -m v17webdaq.daq run FOLDER [--simulate "OPTIONS"] [--lib FOLDER]` | a run: the configuration in `FOLDER/config.json` |
| `python -m v17webdaq.daq check CONFIG.json [--registers FOLDER]` | **Check boards**: one JSON line per board (model, serial, firmware, clock, PLL, temperatures, failures), and its registers |
| `python -m v17webdaq.daq apply CONFIG.json` | **Send to boards**: every board switched on is programmed, calibrated and its baselines found, as at a run's start, without data; one JSON line per board |
| `python -m v17webdaq.daq reg CONFIG.json --board NAME (--read ADDR \| --write ADDR VALUE \| --cmd COMMAND)` | the manual controller (Tools → Boards): one register in hex, or SendSWtrigger, Calibrate, ClockSync, ClearData, Reset |

## A run

For a run the server writes the configuration (with the note and the run's name, e.g. `run00012`) into a new run folder and starts the DAQ program apart from itself, so **a run goes on when the server stops or restarts**: the next server finds it and follows it to its end. The DAQ program does what WaveDump does at its start, for every board, plus what several boards need:

1. **checks the configuration** (as the page does) and refuses one with errors before any board is touched;
2. **connects** to every board (`OpenDigitizer2`: USB link, VME base address), checks that it is the configured model and runs the **waveform recording firmware** (not a DPP one), and with the clock chain that the master runs on its internal clock and every other board on CLK-IN, all with the PLL locked (0x8104 bit 7, latched: read, wait, read as WaveDump does, again every 50 ms up to the run's *PLL lock wait*, 1 s; a failure names the board, the values read and what to check for its place: SW2, the PLL file, the cable from the board before it);
3. **programs** it: the calls of *What this board gets*, in WaveDump 3.12's order (Reset, RecordLength, PostTrigger, IOLevel, MaxNumEventsBLT, acquisition mode, external trigger, channel mask, per channel DC offset, threshold and polarity, the self-trigger of each couple of channels, then the run's registers and WRITE_REGISTER last), and reads back the record length and post trigger the board made;
4. **prepares** it: with the clock chain the software clock sync (0x813C) from the first board to the last, then every board's PLL lock again (the sync re-aligns the PLLs and can lose the lock for a moment; on independent clocks the lock is checked after the Reset instead); the ADC calibration (unless SKIP_STARTUP_CALIBRATION; always after a clock sync); for BASELINE_LEVEL channels WaveDump's loop (software triggers, the baseline measured, the DC offset moved until the baseline is at its level, then the threshold set from it);
5. **starts** the boards, the last of the chain first and the master last, so that a trigger or start pulse the master passes on finds the others ready: each by its own command, or armed for its first TRG-IN pulse, or for its S-IN;
6. **takes data**: reads every board in turn and writes its events exactly as the board sends them (`.raw`), sends the software triggers, reads each board's housekeeping, checks the sync of the boards, keeps the newest events for the live views and carries out the page's live commands (Force trigger, Tune);
7. **stops**: the stop goes to the master first (no more triggers for the others), then to every board; each is read until its memory is empty (*drained*), at most 30 s (*time-out*).

The run ends at its run time, at the event limit (the first board's events), on **Stop** (a SIGTERM; a SIGHUP is a Stop too), or when a board fails. **Kill** becomes possible 15 s after Stop. A board that sends nothing for 10 s is reported (*does anything trigger it, and did it start?*). After the run each `.raw` file is converted to ROOT (unless switched off on the Run page), the event building makes `RUN_built.root` for runs of several boards with one trigger for all or the clock chain, and each board's WaveDump files are made if the configuration says so.

## The clocks, the starts and the trigger setups

| Setting | Cables | What happens |
|---|---|---|
| **independent clocks** | none | each board on its own 50 MHz oscillator (SW2 = INT, PLL file `…_ref50_pll_out0`): the time tags run some ppm apart and start at each board's own start |
| **clock chain** | CLK-OUT of each board → CLK-IN of the next (CAEN A317) | the master on its internal clock with the PLL file `…_ref50_pll_out62_5`, every other board on CLK-IN (SW2 = EXT, `…_ref62_5_pll_out62_5`); clock sync then calibration at the start |
| start **one after another** | none | each board started by its own command, the master last: their time tags start milliseconds apart |
| start **first TRG-IN pulse** | the TRG-OUT → TRG-IN chain (or an external fan-out) | the others wait for their first TRG-IN pulse (0x8100 mode 10: that pulse is no trigger); the master sends it on TRG-OUT, a software trigger just before its own start, so no board records it (with an external fan-out every board starts on the first external pulse) |
| start **RUN on TRG-OUT → S-IN** | TRG-OUT of each board → S-IN of the next | each board's TRG-OUT carries its RUN signal (0x811C bits 20-16); so TRG-OUT cannot carry triggers (use an external fan-out or software triggers to each board) |
| start **S-IN gate** | one gate → every S-IN | the run is the gate: every board runs while its S-IN is high |
| run start delay (0x8170) | | a chained start makes the boards further up wait for the ones further down: one step per board after it (32 ns on a 725, 16 ns on a 730), or the board's own *run delay* |
| **each board as its WaveDump settings say** | yours | each board's CHANNEL_TRIGGER and EXTERNAL_TRIGGER as in WaveDump |
| **the master self-triggers, the others follow** | TRG-OUT → TRG-IN from board to board | the master triggers on its channels and sends its triggers on TRG-OUT; every other board takes them on TRG-IN and passes them on: every board records the same moments, a fixed few ns later down the chain |
| **common external trigger** | pulser → TRG-IN of the first board, then TRG-OUT → TRG-IN (*chain*), or a fan-out into every TRG-IN | every board records every trigger; the channels do not trigger |
| **software triggers** | none, or TRG-OUT → TRG-IN for *the first board* | software triggers from the DAQ program at a rate: to each board (pedestals; different moments), or to the first, which passes them on (the same moment) |
| **OR in a logic unit** | TRG-OUT of every board → a logic unit (OR) → TRG-IN of every board | every board sends out its channel triggers (TRGOUT_ONLY) and records the common trigger |

**Thresholds and baselines** are WaveDump's: with BASELINE_LEVEL (in % of the full scale, from the pulse's side) the run finds each channel's baseline and sets its threshold TRIGGER_THRESHOLD counts beyond it; with DC_OFFSET (−50 … +50 %) the threshold is an ADC level. The DC offset DAC runs 0–65535; a higher value puts the baseline lower.

The **sync check** (Progress tab) needs one trigger for all boards. It pairs the boards' events by their **event counters** (a second start pulse that only the master recorded taken off), and compares their timestamps: with the clock chain the timestamps less their offset at the first event, with independent clocks the times between triggers (within the sync window plus 200 ppm).

## The lab's boards

**The lab's setup** is the starting configuration (and **New**): the three V1725B on one V1718 (USB link 0): **b426** at `0x04260000` (slot 3; its ch13 is dead), **b488** at `0x32100000` (slot 5) and **b421** at `0x32120000` (slot 7), as in the lab's runbook (`SJTU_TOFmeter/DAQ_CAEN/README.md`). Every board records 200 samples (800 ns), 80 % after the trigger, BASELINE_LEVEL 50 % and TRIGGER_THRESHOLD 100 on every channel, triggered by 10 Hz of software triggers each: a pedestal run. Not more than 4 V1725B in the VME8002 crate (overcurrent).

**The first run with real boards:** each board's base address (its rotary switches + `0000`) and the V1718's link number; the firmware (runbook step 3) and the PLL file (step 4, then a power cycle) for the clock setting you choose; **Check boards** (every row green, *waveform recording*, *PLL locked*); a short pedestal run; then the trigger and start setup you need. Read *What this board gets* and the DAQ output if a board refuses something. A board that does not open (*DEVICE_NOT_FOUND*, *CommError*): the DAQ output says why, and `v1718_access.sh --check` checks the driver, the V1718's device and who may open it.

## On the real boards

What the simulator cannot tell, to check with the boards:
- **first TRG-IN pulse**: that the master's start pulse, sent while the master is still stopped, leaves on TRG-OUT and starts the other boards. If it does not, the DAQ sends a second one once the master runs (the master then records it as its first event, and the sync check takes it off) and the log says so;
- the **run start delays** (0x8170, one step per board): that they line the starts up (the sync check's Δt per board), and how they depend on the cables;
- the **48-bit time tag** (0x811C bits 22-21 = 10, firmware 4.29): the event header then carries the low 32 bits in word 3 and the upper 16 in the PATTERN field;
- **RECORD_LENGTH**: the board's rounding (the DAQ reads it back and warns), and the largest record with 16 channels;
- **BASELINE_LEVEL**: how many steps the loop needs from the start DAC value (the DAC calibration of the board's flash is not used);
- **CHANNEL_TRIGGER** of a couple of channels (0x1n84): which logic the board makes of two channels with different settings (as WaveDump, the first channel's mode is taken);
- **RUN on TRG-OUT → S-IN**: the TRG-OUT mode 0x811C bits 20-16 and the S-IN start of the next board;
- the clock chain's **clock sync** (0x813C) and calibration order; how long a PLL takes to show its lock again after the sync, and whether reading 0x8104 alone clears its latched unlock flag (the DAQ also reads 0xEF04, which UM5118 says does); the ADC temperatures (0x1nA8) and the failure flags (0x8178) of the 725B;
- the data rate one V1718 reaches with three boards.

## The simulator

`--simulate "OPTIONS"` replaces the boards with simulated ones (the Settings page passes its *simulator options*): `--rate HZ` hits per second (20), `--share P` the part of the channels a hit reaches (0.6), `--amplitude COUNTS` (1500), `--noise SIGMA` (2), `--seed N`, `--ppm PPM` how far independent oscillators run apart (20), `--hop-ns NS` the time from a TRG-OUT to the next input, `--sin A[:B]` the S-IN gate (high from A s after the first board is armed, low from B s), and `--relock-ms MS` how long a clock sync unlocks the PLLs of the chain (50; the PLL flag is latched as UM5118 says). The simulated boards keep the registers and calls V17webDAQ uses as the real ones would (UM5118), share what the run's cables share (the clock, the trigger chain, the logic unit, the S-IN chain), and find their baselines as BASELINE_LEVEL needs. Failures for the tests: `--fail open:NAME`, `read:NAME:N` (the N-th read fails), `pll:NAME` (the PLL never locks), `pll:NAME:sync` (it loses the lock at the clock sync: a CLK-IN cable pulled), `clock:NAME:int|ext`, `call:NAME:FUNCTION` (the board refuses that call), `full:NAME` (its memory holds 2 events), `dead:NAME:CH` (a channel reads 0), `hot:NAME` (70 °C).
