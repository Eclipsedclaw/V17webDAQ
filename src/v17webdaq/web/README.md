# The server and the page

Back to the [README](../../../README.md). The code here: the server (`server.py` the JSON interface and live events, `station.py`, `runs.py` the run, `sequence.py`, `boardcheck.py`, `converter.py` ROOT conversion, event building and WaveDump files, `files.py` data files, `accounts.py`, `settings.py`) and the page in `static/` (HTML, CSS, JavaScript modules; `i18n/zh.json` the Chinese and `i18n/ja.json` the Japanese texts; `vendor/uplot` the plot library, uPlot, MIT).

## Who may do what

| Role | May |
|---|---|
| **viewer** (and anyone not signed in, while guests are allowed) | watch the run and everything on every page; open data files (waveforms, overview); convert a `.raw` file to ROOT |
| **operator** | and control the DAQ: check the boards, start, stop and kill runs; edit, save and open the configuration; change the server settings (except the CAEN library folder) |
| **admin** | and manage the accounts (add, role, new password, remove), decide whether guests may look in, set the CAEN library folder, and read the activity log |

Passwords are set by an admin (Users page, or `v17webdaq user …`); each user can change their own (account menu, top right). A new password or a removed account signs out every other browser of that account, and open pages follow a role change at once. Every action is written to the activity log with the account that did it, and every run's `run.json` says who started and stopped it.

## Run page

The plots take the left; the right column has the tabs **Plot** (every control of the plots), **Progress** and **Setup**, above the DAQ program's output.

**The run bar** (operators):
- **Check boards**: opens every board and reads its model, serial, firmware (waveform recording or DPP), clock source, PLL lock, ADC temperatures and failure flags, and its registers (Tools → Boards).
- **Send to boards** (also on the Configuration page): every board switched on is programmed now from the configuration being edited, calibrated, and its BASELINE_LEVEL baselines found and thresholds set, as at the start of a run, but no data are taken. A line per board says how many calls it took, the record length and post trigger it made, its baselines and thresholds, a warning, or the call it refused. Start run does the same first anyway, so a run always uses the configuration on the page, saved to a file or not.
- The boards have one user at a time: Check boards, Send to boards and the manual controller wait for each other and are off during a run or a sequence (also in the pause between its runs).
- **Start run**, **Stop**, **Kill** (15 s after Stop).
- **Sequence…**: runs one after the other without anyone at the page: N repeats of T seconds, or a scan over a list of values of every channel's TRIGGER_THRESHOLD, BASELINE_LEVEL or DC_OFFSET, of POST_TRIGGER, RECORD_LENGTH, or of a register (address and values in hex), R runs each. *Show the runs* lists them first; each run is a copy of the configuration with its step's change, its note names the step; a failed run stops the sequence; Stop ends the run and the sequence, *Stop after this run* lets it finish.
- **Force trigger** (during a run): one software trigger to the boards that make the triggers: the first board when it passes its triggers on (the trigger chain), every board when each triggers by itself; not with an external fan-out or a logic unit, where it would reach one board only.

**Progress**: run time, events and event rate of the first board, data rate of all boards (and its plot), data written, and one row per board (click it to see its waveforms): its place in the chain (**M** = master), state, events, rate, MB/s, the event counter of its newest event, and how it ended (*drained* when it was read to its end).
- **Sync check** (with one trigger for all boards): every board's events paired by event counter (a second start pulse that only the master recorded taken off), with their timestamps within the *sync window* of the first board's: with the clock chain the timestamps less their offset at the first event, with independent clocks the times between triggers. *N on every board · M out of sync · missing per board*.
- **Statistics** per board: the events in its memory, memory full, its clock (internal or CLK-IN), its PLL, and its timestamps against the first board (Δt: a fixed few ns is the cabling).

**Setup**: the boards and their cables drawn from the configuration: the clock chain CLK-OUT → CLK-IN, the trigger chain TRG-OUT → TRG-IN (with the start pulse of the first-trigger start), the run signal chain TRG-OUT → S-IN or one gate into every S-IN, a pulser into the first TRG-IN or through a fan-out, a logic unit; per board what it triggers on, what its TRG-OUT sends, how it starts and its run delay, and live its state, events, rate, temperature, failure flags and Δt against the first board.

**Waveforms, view Channels**: the channels of one board, each in its own plot, live (the newest event) or from a `.raw` or ROOT file, event by event. A file comes with every board of its run: the **Board** menu lists the run's other boards' files beside it, and choosing one opens its file at the same event number. **Close file** lets go of it.
- **Channels…**: click channels to show or hide them, at most 16 at a time; quick choices 0–15, *read out*, *in trigger*; each board keeps its own choice in this browser.
- **×** on a plot closes it (Channels… brings it back); with every plot closed the page asks the server for nothing.
- The x axes give each sample and its time from the trigger at the board's sample time (4 ns on a V1725, 2 ns on a V1730). The cursor is one dashed line on every channel plot at once.
- ADC range Auto, Full scale (14 bits), Custom or baseline ± N; each plot can also have its own y range; dashed trigger and threshold lines (the threshold as the board got it).
- Drag or wheel to zoom all plots, or **Measure** a range: min, max, mean, σ, peak, the values at both edges and their difference, area in ADC·ns.
- **Plot**: Waveforms, **FFT** (each waveform's spectrum, its mean taken off and a Hann window, in dB of full scale up to half the sampling rate: 125 MHz on a V1725, 250 MHz on a V1730) or **Histogram** (how often each ADC value came). **Average**: each event, or the mean of the newest 4, 16 or 64. **Y axis** ADC counts or mV from the baseline.
- **Tune…** (operators, during a run): a shown channel's DC offset (the DAC, 0–65535) or threshold (the ADC level, 0–16383, as the board's register takes it) goes to the board at once; *keep for the next runs* puts it into the configuration too (a threshold as TRIGGER_THRESHOLD from the measured baseline; a DC offset only for a DC_OFFSET channel, since BASELINE_LEVEL finds its own); every change is in the DAQ output, `run.json` and the run's status.

**Waveforms, view Combined**: channels of several boards in one plot (up to 16, each its own color), from one moment.
- Live: with one trigger for all boards, the newest trigger every board has (by event counter); else each board's newest event, which are different moments (the page says so). From files: event *k* of the file opened and, of each of the run's other files, the same trigger: with a common trigger the event of the same event counter when its time agrees (within the sync window, plus 200 ppm on independent clocks), else on one clock the event nearest in time (*not matched* when there is none).
- The time axis is µs from the trigger and covers every chosen board's window (4 ns and 2 ns boards together); **Time 0** = each board's trigger, or the boards placed by their **timestamps** (with the clock chain and a start that gives every board the same zero).
- **Y axis**: mV from each channel's baseline (2 Vpp over 14 bits: a count is 0.122 mV), ADC counts from the baseline, or raw ADC counts. **Y range** Auto, from–to or ± N.

## Configuration page

Everything a run does:
- the **Run**: the clocks (independent or the clock chain) and the start (one after another, first TRG-IN pulse, RUN on TRG-OUT → S-IN, S-IN gate), each explained with its cables, PLL files and switches; run time, event limit, keep the data, WaveDump files, data folder, file size, the 48-bit time tag, housekeeping, temperature warning, sync window, the PLL lock wait (how long a board's PLL may take to show its lock before the run fails);
- the **Trigger** setup (each board as its WaveDump settings say; the master self-triggers, the others follow; common external trigger, chained or through a fan-out; software triggers, to each board or to the first; OR in a logic unit), the software trigger rate, and where a Force trigger goes;
- each **board** in cable order: name, link (USB, PCI, A4818, V4718 by USB or network), link number, VME base address, model, channels (**Use what the boards said** takes each board's model and channels from the last board check), RECORD_LENGTH and POST_TRIGGER (with the times), EXTERNAL_TRIGGER, FPIO_LEVEL, TEST_PATTERN, the ADC calibration, MAX_NUM_EVENTS_BLT, its WaveDump files' format and header, its run delay; **Import…** and **Export** of a WaveDump configuration file;
- its **trigger** (on a board whose channels trigger in the setup): the CHANNEL_TRIGGER of every channel with a mode, and every channel's TRIGGER_THRESHOLD in a grid; else what triggers the board instead;
- its **Channels**: ENABLE_INPUT, BASELINE_LEVEL (%) or DC_OFFSET, TRIGGER_THRESHOLD, CHANNEL_TRIGGER, PULSE_POLARITY, the baseline to expect, and what the channel does in this setup, with *apply to all channels*;
- **WRITE_REGISTER** (`ADDRESS DATA MASK` in hex, one per line, as WaveDump's), and **What this board gets**: the exact CAENDigitizer calls in WaveDump's order, then what the run does with the board (clock sync, calibration, baselines, the start).

The **Note** says what the runs are about; the **Check** says what the DAQ program would refuse. **Same window on all…** gives every board the same window in time; **Set all thresholds…** one TRIGGER_THRESHOLD to every channel; **Import WaveDump file…** adds a board from a WaveDump file. Edits are kept on the server (also over a restart); **Save** writes a `.json` file; **Send to boards** gives the boards the configuration as it is now. Each edit names the version of the configuration it started from: when someone else changed it meanwhile, your changes are put onto theirs (a real clash is refused with a message). **Save** never replaces the server's own files, a run's records, the `NAME.json` beside a data file, or an existing file that is not a configuration.

## Tools page

- **Overview of all channels**: baseline, noise σ or peak of every channel of every board as a heat map, live or for a file; each board its own color range.
- **Board housekeeping**: live or for a data file (from its `_hk.csv`, or the ROOT file's `hk` tree): each board's ADC temperatures, event rate, data rate, events in its memory, events, and status bits over the run, and every value of the newest reading.
- **Data file**: open a `.raw` or ROOT file: its waveforms on the Run page, its overview, a ROOT file of it, **every board per trigger** (its run's `RUN_built.root`), **WaveDump files** of its board, a **text file** of some of its events.
- **Boards**: what each board said at the last check (model and memory, serial, firmware, channels, ADC, clock and PLL, hottest ADC, failures, warnings), and its registers as that check read them, with a filter; the **manual controller** (operators, no run going): read or write one register in hex, or send a command (SendSWtrigger, Calibrate, ClockSync, ClearData, Reset); a click on a register fills it in; the next run resets the board and programs it from the configuration.
- **ROOT conversions**: the queue and the last ones (ROOT files, event building, WaveDump files). At most 20 are queued per user; a conversion is skipped when the data folder has less than twice the data free.

A new tool is one module in `static/js/tools/`, listed in `tools/index.js`, with its texts in `i18n/zh.json` and `i18n/ja.json` (`./run_tests.sh` says which are missing).

## Settings and Users

**Settings**: the server's settings (the configuration file, the CAEN library folder and whether libCAENDigitizer is found, the simulator and its options, the save folder and the data folders, ROOT and the event building after the run) and this browser's theme, language (English, 中文, 日本語) and layout. The CAEN library folder is for admins: its libraries run as the service account, so it must belong to root or to that account and must not be writable by others; empty means the system's (`/usr/lib`). `/`, the service account's home and folders holding the server's own files cannot be data or save folders. **Users** (admins): the accounts, whether guests may look in, and the activity log.

Every page works in light and dark and in every language; the dividers can be dragged.

## Safety

The server listens on 127.0.0.1 only and answers only to local addresses, so it is reached through ssh and cannot be tricked into answering another website. Passwords are kept as salted scrypt hashes; the sign-in cookie cannot be read by scripts and is never sent by other websites; every change must come from the page itself; five wrong passwords pause a name for 30 s. Requests with NaN or Infinity are refused, and what goes to the page is strict JSON. The server runs as the service account, never as root; the CAEN library runs only in the DAQ program's processes (a run, the board check, Send to boards, the manual controller), never in the server. The page never reads the server's own files (accounts, sign-ins, settings), also not as a WaveDump file to import.
