# The data files

Back to the [README](../../../README.md). The code here needs no web server: `rawdata.py` (the boards' event format and the `.raw` files), `config.py` (the configuration, its check, and every board's CAENDigitizer calls), `models.py` (the board models), `wdconfig.py` (WaveDump's configuration files), `rootconv.py` (ROOT files), `eventbuild.py` (every board per trigger), `wavedump_out.py` (WaveDump's output files).

## Where they are

| What | Where |
|---|---|
| The configuration the server opens first | `~/V17webDAQ_data/v17webdaq.json` of the service account (Settings page: *configuration file*). When it is not there yet, the server starts with the lab's setup and **Save** writes it there |
| Each board's data | `DATA_FOLDER/RUN_BOARD.raw` (the data folder of the configuration; by default `~/V17webDAQ_data/`, which the service account must be able to write), e.g. `run00012_b426.raw` (the run number is one more than the highest in the data folder); a new file `_001.raw`, `_002.raw`, … at the file size of the configuration |
| Their settings and note | the header of each `.raw` file, and `NAME.json` next to it (the configuration, the note — it follows edits during the run — and the run's facts) |
| ROOT files | `NAME.root` next to `NAME.raw`, after the run (`NAME.root.part` until it is checked) |
| Every board per trigger | `RUN_built.root` beside the run's files, after every run of several boards with one trigger for all or the clock chain (Settings), or from the Data file tool |
| WaveDump's files | `RUN_BOARD_wavedump/` beside the board's files, after the run (Configuration: *WaveDump files*) or from the Data file tool; `.part` until done |
| Text export | the Data file tool: events *from … count* (at most 1000) and channels as a download |
| Board housekeeping | `RUN_BOARD_hk.csv` next to the board's data (in the run folder's `hk/` when no data are kept), below |
| Run records | `<save folder>/<date>_<time>/`: `config.json`, `daq.log`, `status.json`, `run.json`, `live/`, `rootconv.log`; the save folder is a server setting (default `~/V17webDAQ_data`, beside the data files) |
| Simulator data | `DATA_FOLDER/simulated/`, numbered on their own (`run00001`, …), never among the real runs' files |
| Server settings | `~/.config/v17webdaq/web.json` of the service account |
| Accounts, sign-ins, activity log, the configuration being edited, the run being followed, board checks | `~/.local/state/v17webdaq/` of the service account (only that account can read it) |

## `.raw` files

They keep the board's stream exactly as `CAEN_DGTZ_ReadData` delivered it (lossless): a 16-byte prefix (`V17RAW01`, the header length, zero), a JSON header (the board's model, serial, firmware, sample time, every call it was given, its DC offsets, baselines and thresholds, the run's configuration and note), then the board's 32-bit little-endian words, block after block. Each event (UM3148, *Waveform Recording Event Structure*):

- word 0 = `1010` (bits 31–28) and the event size in words, the 4 header words included (27–0);
- word 1 = board ID (31–27, the GEO address), board fail (26), PATTERN (23–8), channel mask 7–0;
- word 2 = channel mask 15–8 (31–24), event counter (23–0);
- word 3 = the trigger time tag in 8 ns: 31 bits with an overflow flag, or with the 48-bit extended time tag (0x811C bits 22–21 = 10) its low 32 bits, the upper 16 in the PATTERN field;
- then every channel of the mask, lowest first, two 14-bit samples per word (sample 2i in bits 13–0, 2i+1 in bits 29–16).

`python -m v17webdaq.core.rawdata FILE.raw` says what a file holds; `v17webdaq.core.rawdata.RawFile` reads one in Python (`len(f)`, `f.event(k)`, `f.headers()`, `f.batches()`). A file whose end is cut off or filled with zeros (a full disk, a crash) is read up to there: every complete event before it is kept, and the file counts as *truncated*.

**Board names** are part of the file names and of the ROOT branch names: letters, digits and `_ . -`, at most 32. A name may not be `built`, may not end in `_` and three digits (`b0_001` is the second file of `b0`), and no two boards may have names that are the same in lower case or as branch names (`b.2` and `b_2`).

## ROOT files

One TTree `events` per board file, one entry per trigger: `event_counter` (UInt_t, 24 bits: WaveDump's *Event Number*), `ttt` (UInt_t, the time tag word as sent), `timestamp` (ULong64_t, 8 ns since the board's start: the 48-bit tag, or the 31-bit one made continuous over its wraps), `time_ns`, `board_id`, `board_fail`, `pattern`, `ch_mask`, `n_samples`, and `ch0`, `ch1`, … (UShort_t[n_samples], raw ADC counts) for each channel read out; plus the strings `settings` (the header) and `note`, and a TTree `hk`: the board's housekeeping file, one entry per reading, a Double_t branch per column (an empty cell is NaN). In PyROOT: `t = ROOT.TFile("run00012_b426.root").events; t.GetEntry(0); list(t.ch0)`. Each file is read back and compared with the `.raw` file before it gets its name. By hand: `python -m v17webdaq.core.rootconv NAME.raw`.

## Every board per trigger: `RUN_built.root`

TTree `events`, one entry per event of the first board (the reference): `event_counter`, `timestamp`, `time_ns`, `n_boards`, `complete`, and per board `BOARD_found`, `BOARD_timestamp`, `BOARD_dt_ns`, `BOARD_event_counter` (0 where the board has no event) and `BOARD_chN` (UShort_t[n], zeros where the board has no event).

Each board's time tag starts at its own start, and boards on independent clocks run some ppm apart, so each board's times are **mapped onto the reference's** (an offset and a rate): first from the events at the start of the run (the pairs whose times *between* triggers agree, also when a board missed the first triggers or the master recorded a start pulse the others did not), then followed through the run and refitted as it goes. An event matches when its mapped time is within the sync window (`sync_window_ns`, 1000 ns by default) of the reference event's; each event goes into one entry at most. The `settings` string says per board its offset (ns) and rate (ppm), how many events were `found`, and `ids_differ`: how many found events have an event counter other than the reference's (0 with a common trigger where no board lost one). A run without one trigger for all its boards and without the clock chain is not built.

By hand: `python -m v17webdaq.core.eventbuild RUN_BOARD.raw [OUT.root] [--window NS]`; exit code 0 built and checked, 1 built but its entries differ from the triggers, 2 failed, 3 skipped (the boards cannot be matched).

## WaveDump's files: `RUN_BOARD_wavedump/`

What WaveDump would have written for the board (UM2091, OUTPUT_FILE_FORMAT and OUTPUT_FILE_HEADER): one file per channel read out, every event appended in turn, every part of the board's data in order.

- **ASCII**: `waveN.txt`, one sample per line; with the header, before each event: `Record Length`, `BoardID`, `Channel`, `Event Number`, `Pattern`, `Trigger Time Stamp`, `DC offset (DAC)`.
- **BINARY**: `waveN.dat`, the samples as 16-bit unsigned integers (little-endian); with the header, six 32-bit words before each event: event size in bytes (24 + 2 × samples), board ID, pattern, channel, event counter, trigger time tag.

By hand: `python -m v17webdaq.core.wavedump_out RUN_BOARD.raw [OUT_FOLDER] [--format ASCII|BINARY] [--header|--no-header]`.

## WaveDump's configuration files

`wdconfig.py` reads and writes WaveDump's configuration files (UM2091 chap. 4: `[COMMON]`, `[n]` per channel, `@ON`/`@OFF`, `#` comments, every OPEN variant). On the Configuration page, **Import…** of a board reads one (from the server, this computer or pasted) and says which lines it did not use; **Export** writes the board's settings as such a file, to run WaveDump with the same settings.

## Board housekeeping: `RUN_BOARD_hk.csv`

Every *housekeeping* seconds (Configuration, Run; 5 s) a row: `time` (Unix s), `run_s`, each read-out channel's ADC temperature `temp_chN` (°C, 0x1nA8) and `temp_max`, the Acquisition Status `acq_status` (0x8104) and its bits `running`, `full`, `pll_ok`, `clock_external`, `board_ready`, `shutdown`, `over_temperature`, the Board Failure Status `failure` (0x8178), the events in the board's memory `events_stored` (0x812C), and `events`, `rate_hz`, `mbps` worked out between two readings. A value the board cannot give is left out. The last row is read after the stop.
