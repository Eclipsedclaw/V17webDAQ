"""The DAQ program of V17webDAQ: one run of every board of a configuration. The web server starts it apart from
itself (web/wrapper.py), so a run goes on when the server restarts:

    python -m v17webdaq.daq run RUN_FOLDER [--simulate "OPTIONS"] [--lib FOLDER]

RUN_FOLDER/config.json is the run's configuration (written by the server: the configuration, its note, the run's
name). The program prints its log (the server keeps it as daq.log) and writes into RUN_FOLDER:
    status.json        twice a second: the phase, each board's state, counters, files, housekeeping, the sync check
    live/NAME.evt      the newest event of each board, as the board sent it (the page's live waveforms)
    live/combined.set  one event of every board of the same trigger (the page's combined view)
    control/N.done     the answer to the server's command control/N.json: a Force trigger, or a channel's DC
                       offset or threshold during the run
and the data, one stream per board, as the board sent it: DATA_FOLDER/RUN_BOARD.raw (and _001.raw, ... when a file
reaches file_mb; core/rawdata.py), and every board's housekeeping (its ADC temperatures, status registers, events
in its memory) every run.hk_s seconds in DATA_FOLDER/RUN_BOARD_hk.csv.

The boards share one bridge (the V1718: one USB link, one VME bus), so every call to them is made from one thread,
board after board; a writer thread per board puts the blocks into its file and makes the live views. A run, in this
order: open every board and check it (waveform recording firmware, the model, the channels, its clock and PLL);
reset it and program it (core/config.py: plan(), WaveDump's calls); with the clock chain the Software Clock Sync
from the first board to the last; the ADC calibration (WaveDump's at its start); BASELINE_LEVEL: software triggers,
the baseline of each channel measured and its DC offset moved until the baseline is at its level, then the
threshold set from it (WaveDump's Set_relative_Threshold); then the start, the last board first and the master last
(a trigger the master passes on must find the others running): each board started by its command, armed for its
first TRG-IN pulse (which the master sends right after it is armed: the start pulse) or for its S-IN. The run ends
at its run time, when the first board has max_events events, on SIGTERM, SIGINT or SIGHUP (Stop on the page), when
a board fails or switches its channels off (over temperature): SWStopAcquisition to every board, the master first;
each board is read until its memory is empty (at most STOP_LIMIT_S); then closed. Exit code 0: every board read to
its end and nothing went wrong; 1: anything else.
"""

from __future__ import annotations

import json
import math
import os
import queue
import signal
import sys
import threading
import time
from collections import deque

import numpy as np

from v17webdaq import __version__
from v17webdaq.core import config as C
from v17webdaq.core import models, rawdata
from v17webdaq.daq.boards import (BOARD_READY, BoardError, acq_status, housekeeping, open_board, pll_problem, send_step,
                                  wait_dac, wait_pll)
from v17webdaq.daq.sync import SyncCheck

STATUS_S = 0.5
LIVE_S = 0.25               # the newest event of a board is written at most this often
SET_S = 0.3                 # the combined set at most this often
SYNC_S = 0.5
IDLE_S = 0.002              # no board had data: this pause before the next round
DRAIN_QUIET_S = 0.3         # after the stop: a board with nothing to read this long, and nothing in its memory, is done
STOP_LIMIT_S = 30.0         # still reading this long after the stop: the reading ends there
SILENT_WARN_S = 10.0
START_REMIND_S = 60.0
RATE_WINDOW_S = 10.0
BASELINE_ITERATIONS = 8
BASELINE_EVENTS = 2
BASELINE_TOLERANCE = 0.002  # of the ADC range (33 counts of 14 bits)
DAC_SETTLE_S = 0.1          # after a DC offset change, before the baseline is measured again
CALIBRATION_S = 5.0
QUEUE_BLOCKS = 256          # blocks waiting for a board's writer; more: the reading waits (the board's memory fills)
PICK_KEEP = 64              # the newest events each board keeps for the combined view
LIVE_MAX_BYTES = 8 << 20
STAT_KEYS = ("events", "rate_hz", "mbps")


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:.6g}"
    return str(v).replace(",", ";")


def stamp() -> str:
    return time.strftime("%H:%M:%S")


def finite(value):
    """value with every number that is not finite as None (JSON has no NaN; the browser refuses a file with one)."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [finite(v) for v in value]
    return value


def write_json(path: str, data) -> None:
    tmp = f"{path}.part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(finite(data), f, allow_nan=False)
    os.replace(tmp, path)


def cut_event(data, o: int, ettt: bool, max_bytes: int) -> bytes:
    """The event at offset o, as bytes, at most max_bytes long: a longer one keeps the first samples of every channel."""
    size = (int.from_bytes(bytes(data[o:o + 4]), "little") & 0x0FFFFFFF) * rawdata.WORD
    if size <= max_bytes:
        return bytes(data[o:o + size])
    ev = rawdata.decode_event(data, o, ettt)
    keep = max(2, ((max_bytes - rawdata.HEADER_BYTES) // (2 * max(1, len(ev.channels)))) & ~1)
    return rawdata.encode_event(ev.event_counter, ev.timestamp, ev.channels, ev.waveforms[:, :keep], ev.board_id,
                                ev.board_fail, ev.pattern, ettt)


class BoardRun:
    """One board during the run: its connection, facts, file and counters."""

    def __init__(self, k: int, cfg_board: C.Board, n: int):
        self.k, self.cfg, self.name = k, cfg_board, cfg_board.name
        self.address = C.address_text(cfg_board)
        self.role = C.role(k, n)
        self.board = None
        self.facts: dict = {}
        self.model: models.Model | None = None
        self.state = "waiting"
        self.message = ""
        self.writer: rawdata.RawWriter | None = None
        self.events = 0
        self.bytes = 0
        self.blocks = 0
        self.first_counter = self.last_counter = None
        self.last_timestamp = None
        self.ended = ""             # "drained", "time-out", "error"
        self.error = ""
        self.done = False
        self.write_failed = False
        self.board_fail = False
        self.started = False        # the board said it runs (0x8104), or sent data
        self.last_data = None
        self.quiet_since = None
        self.live_at = 0.0
        self.picks: deque = deque(maxlen=PICK_KEEP)    # (counter, timestamp, event bytes)
        self.history: deque = deque()
        self.monitors: dict = {}
        self.hk_state: dict = {}
        self.hk_prev: dict | None = None
        self.stats: dict = {}
        self.hk_file: str | None = None
        self.hk_out = None
        self.hk_cols: list | None = None
        self.temp_warned = False
        self.pll_warned = False
        self.shutdown = False
        self.sync_q: deque = deque()
        self.id_wraps = 0
        self.id_prev = None
        self.ts_wraps = 0
        self.ts_prev = None
        self.ettt: bool | None = None       # the board's events carry the 48-bit time tag (read back after configuring)
        self.applied: list = []
        self.record_length = cfg_board.record_length
        self.post_trigger = cfg_board.post_trigger
        self.pre_trigger = C.pre_trigger(cfg_board)
        self.dacs: dict = {}
        self.thresholds: dict = {}
        self.baselines: dict = {}
        self.warned_silent = False
        self.format_warned = False
        self.live_cut_warned = False
        self.queue: queue.Queue = queue.Queue(maxsize=QUEUE_BLOCKS)
        self.thread: threading.Thread | None = None
        self.lock = threading.Lock()

    def view(self, now: float) -> dict:
        with self.lock:
            hist = list(self.history)
        rate = mbps = None
        if len(hist) >= 2 and hist[-1][0] > hist[0][0]:
            dt = hist[-1][0] - hist[0][0]
            rate = (hist[-1][1] - hist[0][1]) / dt
            mbps = (hist[-1][2] - hist[0][2]) / dt / 1e6
        files = []
        if self.writer is not None:
            for p in self.writer.files:
                try:
                    files.append({"path": p, "size": os.path.getsize(p)})
                except OSError:
                    files.append({"path": p, "size": None})
        f = self.facts
        m = self.model
        return {"index": self.k, "name": self.name, "uri": self.address, "address": self.address, "role": self.role,
                "state": self.state, "message": self.message, "model": f.get("model") or self.cfg.model,
                "serial": f.get("serial"), "fw_type": f.get("firmware"),
                "fw_version": f"ROC {f.get('roc_fw', '?')}, AMC {f.get('amc_fw', '?')}" if f else None,
                "roc_fw": f.get("roc_fw"), "amc_fw": f.get("amc_fw"), "channels": f.get("channels"),
                "adc_bits": f.get("adc_bits"), "adc_msps": m.msps if m else None,
                "sample_ns": m.sample_ns if m else None, "record_length": self.record_length,
                "post_trigger": self.post_trigger, "pre_trigger": self.pre_trigger,
                "events": self.events, "bytes": self.bytes, "rate": rate, "mbps": mbps,
                "first_trigger": self.first_counter, "last_trigger": self.last_counter,
                "last_timestamp": self.last_timestamp, "stop_record": None, "ended": self.ended, "files": files,
                "monitors": self.monitors, "stats": self.stats, "hk_file": self.hk_file, "extended_ttt": self.ettt,
                "error_flags": self.monitors.get("failure", 0) or 0, "board_fail": self.board_fail,
                "clock_external": f.get("clock_external"), "pll_ok": f.get("pll_ok"),
                "dacs": {str(c): v for c, v in self.dacs.items()},
                "thresholds": {str(c): v for c, v in self.thresholds.items()},
                "baselines": {str(c): v for c, v in self.baselines.items()},
                "age": None if self.last_data is None else now - self.last_data}


class Run:
    def __init__(self, run_dir: str | None, simulate: str | None = None, lib_folder: str = "",
                 config_path: str | None = None, out=None):
        """A run of RUN_FOLDER/config.json; or (run_dir None) the boards of config_path without a run folder, for
        Send to boards (connect, configure, prepare without data files; the log goes to out)."""
        self.run_dir = os.path.abspath(run_dir) if run_dir else None
        self.out = out or sys.stdout
        if self.run_dir:
            with open(os.path.join(self.run_dir, "config.json"), encoding="utf-8") as f:
                doc = json.load(f)
            self.cfg = C.from_dict(doc["config"])
            self.note = doc.get("note", "")
            self.run_name = doc.get("run_name") or os.path.basename(self.run_dir)
        else:
            self.cfg, self.note = C.load_config(config_path)
            self.run_name = "send"
            doc = {}
        self.doc = doc
        self.simulate = simulate
        self.lib_folder = lib_folder
        active = [b for _, b in self.cfg.active()]
        n = len(active)
        self.boards = [BoardRun(k, b, n) for k, b in enumerate(active)]
        self.crate = None
        self.phase = "starting"
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.stop_reason = ""
        self.stop_requested = ""
        self.kill_requested = False
        self.t_start = None
        self.mono_start = None
        self.stop_sent = False
        self.stopping_since = None
        self.reading_started = False
        self.hw_start = n > 0 and C.start_kind(self.cfg, 0) != "command"     # the master waits for a signal
        self.armed_at = None
        self.master_skip = 0            # the master's first event is the start pulse (no other board has it)
        self.live_dir = os.path.join(self.run_dir, "live") if self.run_dir else None
        self.status_path = os.path.join(self.run_dir, "status.json") if self.run_dir else None
        self.control_dir = os.path.join(self.run_dir, "control") if self.run_dir else None
        self._last_status = 0.0
        self._log_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self.set_key = None
        self.changes: list[dict] = []
        self.common = n > 1 and C.common_trigger(self.cfg)
        self.same_clock = n > 1 and self.cfg.run.clock == "chain"
        self.sync, self.sync_why = None, ""
        if n < 2:
            self.sync_why = "one board"
        elif not self.common:
            self.sync_why = "each board triggers by itself"

    # ---- output ----
    def log(self, text: str, level: str = "") -> None:
        prefix = {"error": "ERROR: ", "warning": "WARNING: "}.get(level, "")
        with self._log_lock:
            self.out.write(f"{stamp()} {prefix}{text}\n")
            self.out.flush()
        if level == "error":
            self.errors.append(text)
        elif level == "warning":
            self.warnings.append(text)

    def status(self, force: bool = False) -> None:
        now = time.monotonic()
        if self.status_path is None:
            return
        if not force and now - self._last_status < STATUS_S:
            return
        self._last_status = now
        boards = [b.view(now) for b in self.boards]
        t = 0.0 if self.mono_start is None else (now - self.mono_start)
        data = {"phase": self.phase, "run_name": self.run_name, "pid": os.getpid(), "version": __version__,
                "simulator": self.simulate is not None, "started": self.t_start, "t": t,
                "duration": self.cfg.run.duration_s, "max_events": self.cfg.run.max_events,
                "sync": self.cfg.run.clock, "clock": self.cfg.run.clock, "start": self.cfg.run.start,
                "setup": self.cfg.trigger.setup, "boards": boards,
                "matching": self.sync.view() if self.sync else {"applies": False, "why": self.sync_why},
                "events": sum(b["events"] for b in boards), "bytes": sum(b["bytes"] for b in boards),
                "stop_reason": self.stop_reason, "stop_requested": self.stop_requested,
                "errors": self.errors[-20:], "warnings": self.warnings[-20:], "time": time.time(),
                "changes": self.changes[-200:], "master_skip": self.master_skip,
                "force_targets": [self.boards[k].name for k in C.force_targets(self.cfg)]}
        try:
            write_json(self.status_path, data)
        except OSError as err:
            print(f"{stamp()} WARNING: cannot write {self.status_path}: {err}", flush=True)

    def set_phase(self, phase: str) -> None:
        self.phase = phase
        self.status(force=True)

    def board_error(self, br: BoardRun, message: str) -> None:
        with self._state_lock:
            br.state, br.message, br.ended, br.error = "error", message, "error", message
        self.log(f"{br.name}: {message}", "error")

    def write_error(self, br: BoardRun, err: Exception) -> None:
        br.write_failed = True
        self.board_error(br, f"cannot write the data: {err}")

    # ---- signals ----
    def on_signal(self, number, _frame) -> None:
        if self.stop_requested and self.stopping_since is not None:
            self.kill_requested = True
        if not self.stop_requested:
            self.stop_requested = signal.Signals(number).name

    def stop_before_start(self) -> bool:
        if not self.stop_requested:
            return False
        if not self.stop_reason:
            self.stop_reason = f"Stop ({self.stop_requested}) before the start"
            self.log(f"Stop ({self.stop_requested}) before the boards were started: the run ends without data")
        return True

    # ---- the run ----
    def config_errors(self) -> bool:
        """The page's configuration check, again here: a configuration with errors (an unknown setup, a value out of
        range, cables that cannot work) is refused before any board is touched, however the run was started."""
        bad = [p for p in C.check_config(self.cfg, check_paths=False) if p.level == "error"]
        for p in bad:
            self.log(f"the configuration has an error ({p.where}): {p.message}", "error")
        return bool(bad)

    def main(self) -> int:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, self.on_signal)
        try:
            self.run()
        except Exception as err:
            self.log(f"internal error: {err!r}", "error")
        code = 0 if self.boards and not self.errors and all(b.ended == "drained" for b in self.boards) else 1
        try:
            self.summary()
        except Exception as err:
            self.log(f"internal error in the summary: {err!r}", "error")
            code = 1
        finally:
            self.set_phase("finished" if code == 0 else "failed")
        return code

    def run(self) -> None:
        os.makedirs(self.live_dir, exist_ok=True)
        os.makedirs(self.control_dir, exist_ok=True)
        cfg = self.cfg
        n = len(self.boards)
        self.log(f"V17webDAQ v{__version__}: run {self.run_name}, {n} board(s), "
                 + (f"clocks {cfg.run.clock}, start {cfg.run.start}, " if n > 1 else "")
                 + f"trigger setup {cfg.trigger.setup}" + (", SIMULATOR (no hardware)" if self.simulate is not None else ""))
        if not self.boards:
            self.log("no board is switched on in the configuration", "error")
            return
        if self.config_errors():
            return
        try:
            if self.connect() and self.configure() and self.prepare() and self.arm_and_start():
                self.take_data()
        except Exception as err:
            self.log(f"internal error: {err!r}", "error")
        finally:
            try:
                if self.reading_started:
                    self.stop_all()
            except Exception as err:
                self.log(f"internal error while stopping the boards: {err!r}", "error")
            finally:
                self.close_all()

    def connect(self) -> bool:
        self.set_phase("connecting")
        if self.simulate is not None:
            from v17webdaq.daq.sim import Crate, layout_of
            try:
                self.crate = Crate(self.simulate, [b.cfg for b in self.boards], layout_of(self.cfg))
            except ValueError as err:
                self.log(str(err), "error")
                return False
        for br in self.boards:
            if self.stop_before_start():
                return False
            br.state = "connecting"
            self.status()
            try:
                br.board = open_board(br.cfg, self.crate, self.lib_folder)
                br.facts = br.board.identify()
            except BoardError as err:
                self.board_error(br, str(err))
                return False
            problem = self.check_board(br)          # first: a PLL that is still locking gets its time there
            f = br.facts
            self.log(f"{br.name} ({br.address}, {br.role}): {f.get('model', '?')} serial {f.get('serial', '?')}, "
                     f"{f.get('channels', '?')} channels, {f.get('adc_bits', '?')} bit, ROC {f.get('roc_fw', '?')}, "
                     f"AMC {f.get('amc_fw', '?')} ({f.get('firmware', '?')}), clock "
                     f"{'CLK-IN' if f.get('clock_external') else 'internal'}, PLL {'locked' if f.get('pll_ok') else 'NOT locked'}")
            if problem:
                self.board_error(br, problem)
                return False
            br.state = "connected"
        return True

    def check_board(self, br: BoardRun) -> str:
        f = br.facts
        if f.get("firmware") == "DPP":
            return (f"it runs a DPP firmware (AMC {f.get('amc_fw')}); WaveDump and V17webDAQ need the waveform recording "
                    "firmware: load it with caen-toolbox dig1 upgrade, then power-cycle (the runbook, step 3)")
        fam = models.FAMILY_CODES.get(f.get("family_code")) or models.family(f.get("model", ""))
        if fam not in models.MODELS:
            return f"it is a {f.get('model', '?')}: V17webDAQ drives 725 and 730 boards only"
        want = models.family(br.cfg.model)
        if want and fam != want:
            return f"it is a {f.get('model')}; the configuration says {br.cfg.model}: correct the model there"
        br.model = models.from_board(f)
        if f.get("channels") and f["channels"] != len(br.cfg.channels):
            return (f"it has {f['channels']} channels; the configuration has {len(br.cfg.channels)}: set its channels to "
                    f"{f['channels']} on the Configuration page (or Use what the boards said)")
        if f.get("pll_ok") is False:            # identify() reads 0x8104 twice at once: give a latched unlock its time
            values = [f["acq_status"]] if "acq_status" in f else []
            locked = False
            if br.board is not None:
                try:
                    locked, values = wait_pll(br.board, self.cfg.run.pll_timeout_s)
                except BoardError as err:
                    return str(err)
            if not locked:
                return self.pll_text(br, values)
            f.update(acq_status(values[-1]), acq_status=values[-1])
        if f.get("board_ready") is False:
            self.log(f"{br.name}: not ready yet (0x8104 bit 8 = 0: its PLL and ADCs are not lined up yet, "
                     f"0x{f.get('acq_status', 0):08X}); the calibration and the start follow", "warning")
        ext = f.get("clock_external")
        if self.same_clock:
            if br.k == 0 and ext:
                return ("the master of the clock chain runs on CLK-IN: it must run on its internal clock (SW2 = INT, PLL "
                        "file ref50_pll_out62_5)")
            if br.k > 0 and ext is False:
                return ("it runs on its internal clock, but the clock chain needs its clock from CLK-IN: connect CLK-OUT of "
                        "the board before it to its CLK-IN, set SW2 to EXT and load the PLL file ref62_5_pll_out62_5")
        elif ext:
            self.log(f"{br.name}: it takes its clock from CLK-IN (SW2 = EXT) while the run's clocks are independent", "warning")
        return ""

    def pll_text(self, br: BoardRun, values: list[int], when: str = "") -> str:
        """Why the board's PLL shows no lock, for its place: a board further down a clock chain takes its clock from
        the board before it; the master and every board on independent clocks run on their own."""
        fed_by = self.boards[br.k - 1].name if self.same_clock and br.k > 0 else ""
        return pll_problem(values, self.cfg.run.pll_timeout_s, fed_by, self.same_clock and br.k == 0, when)

    def check_plls(self, when: str) -> bool:
        """Every board's PLL locked, each given up to run.pll_timeout_s (wait_pll); else the board's error."""
        for br in self.boards:
            try:
                locked, values = wait_pll(br.board, self.cfg.run.pll_timeout_s)
            except BoardError as err:
                self.board_error(br, str(err))
                return False
            if not locked:
                self.board_error(br, self.pll_text(br, values, when))
                return False
            if not values[-1] & BOARD_READY:
                self.log(f"{br.name}: {when}its PLL is locked, but it is not ready yet (0x8104 bit 8 = 0, 0x{values[-1]:08X}); "
                         "the calibration follows")
        return True

    def configure(self) -> bool:
        self.set_phase("configuring")
        for br in self.boards:
            if self.stop_before_start():
                return False
            br.state = "configuring"
            self.status()

            def took(s, br=br):
                br.applied.append(s.text())
                self.log(f"  {br.name}: {s.text()}" + (f"   ({s.why})" if s.why else ""))
            try:
                for s in C.plan(self.cfg, br.k, br.model):
                    send_step(br.board, s, took, lambda text, br=br: self.log(f"{br.name}: {text}", "warning"))
                    if s.call == "SetChannelDCOffset":
                        br.dacs[s.args[0]] = s.args[1]
                    elif s.call == "SetChannelTriggerThreshold":
                        br.thresholds[s.args[0]] = s.args[1]
            except BoardError as err:
                self.board_error(br, str(err))
                return False
            br.ettt = self.cfg.run.extended_ttt and self.ettt_kept(br)
            try:
                br.record_length = br.board.get("GetRecordLength")
                br.post_trigger = br.board.get("GetPostTriggerSize")
                br.pre_trigger = max(0, br.record_length - int(round(br.record_length * br.post_trigger / 100.0)))
            except BoardError as err:
                self.log(f"{br.name}: cannot read the record length back: {err}", "warning")
            ns = br.model.sample_ns
            self.log(f"{br.name}: record {br.record_length} samples ({br.record_length * ns / 1000:g} µs), "
                     f"post trigger {br.post_trigger} %, {ns:g} ns per sample")
            if br.record_length != br.cfg.record_length:
                self.log(f"{br.name}: the board made the record {br.record_length} samples (asked: {br.cfg.record_length})",
                         "warning")
            br.state = "configured"
        # after the Reset: with the clock chain the check follows the clock sync (prepare), else here
        return self.same_clock or self.check_plls("after its Reset ")

    def prepare(self, files: bool = True) -> bool:
        """The clock sync of a chain, the ADC calibration, the baselines; then (files) the data files and readout
        buffers."""
        self.set_phase("preparing")
        if self.same_clock:
            for br in self.boards:                  # from the first board to the last (UM5118, 0x813C)
                if self.stop_before_start():
                    return False
                try:
                    br.board.write_register(C.REG_CLOCK_SYNC, 1)
                except BoardError as err:
                    self.board_error(br, f"Software Clock Sync: {err}")
                    return False
                time.sleep(0.02 if self.simulate is None else 0)
            self.log("clock chain: Software Clock Sync sent from the first board to the last")
            # the sync re-aligns the PLLs' outputs: a lock lost for a moment is normal (UM5118, 0x813C), so wait for it
            if not self.check_plls("after the clock sync "):
                return False
        for br in self.boards:
            if self.stop_before_start():
                return False
            br.state = "calibrating"
            self.status()
            if models.is_s_version(br.facts.get("version_name") or br.facts.get("model", "")):
                self.log(f"{br.name}: an S version: no ADC calibration needed")
            elif br.cfg.startup_calibration or self.same_clock:
                t0 = time.monotonic()
                try:
                    br.board.calibrate()
                    self.wait_calibration(br)
                except BoardError as err:
                    self.board_error(br, f"the ADC calibration failed: {err}")
                    return False
                self.log(f"{br.name}: ADCs calibrated ({time.monotonic() - t0:.1f} s)"
                         + (" (needed after the clock sync)" if self.same_clock and not br.cfg.startup_calibration else ""))
            if not self.baselines(br):
                return False
            br.state = "configured"
        if not files:
            return True
        for br in self.boards:
            try:
                br.board.open_readout()
            except BoardError as err:
                self.board_error(br, str(err))
                return False
            if self.cfg.run.write_raw:
                try:
                    data_dir = self.data_dir()
                    os.makedirs(data_dir, exist_ok=True)
                    br.writer = rawdata.RawWriter(os.path.join(data_dir, f"{self.run_name}_{br.name}"),
                                                  self.file_header(br), self.cfg.run.file_mb << 20,
                                                  on_file=lambda p, b=br: self.log(f"{b.name}: data file {p}"))
                except OSError as err:
                    self.log(f"{br.name}: cannot prepare the data file: {err}", "error")
                    return False
        return True

    def data_dir(self) -> str:
        return os.path.expanduser(self.cfg.run.data_dir)

    def wait_calibration(self, br: BoardRun) -> None:
        chans = [c for c, ch in enumerate(br.cfg.channels) if ch.enabled]
        t0 = time.monotonic()
        while time.monotonic() - t0 < CALIBRATION_S:
            try:
                if all(br.board.read_register(0x1088 + 0x100 * c) >> 3 & 1 for c in chans):
                    return
            except BoardError:
                return
            time.sleep(0.01)
        self.log(f"{br.name}: the calibration-done flag (0x1n88 bit 3) did not come within {CALIBRATION_S:g} s", "warning")

    def measure(self, br: BoardRun, chans: list[int]) -> dict | None:
        """The baseline of these channels: the median of every sample of BASELINE_EVENTS software-triggered events."""
        b = br.board
        got = []
        b.call("ClearData")
        b.call("SWStartAcquisition")
        time.sleep(0.02)
        for _ in range(BASELINE_EVENTS):
            b.call("SendSWtrigger")
            time.sleep(0.003)
        t0 = time.monotonic()
        while len(got) < BASELINE_EVENTS and time.monotonic() - t0 < 2.0:
            data = b.read_data()
            if data:
                offs: list = []
                rawdata.scan(data, offsets=offs)
                got += [rawdata.decode_event(data, o) for o in offs]
            else:
                time.sleep(0.005)
        b.call("SWStopAcquisition")
        for _ in range(4):                      # what came after: not part of the run
            if not b.read_data():
                break
        if not got:
            return None
        out = {}
        for c in chans:
            ws = [ev.waveform(c) for ev in got if ev.waveform(c) is not None]
            if ws:
                out[c] = float(np.median(np.concatenate(ws)))
        return out

    def baselines(self, br: BoardRun) -> bool:
        """BASELINE_LEVEL: move each channel's DC offset until its baseline is at its level, then its threshold from
        the baseline (WaveDump 3.12's Set_relative_Threshold does the same)."""
        chans = [c for c, ch in enumerate(br.cfg.channels) if ch.enabled and ch.baseline == "level"]
        if not chans:
            return True
        adc = br.model.adc_max
        tol = max(4.0, BASELINE_TOLERANCE * adc)
        target = {c: C.target_baseline(br.cfg.channels[c], adc) for c in chans}
        dac = {c: br.dacs.get(c, C.channel_dac(br.cfg.channels[c])) for c in chans}
        slope = C.DAC_MAX / (1.05 * adc)        # DAC units per ADC count (the DAC range is 5 % wider)
        meas: dict = {}
        br.state = "baselines"
        self.status()
        t0 = time.monotonic()
        try:
            for it in range(BASELINE_ITERATIONS):
                if self.stop_before_start():
                    return False
                got = self.measure(br, chans)
                if got is None:
                    self.log(f"{br.name}: no event came for the baseline (software triggers): the thresholds stay at their "
                             "expected baselines", "warning")
                    break
                meas.update(got)
                off = [c for c in chans if c in got and abs(got[c] - target[c]) > tol]
                if not off:
                    break
                moved = False
                for c in off:
                    new = int(min(C.DAC_MAX, max(0, round(dac[c] + (got[c] - target[c]) * slope))))
                    if new != dac[c]:
                        dac[c] = new
                        wait_dac(br.board, c)
                        br.board.call("SetChannelDCOffset", c, new)
                        moved = True
                if not moved:
                    break
                time.sleep(DAC_SETTLE_S if self.simulate is None else 0.0)
            for c in chans:
                br.dacs[c] = dac[c]
                if c in meas:
                    br.baselines[c] = round(meas[c], 1)
                base = meas.get(c, target[c])
                thr = C.absolute_threshold(br.cfg.channels[c], base, adc)
                br.board.call("SetChannelTriggerThreshold", c, thr)
                br.thresholds[c] = thr
        except BoardError as err:
            self.board_error(br, f"BASELINE_LEVEL: {err}")
            return False
        far = [c for c in chans if c in meas and abs(meas[c] - target[c]) > tol]
        self.log(f"{br.name}: BASELINE_LEVEL in {time.monotonic() - t0:.1f} s: " + ", ".join(
            f"ch{c} {meas.get(c, float('nan')):.0f} (DC offset {dac[c]}, threshold {br.thresholds[c]})" for c in chans))
        if far:
            self.log(f"{br.name}: the baseline of " + ", ".join(f"ch{c} ({meas[c]:.0f}, wanted {target[c]:.0f})" for c in far)
                     + " did not reach its level: a dead channel, or a level the DC offset cannot reach", "warning")
        return True

    def ettt_kept(self, br: BoardRun) -> bool:
        """The 48-bit time tag as the board has it after configuring (0x811C bits 22-21 read back): a board that refused
        or ignored it sends 31-bit time tags, and its files and live views must say so."""
        try:
            kept = (br.board.read_register(C.REG_FRONT_PANEL) & C.ETTT_MASK) == C.ETTT_DATA
        except BoardError as err:
            self.log(f"{br.name}: cannot read 0x811C back ({err}): its time tags taken as 48 bits", "warning")
            return True
        if not kept:
            self.log(f"{br.name}: it did not keep the 48-bit time tag (0x811C bits 22-21): its time tags have 31 bits "
                     "(17.2 s, then they start again; the files say so)", "warning")
        return kept

    def file_header(self, br: BoardRun) -> dict:
        f = br.facts
        return {"format": "v17webdaq-raw", "version": 1, "daq_version": __version__, "run": self.run_name,
                "run_folder": self.run_dir, "note": self.note, "simulator": self.simulate is not None,
                "created": time.strftime("%Y-%m-%d %H:%M:%S"), "clock": self.cfg.run.clock, "start": self.cfg.run.start,
                "sync": "chain" if self.same_clock else "independent", "trigger_setup": self.cfg.trigger.setup,
                "common_trigger": self.common, "extended_ttt": bool(br.ettt),
                "board": {"name": br.name, "address": br.address, "index": br.k, "role": br.role,
                          "model": f.get("model"), "serial": f.get("serial"), "roc_fw": f.get("roc_fw"),
                          "amc_fw": f.get("amc_fw"), "family": br.model.family, "channels": f.get("channels"),
                          "adc_bits": f.get("adc_bits"), "sample_ns": br.model.sample_ns,
                          "record_length": br.record_length, "post_trigger": br.post_trigger,
                          "pre_trigger": br.pre_trigger, "output_format": br.cfg.output_format,
                          "output_header": br.cfg.output_header,
                          "dc_offsets": {str(c): v for c, v in br.dacs.items()},
                          "thresholds": {str(c): v for c, v in br.thresholds.items()},
                          "baselines": {str(c): v for c, v in br.baselines.items()},
                          "polarity": [ch.polarity for ch in br.cfg.channels]},
                "applied": br.applied, "config": C.to_dict(self.cfg)}

    def is_running(self, br: BoardRun) -> bool:
        try:
            return bool(br.board.read_register(0x8104) >> 2 & 1)
        except BoardError:
            return False

    def arm_and_start(self) -> bool:
        self.set_phase("arming")
        cfg = self.cfg
        for br in self.boards:                      # every board's writer, before anything can come
            br.thread = threading.Thread(target=self.writer, args=(br,), name=f"write-{br.name}", daemon=True)
            br.thread.start()
        self.reading_started = True
        for k in C.start_order(cfg):
            br = self.boards[k]
            if self.stop_before_start():
                return False
            mode = C.acquisition_mode(cfg, k)
            try:
                if mode != "SW_CONTROLLED":
                    br.board.call("SetAcquisitionMode", C.ACQMODE[mode])
                if k == 0 and C.start_pulse(cfg):
                    self.start_with_pulse(br)
                else:
                    br.board.call("SWStartAcquisition")
            except BoardError as err:
                self.board_error(br, str(err))
                self.stop_reason = "a board could not start"
                return True
            kind = C.start_kind(cfg, k)
            br.state = "running" if kind == "command" else "armed"
            self.log(f"{br.name}: " + {"command": "started", "trigger": "armed: it starts on its first TRG-IN pulse",
                                       "sin": "armed: it runs while its S-IN is high"}[kind])
        self.armed_at = time.monotonic()
        if self.hw_start:
            self.log("the run starts on the first board's start signal (" + ("its first TRG-IN pulse" if cfg.run.start ==
                     "first_trigger" else "S-IN") + "): waiting for it")
        else:
            self.t_start, self.mono_start = time.time(), time.monotonic()
            self.log("run started" + (" (the boards one after another, the master last)" if len(self.boards) > 1 else ""))
        if self.common:
            self.sync = SyncCheck([b.name for b in self.boards], cfg.run.sync_window_ns, self.same_clock,
                                  [self.master_skip] + [0] * (len(self.boards) - 1))
        self.set_phase("running")
        return True

    def start_with_pulse(self, master: BoardRun) -> None:
        """first_trigger: the start pulse (a software trigger the master passes on TRG-OUT) before the master runs, so
        that no board records it; when the others did not start from it (a board that sends no TRG-OUT while
        stopped), one more pulse once the master runs: then the master's first event is that pulse."""
        master.board.call("SendSWtrigger")
        time.sleep(0.02 if self.simulate is None else 0.005)
        master.board.call("SWStartAcquisition")
        waiting = [b for b in self.boards[1:] if not self.is_running(b)]
        if waiting:
            master.board.call("SendSWtrigger")
            self.master_skip = 1
            time.sleep(0.02 if self.simulate is None else 0.005)
            self.log("start pulse: the others did not start from the master's TRG-OUT while it was stopped, so one more "
                     "went out once it ran: the master's first event is that pulse (no other board has it)", "warning")
            for b in self.boards[1:]:
                if not self.is_running(b):
                    self.log(f"{b.name}: it did not start on the start pulse: check the TRG-OUT -> TRG-IN cable to it and "
                             "that the board before it passes TRG-IN on (EXTERNAL_TRIGGER ACQUISITION_AND_TRGOUT)", "warning")
        self.log(f"start pulse sent: {', '.join(b.name for b in self.boards[1:])} started on it")

    # ---- the data ----
    def writer(self, br: BoardRun) -> None:
        """Puts the board's blocks into its file, then counts them and makes the live views. Never ends silently."""
        last_flush, last_hist = time.monotonic(), 0.0
        try:
            while True:
                item = br.queue.get()
                if item is None:
                    break
                data, t = item
                if br.writer is not None and not br.write_failed:
                    try:
                        br.writer.write(data)
                    except Exception as err:
                        self.write_error(br, err)
                br.blocks += 1
                br.bytes += len(data)
                try:
                    self.analyse(br, data, t)
                except Exception as err:
                    if not br.format_warned:
                        br.format_warned = True
                        self.log(f"{br.name}: data that are not events of the waveform recording firmware: {err}", "warning")
                now = time.monotonic()
                if now - last_hist >= 1.0:
                    with br.lock:
                        br.history.append((now, br.events, br.bytes))
                        while br.history and now - br.history[0][0] > RATE_WINDOW_S:
                            br.history.popleft()
                    last_hist = now
                if br.writer is not None and not br.write_failed and now - last_flush > 1.0:
                    try:
                        br.writer.flush()
                    except Exception as err:
                        self.write_error(br, err)
                    last_flush = now
        except Exception as err:
            self.board_error(br, f"its data writer failed: {err!r}")
        finally:
            if br.writer is not None and not br.write_failed:
                try:
                    br.writer.flush()
                except Exception as err:
                    self.write_error(br, err)
            br.done = True

    def analyse(self, br: BoardRun, data: bytes, now: float) -> None:
        offs: list = []
        sc = rawdata.scan(data, offsets=offs)
        if not offs:
            return
        ettt = self.cfg.run.extended_ttt if br.ettt is None else br.ettt
        words = np.frombuffer(data, dtype="<u4", count=len(data) // 4)
        idx = np.asarray(offs, dtype=np.int64) // 4
        w1, w2, w3 = words[idx + 1], words[idx + 2], words[idx + 3]
        raw_ids = (w2 & np.uint32(0xFFFFFF)).astype(np.int64)
        ids, br.id_wraps = rawdata.unwrap_counter(raw_ids, br.id_wraps, br.id_prev)
        br.id_prev = int(raw_ids[-1])
        if ettt:
            ts = (((w1.astype(np.int64) >> 8) & 0xFFFF) << 32) | w3.astype(np.int64)
        else:                                   # 31 bits: made continuous over their wraps (17.2 s)
            t31 = w3.astype(np.int64) & 0x7FFFFFFF
            prev = t31[0] if br.ts_prev is None else br.ts_prev
            wraps = np.cumsum(np.diff(np.concatenate(([prev], t31))) < 0) + br.ts_wraps
            ts = t31 + (wraps.astype(np.int64) << rawdata.TTT_BITS)
            br.ts_wraps, br.ts_prev = int(wraps[-1]), int(t31[-1])
        if br.first_counter is None:
            br.first_counter = int(raw_ids[0])
        br.last_counter, br.last_timestamp = int(raw_ids[-1]), int(ts[-1])
        br.events += sc.events
        if not br.board_fail and np.any((w1 >> np.uint32(26)) & np.uint32(1)):
            br.board_fail = True
            self.log(f"{br.name}: its events carry the board-fail flag (a PLL that lost its lock, an overheated part: "
                     "register 0x8178; see its housekeeping)", "warning")
        if now - br.live_at >= LIVE_S:
            br.live_at = now
            self.write_live(br, data, offs[-1], ettt)
        shift = self.master_skip if br.k == 0 else 0
        keep = offs[-PICK_KEEP:]
        with br.lock:
            for j, o in zip(range(len(offs) - len(keep), len(offs)), keep):
                size = (int(words[o // 4]) & 0x0FFFFFFF) * 4
                if size <= LIVE_MAX_BYTES:
                    br.picks.append((int(ids[j]) - shift, int(ts[j]), bytes(data[o:o + size])))
            if self.sync is not None:
                br.sync_q.append((ids, ts))

    def write_live(self, br: BoardRun, data: bytes, o: int, ettt: bool) -> None:
        if self.live_dir is None:
            return
        event = cut_event(data, o, ettt, LIVE_MAX_BYTES)
        if len(event) < (int.from_bytes(data[o:o + 4], "little") & 0x0FFFFFFF) * 4 and not br.live_cut_warned:
            br.live_cut_warned = True
            self.log(f"{br.name}: its events are larger than {LIVE_MAX_BYTES >> 20} MB: the live view shows their first "
                     "samples; the data files keep every sample")
        path = os.path.join(self.live_dir, f"{br.name}.evt")
        try:
            with open(f"{path}.part", "wb") as f:
                f.write(event)
            os.replace(f"{path}.part", path)
        except OSError:
            pass

    def write_set(self) -> None:
        """live/combined.set: the newest trigger every board has (by event counter) when the boards share their
        triggers, else every board's newest event."""
        picks = []
        for b in self.boards:
            with b.lock:
                picks.append(list(b.picks))
        if not picks or not all(picks):
            return
        if self.common:
            others = [{p[0]: p for p in ps} for ps in picks[1:]]
            first = next((p for p in reversed(picks[0]) if all(p[0] in d for d in others)), None)
            if first is None:
                return
            chosen = [first] + [d[first[0]] for d in others]
        else:
            chosen = [ps[-1] for ps in picks]
        key = tuple((p[0], p[1]) for p in chosen)
        if key == self.set_key:
            return
        self.set_key = key
        info = {"common": self.common, "chained": self.same_clock, "sync": self.cfg.run.clock, "time": time.time(),
                "ettt": self.cfg.run.extended_ttt, "matched_by": "event counter" if self.common else "none",
                "boards": [{"name": b.name, "trigger_id": p[0] & 0xFFFFFF, "timestamp": p[1], "size": len(p[2]),
                            "ettt": self.cfg.run.extended_ttt if b.ettt is None else b.ettt}
                           for b, p in zip(self.boards, chosen)]}
        if self.live_dir is None:
            return
        path = os.path.join(self.live_dir, "combined.set")
        try:
            with open(f"{path}.part", "wb") as f:
                f.write(rawdata.pack_set(info, [p[2] for p in chosen]))
            os.replace(f"{path}.part", path)
        except OSError:
            pass

    def check_sync(self, final: bool = False) -> None:
        if self.sync is None:
            return
        for k, b in enumerate(self.boards):
            with b.lock:
                items, b.sync_q = list(b.sync_q), deque()
            for ids, ts in items:
                self.sync.add(k, ids, ts)
        before = self.sync.out_of_sync
        self.sync.process(final)
        if before == 0 and self.sync.out_of_sync and self.sync.first_bad:
            fb = self.sync.first_bad
            self.log(f"sync check: event counter {fb['trigger_id']} has timestamps "
                     + ", ".join(f"{nm} {ts}" for nm, ts in fb["timestamps"].items())
                     + f" (8 ns): more than {self.cfg.run.sync_window_ns} ns apart", "warning")

    # ---- commands of the server during the run ----
    def poll_control(self) -> None:
        try:
            names = sorted(n for n in os.listdir(self.control_dir) if n.endswith(".json"))
        except OSError:
            return
        for n in names:
            path = os.path.join(self.control_dir, n)
            try:
                with open(path, encoding="utf-8") as f:
                    req = json.load(f)
            except (OSError, ValueError):
                req = None
            res = self.do_control(req) if isinstance(req, dict) else {"ok": False, "message": "not a command"}
            try:
                write_json(path[:-5] + ".done", res)
                os.remove(path)
            except OSError:
                pass

    def do_control(self, req: dict) -> dict:
        who = str(req.get("user") or "?")[:40]
        if self.phase != "running":
            return {"ok": False, "message": f"the run is {self.phase}"}
        if req.get("cmd") == "swtrigger":
            targets = [self.boards[k] for k in C.force_targets(self.cfg)]
            if not targets:
                return {"ok": False, "message": "in this trigger setup the triggers come from outside: no software trigger"}
            sent = []
            for b in targets:
                try:
                    b.board.call("SendSWtrigger")
                    sent.append(b.name)
                except BoardError as err:
                    self.log(f"{b.name}: {err}", "warning")
            self.log(f"Force trigger ({who}): software trigger to {', '.join(sent) or 'no board'}")
            return {"ok": bool(sent), "message": f"software trigger to {', '.join(sent)}" if sent else "no board took it",
                    "boards": sent}
        if req.get("cmd") == "set":
            b = next((x for x in self.boards if x.name == req.get("board")), None)
            if b is None:
                return {"ok": False, "message": f"no board {req.get('board')} in this run"}
            what = str(req.get("what", ""))
            try:
                ch, value = int(req.get("channel")), float(req.get("value"))
                call, args = C.live_setting(b.cfg, ch, what, value, b.model)
            except (TypeError, ValueError, C.ConfigError) as err:
                return {"ok": False, "message": str(err)}
            change = {"time": time.time(), "user": who, "board": b.name, "channel": ch, "what": what, "value": int(value)}
            try:
                if what == "dc_offset":
                    wait_dac(b.board, ch)
                b.board.call(call, *args)
                got = b.board.get("GetChannelDCOffset" if what == "dc_offset" else "GetChannelTriggerThreshold", ch)
                change.update(ok=True, read_back=got)
                (b.dacs if what == "dc_offset" else b.thresholds)[ch] = got
                self.log(f"changed during the run ({who}): {b.name} ch{ch} {what} = {got}")
            except BoardError as err:
                change.update(ok=False, error=str(err))
                self.log(f"{b.name}: the board refused ch{ch} {what} = {int(value)} during the run: {err}", "warning")
            self.changes.append(change)
            return {"ok": change["ok"], "message": change.get("error") or f"{b.name} ch{ch} {what} = {change.get('read_back')}",
                    "value": change.get("read_back")}
        return {"ok": False, "message": f"unknown command {req.get('cmd')}"}

    # ---- housekeeping ----
    def sample_hk(self, b: BoardRun, now: float) -> None:
        if b.board is None:
            return
        vals = housekeeping(b.board, [c for c, ch in enumerate(b.cfg.channels) if ch.enabled], b.hk_state)
        run_s = 0.0 if self.mono_start is None else now - self.mono_start
        stats = {"events": b.events}
        p = b.hk_prev
        if p is not None and run_s > p["run_s"]:
            dt = run_s - p["run_s"]
            stats["rate_hz"] = (b.events - p["events"]) / dt
            stats["mbps"] = (b.bytes - p["bytes"]) / dt / 1e6
        b.hk_prev = {"run_s": run_s, "events": b.events, "bytes": b.bytes}
        b.monitors, b.stats = vals, stats
        if vals.get("running"):
            b.started = True
        self.write_hk(b, run_s, vals, stats)
        self.check_alarms(b, vals)

    def write_hk(self, b: BoardRun, run_s: float, vals: dict, stats: dict) -> None:
        if b.hk_out is False:
            return
        folder = self.data_dir() if self.cfg.run.write_raw else os.path.join(self.run_dir, "hk")
        try:
            if b.hk_out is None:
                os.makedirs(folder, exist_ok=True)
                b.hk_file = os.path.join(folder, f"{self.run_name}_{b.name}_hk.csv")
                try:
                    b.hk_out = open(b.hk_file, "x", encoding="utf-8")
                except OSError:
                    b.hk_file = None
                    raise
                b.hk_cols = list(vals)
                b.hk_out.write(",".join(["time", "run_s"] + b.hk_cols + list(STAT_KEYS)) + "\n")
            cells = [f"{time.time():.3f}", f"{run_s:.3f}"] + [_cell(vals.get(k)) for k in b.hk_cols] + \
                [_cell(stats.get(k)) for k in STAT_KEYS]
            b.hk_out.write(",".join(cells) + "\n")
            b.hk_out.flush()
        except (OSError, ValueError) as err:
            self.log(f"{b.name}: cannot write its housekeeping file {b.hk_file or folder}: {err}; its housekeeping is no "
                     "longer written (the run goes on)", "warning")
            f, b.hk_out = b.hk_out, False
            if f:
                try:
                    f.close()
                except (OSError, ValueError):
                    pass

    def check_alarms(self, b: BoardRun, vals: dict) -> None:
        if vals.get("pll_ok") == 0 and not b.pll_warned:
            b.pll_warned = True
            b.message = "PLL unlock"
            self.log(f"{b.name}: its PLL has lost its lock (0x8104): its clock is not to be trusted; check CLK-IN, SW2 and "
                     "the PLL file", "warning")
        f = vals.get("failure")
        if isinstance(f, int) and f & 0x70 and not getattr(b, "fail_warned", False):
            b.fail_warned = True
            what = [w for bit, w in ((4, "PLL lock loss"), (5, "temperature failure"), (6, "ADC power down")) if f >> bit & 1]
            self.log(f"{b.name}: board failure status 0x{f:x} ({', '.join(what)})", "warning")
        if vals.get("shutdown") and not b.shutdown:
            b.shutdown = True
            self.log(f"{b.name}: its channels are switched off (over temperature, 70 °C: 0x8104 bit 19); the board stopped",
                     "error")
        limit = self.cfg.run.temp_warn_c
        hot = vals.get("temp_max")
        if limit > 0 and isinstance(hot, (int, float)):
            if hot >= limit and not b.temp_warned:
                b.temp_warned = True
                self.log(f"{b.name}: an ADC at {hot} °C, at or above the warning of {limit:g} °C (the board switches its "
                         "channels off at 70 °C): check its cooling", "warning")
            elif hot < limit - 2:
                b.temp_warned = False

    def read_all(self, now: float) -> bool:
        """One round: every board's block (if it has one) to its writer. True when any board had data."""
        got = False
        for br in self.boards:
            if br.ended == "error" or br.board is None:
                continue
            try:
                data = br.board.read_data()
            except BoardError as err:
                self.board_error(br, str(err))
                continue
            if data:
                got = True
                br.last_data = now
                br.started = True
                br.quiet_since = None
                if self.hw_start and self.mono_start is None and br.k == 0:
                    self.t_start, self.mono_start = time.time(), now
                    self.log("run started: the first board saw its start signal")
                while True:
                    try:
                        br.queue.put((data, now), timeout=1.0)
                        break
                    except queue.Full:
                        if not br.thread.is_alive():
                            break
            elif br.quiet_since is None:
                br.quiet_since = now
        return got

    def take_data(self) -> None:
        cfg = self.cfg
        targets = C.software_targets(cfg)
        period = 1.0 / cfg.trigger.software_rate_hz if targets else None
        next_sw = time.monotonic() + (period or 0)
        next_hk = next_set = next_sync = 0.0
        next_remind = time.monotonic() + START_REMIND_S
        hk_every = max(1.0, float(cfg.run.hk_s))
        ran = False
        while not self.stop_reason:
            now = time.monotonic()
            started = self.mono_start is not None
            if self.stop_requested:
                self.stop_reason = f"Stop ({self.stop_requested})"
            elif started and cfg.run.duration_s and now - self.mono_start >= cfg.run.duration_s:
                self.stop_reason = "run time reached"
            elif cfg.run.max_events and self.boards[0].events >= cfg.run.max_events:
                self.stop_reason = f"{cfg.run.max_events} events on {self.boards[0].name}"
            elif any(b.state == "error" or b.ended == "error" for b in self.boards):
                self.stop_reason = "a board failed"
            elif any(b.shutdown for b in self.boards):
                self.stop_reason = "a board switched its channels off (over temperature)"
            elif self.hw_start and ran and not self.boards[0].monitors.get("running", 1):
                self.stop_reason = "the start signal of the first board ended (its run stopped)"
            if self.stop_reason:
                break
            got = self.read_all(now)
            if period is not None and now >= next_sw:
                if started:
                    for k in targets:
                        try:
                            self.boards[k].board.call("SendSWtrigger")
                        except BoardError as err:
                            self.log(f"{self.boards[k].name}: {err}", "warning")
                next_sw += period
                if now - next_sw > 1.0:
                    next_sw = now + period
            if now >= next_hk:
                next_hk = now + hk_every
                for b in self.boards:
                    self.sample_hk(b, now)
                if self.hw_start and not started and self.boards[0].monitors.get("running"):
                    self.t_start, self.mono_start = time.time(), now
                    self.log("run started: the first board runs (its start signal came)")
                if self.boards[0].monitors.get("running"):
                    ran = True
            if self.hw_start and not started and now - (self.armed_at or now) > 0.5 and now >= next_sync:
                if self.is_running(self.boards[0]):   # look more often than the housekeeping while waiting
                    self.t_start, self.mono_start = time.time(), now
                    ran = True
                    self.log("run started: the first board runs (its start signal came)")
            if now >= next_sync:
                next_sync = now + SYNC_S
                self.check_sync()
            self.poll_control()
            if now >= next_set:
                next_set = now + SET_S
                self.write_set()
            if not started and self.hw_start and now >= next_remind:
                next_remind = now + START_REMIND_S
                self.log(f"still waiting for the first board's start signal, {now - (self.armed_at or now):.0f} s after "
                         "the arming")
            for b in self.boards:
                if started and not b.warned_silent and b.last_data is None and now - self.mono_start > SILENT_WARN_S:
                    b.warned_silent = True
                    b.message = "no data since the start"
                    self.log(f"{b.name}: no data {SILENT_WARN_S:g} s after the start: does anything trigger it, and (with "
                             "a start pulse or S-IN) did it start? (its RUN LED)", "warning")
            self.status()
            if not got:
                time.sleep(IDLE_S)
        self.log(f"stopping: {self.stop_reason}")

    def stop_all(self) -> None:
        self.set_phase("stopping")
        self.stop_sent = True
        with self._state_lock:
            for b in self.boards:
                if b.state in ("running", "armed"):
                    b.state = "stopping"
        for b in self.boards:                       # the master first: no more triggers go to the others
            if b.board is None or b.ended == "error":
                continue
            try:
                b.board.call("SWStopAcquisition")
            except BoardError as err:
                self.log(f"{b.name}: {err}", "warning")
        self.stopping_since = time.monotonic()
        while True:
            now = time.monotonic()
            self.read_all(now)
            pending = []
            for b in self.boards:
                if b.ended in ("error", "drained", "time-out") or b.board is None:
                    continue
                if b.quiet_since is not None and now - b.quiet_since >= DRAIN_QUIET_S:
                    try:
                        left = b.board.read_register(0x812C)
                    except BoardError:
                        left = 0
                    if not left:
                        b.ended = "drained"
                        continue
                pending.append(b)
            if not pending:
                break
            if self.kill_requested or now - self.stopping_since > STOP_LIMIT_S:
                for b in pending:
                    b.ended = "time-out"
                    self.log(f"{b.name}: still giving data {now - self.stopping_since:.0f} s after the stop"
                             + (" (a second Stop)" if self.kill_requested else "") + ": the end of its data is missing",
                             "warning")
                break
            self.status()
            time.sleep(IDLE_S)
        for b in self.boards:                       # the end of every writer: what it has is in its file
            try:
                b.queue.put(None, timeout=5.0)
            except queue.Full:
                pass
        for b in self.boards:
            if b.thread is not None:
                b.thread.join(30.0)
        self.write_set()
        for b in self.boards:
            self.sample_hk(b, time.monotonic())
        if self.sync is not None:
            self.check_sync(final=True)
            self.log(self.sync.summary(), "warning" if self.sync.out_of_sync or any(self.sync.missing) else "")
        for b in self.boards:
            if b.state != "error":
                b.state = "stopped"
            if b.ended == "drained" and b.events == 0:
                self.log(f"{b.name} sent no event in this run: did anything trigger it" +
                         (", and did it start (its first TRG-IN pulse, its S-IN)?" if C.start_kind(self.cfg, b.k) != "command"
                          else "?"), "warning")

    def close_all(self) -> None:
        for b in self.boards:
            if b.board is not None:
                try:
                    b.board.call("SWStopAcquisition")
                except BoardError:
                    pass
                except Exception as err:
                    self.log(f"{b.name}: cannot stop it: {err!r}", "warning")
                try:
                    b.board.close()
                except Exception as err:
                    self.log(f"{b.name}: cannot close the connection: {err!r}", "warning")
            if b.thread is not None and b.thread.is_alive():
                try:
                    b.queue.put_nowait(None)
                except queue.Full:
                    pass
                b.thread.join(10.0)
            if b.writer is not None:
                try:
                    b.writer.close()
                except Exception as err:
                    self.board_error(b, f"cannot close its data file: {err}; the end of its data may be missing")
            if b.hk_out:
                try:
                    b.hk_out.close()
                except Exception as err:
                    self.log(f"{b.name}: cannot close its housekeeping file: {err}", "warning")

    def summary(self) -> None:
        for b in self.boards:
            files = ", ".join(os.path.basename(p) for p in (b.writer.files if b.writer else [])) or "none"
            ids = "" if b.first_counter is None else f", event counters {b.first_counter}-{b.last_counter}"
            self.log(f"{b.name}: {b.events} events, {b.bytes / 1e6:.2f} MB{ids}, ended: {b.ended or 'not started'}; "
                     f"files: {files}")
        ok = not self.errors and self.boards and all(b.ended == "drained" for b in self.boards)
        self.log(f"run {self.run_name} {'ended' if ok else 'FAILED'}" + (f" ({self.stop_reason})" if self.stop_reason else ""))
