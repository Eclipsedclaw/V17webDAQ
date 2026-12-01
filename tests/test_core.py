"""No web: the raw data format of the 725/730 boards, the configuration and the calls it gives each board (in
WaveDump's order), board models, WaveDump's configuration and output files, the simulator, the sync check, whole
runs of the DAQ program with simulated boards (every trigger setup, clock and start, failures), ROOT files, the
event building, the DAQ program's commands, and the repository's contents.

Everything the tests write stays in .test_tmp/core/<test>. No test touches a real board: every run, check, apply
and reg is simulated (--simulate), and the one test of the real board's code loads no library.
"""

import contextlib
import dataclasses
import io
import json
import os
import shutil
import signal
import struct
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

import v17webdaq
from v17webdaq.core import config as C
from v17webdaq.core import models, wavedump_out, wdconfig
from v17webdaq.core import rawdata as R

PROJECT = Path(v17webdaq.__file__).resolve().parents[2]       # the source folder, or the build (run_tests.sh --build)
TMP = os.environ.get("V17WEBDAQ_TEST_TMP", os.path.join(os.path.dirname(__file__), "..", ".test_tmp"))
ADC = 16383                                                     # the top of a 14-bit ADC
STARTED: list = []                                              # every DAQ program a test started


def stop(p) -> None:
    """The end of a DAQ program a test started, whatever happened in the test: killed if it still runs."""
    if p.poll() is None:
        p.kill()
        try:
            p.communicate(timeout=30)
        except (subprocess.TimeoutExpired, ValueError):
            pass


def tearDownModule():
    for p in STARTED:
        stop(p)


def folder(name: str) -> str:
    d = os.path.abspath(os.path.join(TMP, "core", name))
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    return d


def errors(cfg, **kw) -> set:
    return {p.where for p in C.check_config(cfg, check_paths=False, **kw) if p.level == "error"}


def warnings(cfg, **kw) -> set:
    return {p.where for p in C.check_config(cfg, check_paths=False, **kw) if p.level == "warning"}


def daq_env() -> dict:
    return dict(os.environ, PYTHONPATH=str(PROJECT / "src"), OMP_NUM_THREADS="1", PYTHONUNBUFFERED="1")


def small(cfg: C.DaqConfig, n_ch: int = 4, seconds: float = 2) -> C.DaqConfig:
    """Short runs of small events: n_ch channels read out, 200 samples (80 % after the trigger), housekeeping every
    second."""
    cfg.run.duration_s = seconds
    cfg.run.hk_s = 1
    for b in cfg.boards:
        b.record_length, b.post_trigger = 200, 80
        for c, ch in enumerate(b.channels):
            ch.enabled = c < n_ch
    return cfg


def lab_cfg(setup: str = "software", clock: str = "independent", start: str = "software", cabling: str = "chain",
            seconds: float = 2, n_ch: int = 4) -> C.DaqConfig:
    """The lab's three V1725 (C.lab_setup: software triggers, 10 per second) in a trigger setup, with its clocks and
    start. The setups that trigger on channels trigger on channels 0-3 (master: on the first board's)."""
    cfg = small(C.lab_setup(), n_ch, seconds)
    cfg.trigger.setup, cfg.trigger.external_cabling = setup, cabling
    cfg.run.clock, cfg.run.start = clock, start
    for k, b in enumerate(cfg.boards):
        if setup in ("wavedump", "logic_or") or (setup == "master" and k == 0):
            for ch in b.channels:
                ch.trigger = "ACQUISITION_ONLY"
    return cfg


def status_of(d: str) -> dict:
    with open(os.path.join(d, "status.json"), encoding="utf-8") as f:
        return json.load(f)


def wait_for_phase(d: str, p, phase: str = "running", timeout: float = 30) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout and p.poll() is None:
        try:
            if status_of(d).get("phase") == phase:
                return True
        except (OSError, ValueError):
            pass
        time.sleep(0.05)
    return False


def start_daq(name: str, cfg: C.DaqConfig, options: str, note: str = ""):
    """The DAQ program as the server starts it, with simulated boards, in a folder of its own: (process, folder).
    The caller stops it (finish, stop); tearDownModule kills what is left."""
    assert options is not None, "the tests never drive real boards"
    assert cfg.run.duration_s > 0 or cfg.run.max_events > 0, "every test run has an end of its own"
    d = folder(name)
    cfg.run.data_dir = os.path.join(d, "raw")
    os.makedirs(cfg.run.data_dir)
    C.save_config(cfg, os.path.join(d, "config.json"), note=note, run_name="run00007")
    p = subprocess.Popen([sys.executable, "-m", "v17webdaq.daq", "run", d, "--simulate", options], cwd=d, env=daq_env(),
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    STARTED.append(p)
    return p, d


def finish(p, timeout: float = 90) -> str:
    """The output of a DAQ program once it ended; killed when it is not over within timeout s."""
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        out, _ = p.communicate()
        raise AssertionError(f"the DAQ program did not end within {timeout} s:\n{out[-3000:]}") from None
    return out


def run_daq(name: str, cfg: C.DaqConfig, options: str = "--rate 40 --seed 5", note: str = "", stop_after=None,
            timeout: float = 90) -> tuple[int, str, dict, str]:
    """One run of the DAQ program with simulated boards: (exit code, log, status, folder). stop_after: a SIGTERM
    (Stop) this many seconds after the run started."""
    p, d = start_daq(name, cfg, options, note)
    try:
        if stop_after is not None:
            if wait_for_phase(d, p):
                time.sleep(stop_after)
            p.send_signal(signal.SIGTERM)
        out = finish(p, timeout)
    finally:
        stop(p)
    try:
        status = status_of(d)
    except (OSError, ValueError):
        status = {}
    return p.returncode, out, status, d


def daq(*args, timeout: float = 60) -> tuple[int, list, str]:
    """python -m v17webdaq.daq ARGS (check, apply, reg): (exit code, its JSON lines, its whole output)."""
    assert "--simulate" in args, "the tests never drive real boards"
    p = subprocess.run([sys.executable, "-m", "v17webdaq.daq", *args], capture_output=True, text=True, env=daq_env(),
                       timeout=timeout)
    return p.returncode, [json.loads(x) for x in p.stdout.splitlines() if x.startswith("{")], p.stdout + p.stderr


def tool(module: str, *args, timeout: float = 120) -> subprocess.CompletedProcess:
    """python -m v17webdaq.core.MODULE ARGS (rootconv, eventbuild, ...)."""
    return subprocess.run([sys.executable, "-m", f"v17webdaq.core.{module}", *args], capture_output=True, text=True,
                          env=daq_env(), timeout=timeout)


# ---- the raw format ----
class RawFormatTests(unittest.TestCase):
    def test_event_layout(self):
        """The four header words and the samples, bit by bit (UM3148, Waveform Recording Event Structure)."""
        rng = np.random.default_rng(1)
        w = rng.integers(0, 16384, size=(3, 6), dtype=np.uint16)
        ts = 0x1234_5678_9ABC
        data = R.encode_event(0xABCDEF, ts, [15, 0, 9], w, board_id=21, board_fail=True, ettt=True)
        words = struct.unpack(f"<{len(data) // 4}I", data)
        mask = 1 | 1 << 9 | 1 << 15
        self.assertEqual(len(words), 4 + 3 * 6 // 2)
        self.assertEqual(words[0], 0xA0000000 | len(words))                         # 1010, the size in words
        self.assertEqual(words[1], 21 << 27 | 1 << 26 | 0x1234 << 8 | mask & 0xFF)  # GEO, fail, bits 47-32, mask 7-0
        self.assertEqual(words[2], (mask >> 8) << 24 | 0xABCDEF)                     # mask 15-8, the counter
        self.assertEqual(words[3], 0x56789ABC)                                       # bits 31-0 of the time tag
        self.assertEqual(words[4], int(w[0, 0]) | int(w[0, 1]) << 16)               # sample 2i, then 2i+1
        self.assertEqual(words[7], int(w[1, 0]) | int(w[1, 1]) << 16)               # channel 9 after channel 0's 3 words
        e = R.decode_event(data, 0, ettt=True)
        self.assertEqual((e.event_counter, e.trigger_id, e.timestamp, e.ttt, e.board_id, e.board_fail, e.pattern,
                          e.ch_mask, e.channels, e.samples, e.size),
                         (0xABCDEF, 0xABCDEF, ts, 0x56789ABC, 21, True, 0x1234, mask, [0, 9, 15], 6, len(data)))
        self.assertTrue(np.array_equal(e.waveforms, w))
        self.assertTrue(np.array_equal(e.waveform(9), w[1]))
        self.assertIsNone(e.waveform(3))
        # bits 15-14 and 31-30 of a sample word are not samples
        dirty = bytearray(data)
        struct.pack_into("<I", dirty, 16, words[4] | 0xC000C000)
        self.assertTrue(np.array_equal(R.decode_event(bytes(dirty), 0, True).waveforms, w))
        # without the extended time tag: PATTERN is the board's, the time tag 31 bits with its overflow flag
        old = R.encode_event(5, (1 << 31) + 7, [2], np.zeros((1, 2), np.uint16), pattern=0xBEEF)
        e = R.decode_event(old)
        self.assertEqual((e.ttt, e.timestamp, e.pattern, e.ch_mask), (0x80000007, 7, 0xBEEF, 0b100))
        self.assertEqual(R.encode_event(5, 9, [2], np.full((1, 2), 0xFFFF, np.uint16))[16:], b"\xff\x3f" * 2)
        for bad in (([0], np.zeros((1, 3), np.uint16)), ([0, 1], np.zeros((1, 4), np.uint16)),
                    ([16], np.zeros((1, 4), np.uint16))):
            with self.assertRaises(ValueError, msg=bad[0]):
                R.encode_event(0, 0, *bad)

    def test_scan_and_decode(self):
        evs = [R.encode_event(k, 100 * k, [0, 1], np.full((2, 4 + 2 * k), k, np.uint16)) for k in range(5)]
        stream = b"".join(evs)
        offs: list = []
        sc = R.scan(stream, offsets=offs)
        self.assertEqual((sc.events, sc.end, sc.first, sc.last), (5, len(stream), 0, len(stream) - len(evs[-1])))
        self.assertEqual(offs, [sum(len(e) for e in evs[:k]) for k in range(5)])
        cut = R.scan(stream[:-6])                               # a cut block: up to the last complete event
        self.assertEqual((cut.events, cut.end), (4, len(stream) - len(evs[-1])))
        part = R.scan(stream, start=len(evs[0]), end=len(evs[0]) + len(evs[1]))
        self.assertEqual((part.events, part.first, part.end), (1, len(evs[0]), len(evs[0]) + len(evs[1])))
        self.assertEqual(R.scan(memoryview(stream)).events, 5)
        for bad in (b"\x00" * 16, evs[0] + struct.pack("<I", 0x12345678) + b"\x00" * 12,
                    struct.pack("<I", 0xA0000003) + b"\x00" * 12):
            with self.assertRaises(R.RawFormatError):
                R.scan(bad)                                     # not the first word of an event, or under 4 words
        for bad in (b"\xA0" * 8, struct.pack("<IIII", 0xA0000008, 0, 0, 0),            # too short, does not fit
                    struct.pack("<IIII", 0xA0000005, 0x3, 0, 0) + b"\x00" * 4,        # 1 word for 2 channels
                    struct.pack("<IIII", 0x50000004, 0, 0, 0)):
            with self.assertRaises(R.RawFormatError):
                R.decode_event(bad)
        self.assertEqual(R.decode_event(R.encode_event(3, 4, [], np.zeros((0, 0), np.uint16))).channels, [])

    def test_files(self):
        """The header, the events, splitting into parts, a cut file, and what is not a data file."""
        d = folder("raw_files")
        rng = np.random.default_rng(2)
        chans = [0, 7, 15]
        waves = [rng.integers(0, 16384, size=(3, 12), dtype=np.uint16) for _ in range(30)]
        opened = []
        w = R.RawWriter(os.path.join(d, "run00001_b0"), {"board": {"name": "b0"}, "extended_ttt": True, "run": "run00001"},
                        max_bytes=2000, on_file=opened.append)
        for k, x in enumerate(waves):
            w.write(R.encode_event(k, 1000 + 8 * k, chans, x, ettt=True))
        w.close()
        self.assertEqual(w.files, opened)
        self.assertEqual([os.path.basename(p) for p in w.files], ["run00001_b0.raw", "run00001_b0_001.raw"])
        self.assertEqual(w.total, 30 * 88)
        events = []
        for j, path in enumerate(w.files):
            with R.RawFile(path) as f:
                self.assertEqual((f.header["board"]["name"], f.header["file_index"], f.ettt, f.truncated),
                                 ("b0", j, True, False))
                self.assertEqual(len(f), 22 if j == 0 else 8)             # 88 bytes each, at most 2000 per file
                h = f.headers()
                for k in range(len(f)):
                    ev = f.event(k)
                    self.assertEqual((int(h["event_counter"][k]), int(h["timestamp"][k]), int(h["ch_mask"][k])),
                                     (ev.event_counter, ev.timestamp, 0x8081))
                for k0, hh, channels, x in f.batches(max_bytes=300):        # 3 events per batch
                    self.assertEqual((channels, x.shape[1:]), (chans, (3, 12)))
                    self.assertLessEqual(len(x), 3)
                    self.assertTrue(np.array_equal(hh["event_counter"], h["event_counter"][k0:k0 + len(x)]))
                    events += list(x)
        self.assertTrue(np.array_equal(np.stack(events), np.stack(waves)))
        self.assertEqual(R.describe(w.files[1])["first_counter"], 22)
        # a file cut in the middle of an event: up to the last complete one
        with open(w.files[0], "rb") as f:
            data = f.read()
        cut = os.path.join(d, "cut.raw")
        with open(cut, "wb") as f:
            f.write(data[:-7])
        with R.RawFile(cut) as f:
            self.assertEqual((len(f), f.truncated), (21, True))
        with self.assertRaises(FileExistsError):                    # data are never written over
            R.RawWriter(os.path.join(d, "run00001_b0"), {}).write(b"\x00" * 16)
        for name, content in (("other.raw", b"NOTV17" * 4), ("short.raw", R.MAGIC + struct.pack("<II", 400, 0) + b"{}"),
                              ("text.raw", R.MAGIC + struct.pack("<II", 8, 0) + b"not json"),
                              ("list.raw", R.MAGIC + struct.pack("<II", 8, 0) + b"[1, 2]  ")):
            with open(os.path.join(d, name), "wb") as f:
                f.write(content)
            with self.assertRaises(R.RawFormatError, msg=name):
                R.RawFile(os.path.join(d, name))
        with contextlib.redirect_stdout(io.StringIO()) as said, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(R.main([w.files[0]]), 0)
            self.assertEqual(json.loads(said.getvalue())["events"], 22)
            self.assertEqual(R.main([os.path.join(d, "other.raw")]), 1)

    def test_time_tags(self):
        """The 48-bit extended time tag as it is; the 31-bit one made continuous over its wraps (17.2 s) in a file."""
        d = folder("raw_time_tags")
        ts = [5, (1 << 31) - 10, (1 << 31) + 3, (1 << 31) + (1 << 30), (1 << 32) + 50, (1 << 32) + (1 << 30) + 7]
        for ettt in (False, True):
            w = R.RawWriter(os.path.join(d, f"run00001_b{int(ettt)}"), {"extended_ttt": ettt, "board": {"name": "b"}})
            for k, t in enumerate(ts):
                w.write(R.encode_event(k, t, [0], np.zeros((1, 2), np.uint16), ettt=ettt))
            w.close()
            with R.RawFile(w.files[0]) as f:
                h = f.headers()
                self.assertEqual(h["timestamp"].tolist(), ts, ettt)
                self.assertEqual([f.event(k).timestamp for k in range(len(ts))], ts)
                if not ettt:                                    # the board's own word: 31 bits and the overflow flag
                    self.assertEqual((h["ttt"] >> 31).tolist(), [0, 0, 1, 1, 1, 1])
                    self.assertEqual(h["pattern"].tolist(), [0] * 6)
                else:
                    self.assertEqual(h["pattern"].tolist(), [t >> 32 for t in ts])
        big = (1 << 48) - 5
        self.assertEqual(R.decode_event(R.encode_event(1, big, [0], np.zeros((1, 2), np.uint16), ettt=True), 0, True)
                         .timestamp, big)
        self.assertEqual(R.unwrap_ttt(np.array([7], np.uint32)).tolist(), [7])
        self.assertEqual(R.unwrap_ttt(np.array([0x80000005, 3], np.uint32)).tolist(), [5, (1 << 31) + 3])

    def test_counter_wrap(self):
        """The 24-bit event counter made continuous, also from one block to the next."""
        ids = np.array([0xFFFFFD, 0xFFFFFE, 0xFFFFFF, 0, 1, 2])
        cont, wraps = R.unwrap_counter(ids)
        self.assertEqual((cont.tolist(), wraps), ([0xFFFFFD, 0xFFFFFE, 0xFFFFFF, 1 << 24, (1 << 24) + 1, (1 << 24) + 2], 1))
        self.assertEqual(R.unwrap_counter(np.array([3, 4]), wraps, prev=2)[0].tolist(), [(1 << 24) + 3, (1 << 24) + 4])
        after, w = R.unwrap_counter(np.array([0, 1]), 0, prev=0xFFFFFF)     # a block that starts after the wrap
        self.assertEqual((after.tolist(), w), ([1 << 24, (1 << 24) + 1], 1))
        empty, w = R.unwrap_counter(np.zeros(0, np.int64), 3)
        self.assertEqual((len(empty), w), (0, 3))
        # the board sends 24 bits: a file keeps them as they are
        data = b"".join(R.encode_event(c, c, [0], np.zeros((1, 2), np.uint16)) for c in (0xFFFFFF, 1 << 24, (1 << 24) + 1))
        offs: list = []
        R.scan(data, offsets=offs)
        self.assertEqual([R.decode_event(data, o).event_counter for o in offs], [0xFFFFFF, 0, 1])

    def test_batches_of_different_sizes(self):
        """Runs of events of the same size and channels, each split at max_bytes."""
        d = folder("raw_batches")
        w = R.RawWriter(os.path.join(d, "run00001_b0"), {"board": {"name": "b0"}})
        layout = [([0, 1], 8)] * 3 + [([0, 1], 16)] * 2 + [([3], 8)] * 2 + [([0, 1], 8)] + [([], 0)]
        for k, (chans, n) in enumerate(layout):
            w.write(R.encode_event(k, 10 * k, chans, np.full((len(chans), n), k, np.uint16)))
        w.close()
        with R.RawFile(w.files[0]) as f:
            got = [(k0, ch, x.shape, x[:, :, :1].ravel().tolist()) for k0, _, ch, x in f.batches()]
            self.assertEqual(got, [(0, [0, 1], (3, 2, 8), [0, 0, 1, 1, 2, 2]), (3, [0, 1], (2, 2, 16), [3, 3, 4, 4]),
                                   (5, [3], (2, 1, 8), [5, 6]), (7, [0, 1], (1, 2, 8), [7, 7]), (8, [], (1, 0, 0), [])])
            small_batches = [(k0, x.shape[0]) for k0, _, _, x in f.batches(max_bytes=2 * 48)]   # 2 events of 48 bytes
            self.assertEqual(small_batches[:3], [(0, 2), (2, 1), (3, 1)])

    def test_live_sets(self):
        evs = {"a": R.encode_event(7, 700, [0], np.full((1, 4), 3, np.uint16), ettt=True),
               "b": R.encode_event(7, 704, [1, 2], np.full((2, 2), 5, np.uint16), ettt=True)}
        info = {"ettt": True, "boards": [{"name": n, "size": len(e)} for n, e in evs.items()]}
        back, events = R.unpack_set(R.pack_set(info, list(evs.values())))
        self.assertEqual(back, info)
        self.assertEqual({n: (e.trigger_id, e.timestamp, e.channels) for n, e in events.items()},
                         {"a": (7, 700, [0]), "b": (7, 704, [1, 2])})
        for bad in (b"\x01", struct.pack("<I", 3) + b"{x}"):
            with self.assertRaises(R.RawFormatError):
                R.unpack_set(bad)


# ---- board models and the configuration ----
class ModelTests(unittest.TestCase):
    def test_names(self):
        self.assertEqual({n: models.family(n) for n in ("V1725", "VX1725", "V1725B", "vx1730sb", "DT5730", "N6725",
                                                        "1725", "5730", "V1725 C", "V1751", "V2740", "DT1725", "V5730",
                                                        "X1725", "V17250", "")},
                         {"V1725": "725", "VX1725": "725", "V1725B": "725", "vx1730sb": "730", "DT5730": "730",
                          "N6725": "725", "1725": "725", "5730": "730", "V1725 C": "725", "V1751": None, "V2740": None,
                          "DT1725": None, "V5730": None, "X1725": None, "V17250": None, "": None})
        self.assertEqual([models.form(n) for n in ("V1725", "VX1730", "DT5725", "N6730", "1730", "5725", "V1751")],
                         ["V", "VX", "DT", "N", "V", "DT", ""])
        self.assertEqual([models.is_vme(n) for n in ("V1725", "VX1725", "DT5725", "N6725")], [True, True, False, False])
        self.assertEqual([models.is_s_version(n) for n in ("V1725S", "V1725BS", "DT5730S", "V1725", "V1725B", "V1751S")],
                         [True, True, True, False, False, False])
        self.assertEqual([models.usual_channels(n) for n in ("V1725", "VX1730", "DT5725", "N6730", "nonsense")],
                         [16, 16, 8, 8, 16])
        self.assertEqual(sorted({models.family(n) for n in models.CHOICES}), ["725", "730"])

    def test_facts(self):
        m725, m730 = models.MODELS["725"], models.MODELS["730"]
        self.assertEqual((m725.sample_ns, m725.msps, m725.adc_max, m725.post_trigger_unit, m725.run_delay_step_ns),
                         (4.0, 250.0, ADC, 2, 32.0))
        self.assertEqual((m730.sample_ns, m730.msps, m730.post_trigger_unit, m730.run_delay_step_ns), (2.0, 500.0, 4, 16.0))
        self.assertAlmostEqual(m725.mv_per_adc, 2000 / 16384)
        self.assertIs(models.model("DT5730B"), m730)
        self.assertIsNone(models.model("V1742"))
        # what a connected board says counts: its family code before its name, its ADC bits
        self.assertEqual(models.from_board({"family_code": 11, "model": "V1725"}).family, "730")
        self.assertEqual(models.from_board({"model": "DT5725"}).family, "725")
        self.assertEqual(models.from_board({}).family, "725")
        m = models.from_board({"family_code": 14, "adc_bits": 12})
        self.assertEqual((m.adc_bits, m.adc_max, m.sample_ns), (12, 4095, 4.0))
        self.assertEqual([(t["family"], t["adc_max"], t["msps"]) for t in models.table()], [("725", ADC, 250.0),
                                                                                         ("730", ADC, 500.0)])


def boards_cfg(n: int = 3, setup: str = "software", model: str = "V1725") -> C.DaqConfig:
    """n boards on the first V1718 (VME base addresses 0x32100000, 0x32110000, ...) in a trigger setup."""
    cfg = C.DaqConfig()
    for k in range(n):
        b = C.Board(f"b{k}", vme_base=0x32100000 + (k << 16), model=model)
        b.channels = C.channels_for(model)
        cfg.boards.append(b)
    cfg.trigger.setup = setup
    if setup == "software":
        cfg.trigger.software_rate_hz = 10.0
    return cfg


def calls(cfg, k, name):
    return [s.args for s in C.plan(cfg, k) if s.call == name]


class ConfigTests(unittest.TestCase):
    def test_round_trip(self):
        cfg = C.lab_setup()
        cfg.boards[1].channels[3].threshold = 77
        cfg.boards[0].registers = [[0x8000, 0x10, 0xFFFFFFFF], [0x1080, 5, 0xFF]]
        cfg.boards[2].run_delay = 3
        cfg.boards[2].link, cfg.boards[2].host = "ETH_V4718", "192.168.0.20"
        back = C.from_dict(json.loads(json.dumps(C.to_dict(cfg))))
        self.assertEqual(C.to_dict(back), C.to_dict(cfg))
        self.assertEqual(back.boards[1].channels[3].threshold, 77)
        self.assertEqual(C.address_text(back.boards[2]), "ETH_V4718 192.168.0.20 0 0x32120000")
        d = C.to_dict(cfg)
        d["boards"][1]["model"] = "DT5725"                       # a desktop board: 8 channels, the first kept
        self.assertEqual([c.threshold for c in C.from_dict(d).boards[1].channels], [100, 100, 100, 77] + [100] * 4)
        d["boards"][1]["n_channels"] = 4
        self.assertEqual(len(C.from_dict(d).boards[1].channels), 4)
        d["boards"][0]["vme_base"] = "0x04260000"               # hex text, as on the rotary switches
        d["boards"][0]["registers"] = [["0x8000", "0x10"], [0x811C, "0x400000", "0x600000"]]
        b0 = C.from_dict(d).boards[0]
        self.assertEqual((b0.vme_base, b0.registers), (0x04260000, [[0x8000, 0x10, 0xFFFFFFFF], [0x811C, 0x400000, 0x600000]]))
        d["boards"][0]["vme_base"] = "32100000"                 # decimal text is decimal: the check finds the mistake
        wrong = C.from_dict(d)
        self.assertEqual(wrong.boards[0].vme_base, 32100000)
        self.assertIn("boards[0].vme_base", errors(wrong))
        empty = C.from_dict({"boards": [{}]})
        self.assertEqual((empty.boards[0].name, empty.boards[0].model, len(empty.boards[0].channels), empty.run.duration_s),
                         ("b0", "V1725", 16, 60))
        for bad in ({"run": {"duration_s": "x"}}, {"run": []}, {"trigger": {"setup": 3}}, {"boards": [{"enabled": "yes"}]},
                    {"boards": [{"channels": [{"dc_offset": None}]}]}, {"boards": {}}, {"boards": [{"registers": [[1]]}]},
                    {"boards": [{"registers": {}}]}, {"boards": [{"channels": {}}]}, {"boards": [{"name": 5}]},
                    {"boards": [{"vme_base": "0x12G"}]}, {"boards": [{"vme_base": "04260000"}]},
                    {"boards": [{"record_length": 10.5}]}, {"boards": [{"vme_base": True}]}, {"boards": [{"n_channels": 17}]},
                    {"boards": [{"run_delay": "soon"}]}, [1, 2], "text"):
            with self.assertRaises(C.ConfigError, msg=str(bad)):
                C.from_dict(bad)

    def test_files(self):
        d = folder("config_files")
        path = os.path.join(d, "lab.json")
        C.save_config(C.lab_setup(), path, note="  pedestal\r\nslot 3  \n", user="tester", run_name=None)
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
        self.assertEqual((doc["format"], doc["version"], doc["note"], doc["user"], "run_name" in doc),
                         ("v17webdaq-config", 1, "pedestal\nslot 3", "tester", False))
        cfg, note = C.load_config(path)
        self.assertEqual((C.to_dict(cfg), note), (C.to_dict(C.lab_setup()), "pedestal\nslot 3"))
        with open(path, "w") as f:
            json.dump(C.to_dict(C.lab_setup()), f)                 # a bare configuration is read too
        self.assertEqual(len(C.load_config(path)[0].boards), 3)
        for content in ("{not json", '{"format": "vx27webdaq-config", "config": {}}'):
            with open(path, "w") as f:
                f.write(content)
            with self.assertRaises(C.ConfigError):
                C.load_config(path)

    def test_check(self):
        lab = C.lab_setup()
        self.assertEqual(errors(lab), set())
        self.assertEqual(warnings(lab), {"trigger.software_target"})      # each board its own software triggers

        def where(change, level="error", base=None):
            cfg = (base or C.lab_setup()).copy()
            change(cfg)
            return errors(cfg) if level == "error" else warnings(cfg)

        def same(cfg, **kw):
            for k, v in kw.items():
                setattr(cfg.boards[1], k, v)
            cfg.boards[1].vme_base = cfg.boards[0].vme_base
        # two boards at the same link and VME base address; another link number, node, PID or host is another place
        self.assertIn("boards[1].vme_base", where(lambda c: same(c)))
        for other in ({"link_num": 1}, {"link": "PCI", "node": 1}, {"link": "USB_A4818", "pid": 7},
                      {"link": "ETH_V4718", "host": "10.0.0.1"}):
            self.assertNotIn("boards[1].vme_base", where(lambda c: same(c, **other)), other)
        self.assertIn("boards[0].vme_base", where(lambda c: setattr(c.boards[0], "vme_base", 0x32100004)))
        self.assertIn("boards[0].vme_base", where(lambda c: setattr(c.boards[0], "vme_base", 1 << 32)))
        # a VME board over the V1718 needs its base address; a desktop board has none
        self.assertIn("boards[0].vme_base", where(lambda c: setattr(c.boards[0], "vme_base", 0)))

        def desktop(cfg, base):
            cfg.boards[0].model, cfg.boards[0].vme_base, cfg.boards[0].link_num = "DT5725", base, 3
            cfg.boards[0].channels = C.channels_for("DT5725")
        self.assertNotIn("boards[0].vme_base", where(lambda c: desktop(c, 0)) | where(lambda c: desktop(c, 0), "warning"))
        self.assertIn("boards[0].vme_base", where(lambda c: desktop(c, 0x32100000), "warning"))
        self.assertIn("boards[0].host", where(lambda c: setattr(c.boards[0], "link", "ETH_V4718")))
        self.assertIn("boards[0].model", where(lambda c: setattr(c.boards[0], "model", "V1742")))
        # first_trigger: a pulse on every TRG-IN, from the first board's chain or an external fan-out
        for setup, target, cabling, bad in (("software", "each", "chain", True), ("logic_or", "each", "chain", True),
                                            ("wavedump", "each", "chain", True), ("master", "each", "chain", False),
                                            ("external", "each", "chain", False), ("external", "each", "fanout", False),
                                            ("software", "first", "chain", False)):
            def ft(c):
                c.run.start, c.trigger.setup, c.trigger.software_target = "first_trigger", setup, target
                c.trigger.external_cabling = cabling
                c.boards[0].channels[0].trigger = "ACQUISITION_ONLY"
            self.assertEqual("run.start" in where(ft), bad, (setup, target, cabling))
        one = C.lab_setup()
        one.boards = one.boards[:1]
        one.run.start = "first_trigger"
        self.assertNotIn("run.start", errors(one))              # one board: nothing to start on a pulse
        # sin_chain: TRG-OUT carries the run signal, so it cannot carry triggers
        for setup, target, cabling, bad in (("master", "each", "chain", True), ("external", "each", "chain", True),
                                            ("software", "first", "chain", True), ("logic_or", "each", "chain", True),
                                            ("external", "each", "fanout", False), ("software", "each", "chain", False)):
            def sc(c):
                c.run.start, c.trigger.setup, c.trigger.software_target = "sin_chain", setup, target
                c.trigger.external_cabling = cabling
                c.boards[0].channels[0].trigger = "ACQUISITION_ONLY"
            self.assertEqual("run.start" in where(sc), bad, (setup, target, cabling))

        def wd_out(c):
            c.run.start, c.trigger.setup = "sin_chain", "wavedump"
            c.boards[0].channels[0].trigger = "ACQUISITION_AND_TRGOUT"
        self.assertNotIn("run.start", where(wd_out))
        self.assertIn("run.start", where(wd_out, "warning"))
        # the polarities of a board's triggering channels, a record length the board rounds, the software rate

        def mixed(c):
            c.trigger.setup = "wavedump"
            for ch, pol in zip(c.boards[0].channels, ("POSITIVE", "NEGATIVE")):
                ch.trigger, ch.polarity = "ACQUISITION_ONLY", pol
        self.assertIn("boards[0].channels", where(mixed, "warning"))
        self.assertIn("boards[0].record_length", where(lambda c: setattr(c.boards[0], "record_length", 205), "warning"))
        self.assertNotIn("boards[0].record_length", where(lambda c: setattr(c.boards[0], "record_length", 205)))
        for rl in (5, 655351):
            self.assertIn("boards[0].record_length", where(lambda c: setattr(c.boards[0], "record_length", rl)), rl)
        self.assertIn("trigger.software_rate_hz", where(lambda c: setattr(c.trigger, "software_rate_hz", 0)))
        self.assertIn("trigger.software_rate_hz", where(lambda c: setattr(c.trigger, "setup", "logic_or"), "warning"))
        # boards that pass triggers to each other need the same FPIO level

        def ttl(c, setup):
            c.trigger.setup = setup
            c.boards[0].channels[0].trigger = "ACQUISITION_ONLY"
            c.boards[1].fpio_level = "TTL"
        self.assertIn("boards", where(lambda c: ttl(c, "master")))
        self.assertNotIn("boards", where(lambda c: ttl(c, "software")))
        # and the rest: names, numbers, what the boards said
        for name in ("built", "x_wavedump", "b0_001", "a b", "b426"):
            self.assertIn("boards[1].name", where(lambda c: setattr(c.boards[1], "name", name)), name)
        for field, value in (("post_trigger", 101), ("max_events_blt", 0), ("node", 8), ("link_num", 256),
                             ("run_delay", 256), ("link", "LAN"), ("fpio_level", "ECL"), ("external_trigger", "TRGOUT_ONLY")):
            self.assertIn(f"boards[0].{field}", where(lambda c: setattr(c.boards[0], field, value)), field)
        for field, value in (("threshold", ADC + 1), ("dc_offset", 51), ("baseline_level", 101), ("polarity", "UP"),
                             ("trigger", "ALWAYS"), ("baseline", "auto")):
            self.assertIn(f"boards[0].channels[2].{field}", where(lambda c: setattr(c.boards[0].channels[2], field, value)))
        self.assertIn("boards[0].registers[0]", where(lambda c: setattr(c.boards[0], "registers", [[0x8001, 1, 0xFF]])))
        self.assertIn("boards[0].registers[0]", where(lambda c: setattr(c.boards[0], "registers", [[0xEF24, 1, 0xFFFFFFFF]]),
                                                      "warning"))
        for field, value in (("duration_s", -1), ("file_mb", 8), ("hk_s", 0.5), ("sync_window_ns", 4), ("temp_warn_c", 200),
                             ("clock", "gps"), ("start", "now")):
            self.assertIn(f"run.{field}", where(lambda c: setattr(c.run, field, value)), field)
        self.assertIn("boards", where(lambda c: setattr(c, "boards", [])))
        self.assertIn("boards", where(lambda c: [setattr(b, "enabled", False) for b in c.boards]))
        self.assertIn("boards[0].model", errors(lab, facts={"b426": {"model": "V1730"}}))
        self.assertIn("boards[0].n_channels", errors(lab, facts={"b426": {"model": "V1725", "channels": 8}}))
        self.assertEqual(errors(lab, facts={"b426": {"model": "V1725B", "channels": 16}}), set())
        paths = C.lab_setup()
        paths.run.data_dir = "/does/not/exist"
        self.assertIn("run.data_dir", {p.where for p in C.check_config(paths) if p.level == "error"})

    def test_plan_order(self):
        """WaveDump 3.12's DoProgramDigitizer for one board: reset, the record, the I/O level, the block transfer,
        the acquisition mode, the triggers, the channel mask, per channel the DC offset, threshold and polarity,
        the couples' self-triggers, then the run's registers and WRITE_REGISTER last."""
        cfg = C.default_config()
        b = cfg.boards[0]
        for c, ch in enumerate(b.channels):
            ch.enabled = c in (0, 1, 5)
        b.channels[1].baseline, b.channels[1].dc_offset, b.channels[1].threshold = "offset", 20.0, 3000
        b.channels[5].polarity, b.channels[5].baseline_level = "NEGATIVE", 20.0
        b.test_pattern, b.fpio_level, b.max_events_blt, b.external_trigger = True, "TTL", 512, "ACQUISITION_AND_TRGOUT"
        b.registers = [[0x8000, 0x10, 0xFFFFFFFF], [0x1080, 5, 0xFF]]
        steps = C.plan(cfg, 0)
        self.assertEqual([s.call for s in steps],
                         ["Reset", "WriteRegister", "SetRecordLength", "SetPostTriggerSize", "SetIOLevel", "SetMaxNumEventsBLT",
                          "SetAcquisitionMode", "SetExtTriggerInputMode", "SetSWTriggerMode", "SetChannelEnableMask"]
                         + ["SetChannelDCOffset", "SetChannelTriggerThreshold", "SetTriggerPolarity"] * 3
                         + ["SetChannelSelfTrigger"] * 2 + ["WriteRegister"] * 3)
        self.assertEqual([s.text() for s in steps],
                         ["Reset()", "WriteRegister(0x8004, 0x0008)", "SetRecordLength(1000)", "SetPostTriggerSize(50)",
                          "SetIOLevel(TTL)", "SetMaxNumEventsBLT(512)", "SetAcquisitionMode(SW_CONTROLLED)",
                          "SetExtTriggerInputMode(ACQ_AND_EXTOUT)", "SetSWTriggerMode(ACQ_ONLY)",
                          "SetChannelEnableMask(0x0023)",
                          "SetChannelDCOffset(ch 0, 32767)", "SetChannelTriggerThreshold(ch 0, 8292)",
                          "SetTriggerPolarity(ch 0, rising edge)",
                          "SetChannelDCOffset(ch 1, 45874)", "SetChannelTriggerThreshold(ch 1, 3000)",
                          "SetTriggerPolarity(ch 1, rising edge)",
                          "SetChannelDCOffset(ch 5, 13107)", "SetChannelTriggerThreshold(ch 5, 13006)",
                          "SetTriggerPolarity(ch 5, falling edge)",
                          "SetChannelSelfTrigger(DISABLED, 0x0002)", "SetChannelSelfTrigger(DISABLED, 0x0020)",
                          "WriteRegister(0x811C, 0x00400000, mask 0x00600000)", "WriteRegister(0x8000, 0x0010)",
                          "WriteRegister(0x1080, 0x0005, mask 0x00FF)"])
        self.assertEqual([s.optional for s in steps].count(True), 1)        # the extended time tag only
        # BASELINE_LEVEL: the DAC's start value from the pulse's side; the threshold counts from the baseline
        self.assertEqual((C.dac_for_level(50, "POSITIVE"), C.dac_for_level(80, "POSITIVE"), C.dac_for_level(80, "NEGATIVE")),
                         (32767, 13107, 52428))
        self.assertEqual((C.dac_for_offset(-50), C.dac_for_offset(0), C.dac_for_offset(50)), (0, 32767, 65535))
        ch = C.Channel(polarity="NEGATIVE", baseline_level=20.0, threshold=50)
        self.assertAlmostEqual(C.target_baseline(ch, ADC), 0.8 * ADC)
        self.assertEqual(C.absolute_threshold(ch, 13000.4, ADC), 12950)
        self.assertEqual(C.absolute_threshold(C.Channel(threshold=99999), 8000, ADC), ADC)       # never past the ADC
        self.assertEqual(C.absolute_threshold(C.Channel(baseline="offset", threshold=-5), 0, ADC), 0)
        self.assertAlmostEqual(C.expected_baseline(C.Channel(baseline="offset", dc_offset=0.0), ADC),
                               ADC * (1.025 - 1.05 * 32767 / 65535))
        cfg.run.extended_ttt = False
        self.assertNotIn("WriteRegister(0x811C, 0x00400000, mask 0x00600000)", [s.text() for s in C.plan(cfg, 0)])

    def test_couple_self_triggers(self):
        """WaveDump.c for the 725/730: one self-trigger per couple of channels with a channel read out; it takes the
        even channel's mode (with the odd one only if that is not DISABLED), or the odd channel's when the even one's
        is DISABLED; the mask keeps the channels read out."""
        D, A, O, E = "DISABLED", "ACQUISITION_ONLY", "TRGOUT_ONLY", "ACQUISITION_AND_TRGOUT"
        on = [True] * 8
        self.assertEqual(C.pair_triggers([A, A, A, D, D, A, D, D], on), [(1, 0x3), (1, 0x4), (1, 0x20), (0, 0x80)])
        self.assertEqual(C.pair_triggers([O, E, D, O, E, D, D, D], on), [(2, 0x3), (2, 0x8), (3, 0x10), (0, 0x80)])
        self.assertEqual(C.pair_triggers([A, A, A, A], [False, False, True, False]), [(1, 0x4)])
        self.assertEqual(C.pair_triggers([A, A, D, A], [True, False, True, False]), [(1, 0x1), (1, 0x0)])
        self.assertEqual(C.pair_triggers([A] * 16, [False] * 16), [])
        # in the plan, as the trigger setup makes the modes
        cfg = boards_cfg(1, "wavedump")
        for c, mode in enumerate([A, A, D, E]):
            cfg.boards[0].channels[c].trigger = mode
        self.assertEqual(calls(cfg, 0, "SetChannelSelfTrigger")[:2], [[1, 0x3], [3, 0x8]])

    def test_trigger_setups(self):
        """Per setup: EXTERNAL_TRIGGER, the software trigger's mode, CHANNEL_TRIGGER of the channels, and which
        boards a Force trigger and the periodic software triggers go to."""
        D, A, O, E = "DISABLED", "ACQUISITION_ONLY", "TRGOUT_ONLY", "ACQUISITION_AND_TRGOUT"
        want = {("master", "each", "chain"): [(D, E, E), (E, A, D), (A, A, D)],
                ("external", "each", "chain"): [(E, E, D), (E, A, D), (A, A, D)],
                ("external", "each", "fanout"): [(A, A, D), (A, A, D), (A, A, D)],
                ("software", "each", "chain"): [(D, A, D), (D, A, D), (D, A, D)],
                ("software", "first", "chain"): [(D, E, D), (E, A, D), (A, A, D)],
                ("logic_or", "each", "chain"): [(A, A, O), (A, A, O), (A, A, O)],
                ("wavedump", "each", "chain"): [(A, A, A), (A, A, A), (A, A, A)]}
        targets = {("master", "each", "chain"): ([0], [0]), ("external", "each", "chain"): ([0], [0]),
                   ("external", "each", "fanout"): ([], []), ("software", "each", "chain"): ([0, 1, 2], [0, 1, 2]),
                   ("software", "first", "chain"): ([0], [0]), ("logic_or", "each", "chain"): ([], []),
                   ("wavedump", "each", "chain"): ([0, 1, 2], [0, 1, 2])}
        for (setup, target, cabling), boards in want.items():
            cfg = boards_cfg(3, setup)
            cfg.trigger.software_target, cfg.trigger.external_cabling, cfg.trigger.software_rate_hz = target, cabling, 5
            for b in cfg.boards:
                b.channels[0].trigger = A
            got = []
            for k in range(3):
                ext, sw, modes = C.trigger_settings(cfg, k)
                got.append((ext, sw, modes[0]))
                self.assertEqual(set(modes[1:]), {D}, (setup, k))
                self.assertEqual(calls(cfg, k, "SetExtTriggerInputMode"), [[C.TRGMODE[ext]]])
                self.assertEqual(calls(cfg, k, "SetSWTriggerMode"), [[C.TRGMODE[sw]]])
                self.assertEqual(calls(cfg, k, "SetChannelSelfTrigger")[0], [C.TRGMODE[modes[0]], 0x1 if modes[0] != D else 0x2])
            self.assertEqual(got, boards, (setup, target, cabling))
            self.assertEqual((C.force_targets(cfg), C.software_targets(cfg)), targets[(setup, target, cabling)], setup)
            self.assertEqual(C.common_trigger(cfg), setup in ("master", "external", "logic_or") or target == "first", setup)
            self.assertEqual(C.chained_trigger(cfg), (setup, cabling) in (("master", "chain"), ("external", "chain"))
                             or target == "first", setup)
        one = boards_cfg(1, "master")
        one.boards[0].channels[0].trigger = A
        self.assertEqual((C.trigger_settings(one, 0)[:2], C.trigger_settings(one, 0)[2][0], C.force_targets(one)),
                         ((D, A), A, [0]))                      # alone: nothing to pass on
        self.assertEqual(C.software_targets(boards_cfg(3, "master")), [])        # no rate, no software triggers

    def test_registers_of_the_run(self):
        """The 48-bit time tag, TRG-OUT carrying the RUN of sin_chain, the run start delay: register writes with
        masks, read, changed and written back; the board's own WRITE_REGISTER last."""
        cfg = boards_cfg(3, "external")
        cfg.trigger.external_cabling, cfg.run.start = "fanout", "sin_chain"
        run_out = "WriteRegister(0x811C, 0x00010000, mask 0x001F0000)"
        texts = [[s.text() for s in C.plan(cfg, k)] for k in range(3)]
        self.assertEqual([run_out in t for t in texts], [True, True, False])
        self.assertEqual([t[-1] for t in texts], [f"WriteRegister(0x8170, 0x000{2 - k}, mask 0x00FF)" for k in range(3)])
        self.assertEqual([C.run_delay(cfg, k) for k in range(3)], [2, 1, 0])
        why = [s.why for s in C.plan(cfg, 0) if s.call == "WriteRegister" and s.args[0] == C.REG_RUN_DELAY][0]
        self.assertEqual(why, "run start delay: 2 x 32 ns = 64 ns")
        v1730 = boards_cfg(2, "master", "V1730")
        v1730.run.start = "first_trigger"
        self.assertIn("run start delay: 1 x 16 ns = 16 ns", [s.why for s in C.plan(v1730, 0)])
        for start, delays in (("software", None), ("sin_fanout", [0, 0, 0]), ("first_trigger", [0, 0, 0])):
            cfg.run.start = start                               # (first_trigger with the fan-out: one pulse for all)
            got = [[s.args[1] for s in C.plan(cfg, k) if s.call == "WriteRegister" and s.args[0] == C.REG_RUN_DELAY]
                   for k in range(3)]
            self.assertEqual(got, [[d] for d in delays] if delays else [[], [], []], start)
        cfg.run.start, cfg.boards[1].run_delay = "software", 7    # a board's own delay is always written
        self.assertEqual(calls(cfg, 1, "WriteRegister")[-1], [C.REG_RUN_DELAY, 7])
        # masked writes change only their bits: here after SetIOLevel(TTL) set bit 0 of 0x811C
        from v17webdaq.daq.boards import send_step

        class Registers:
            def __init__(self):
                self.regs = {0x811C: 0x1}

            def read_register(self, addr):
                return self.regs.get(addr, 0)

            def write_register(self, addr, value):
                self.regs[addr] = value
        board = Registers()
        sin = boards_cfg(2, "software")
        sin.run.start = "sin_chain"
        for s in C.plan(sin, 0):
            if s.call == "WriteRegister" and s.args[0] == C.REG_FRONT_PANEL:
                send_step(board, s)
        self.assertEqual(board.regs[0x811C], 0x00410001)

    def test_run_steps(self):
        """What the DAQ does with each board at the start, per clock and start method, in the engine's order."""
        base = ["Calibrate (the ADCs)", "BASELINE_LEVEL: software triggers, the baseline measured, the DC offset moved until "
                "it is at its level, then the threshold set from it (as WaveDump)"]
        one = boards_cfg(1)
        self.assertEqual(C.run_steps(one, 0), base + ["SWStartAcquisition: the run starts"])
        one.run.start = "first_trigger"                         # one board: started by its command
        self.assertEqual(C.run_steps(one, 0)[-1], "SWStartAcquisition: the run starts")
        one.boards[0].startup_calibration = False
        for ch in one.boards[0].channels:
            ch.baseline = "offset"
        self.assertEqual(C.run_steps(one, 0), ["SWStartAcquisition: the run starts"])
        one.boards[0].model = "V1725S"
        self.assertEqual(C.run_steps(one, 0)[0], "no ADC calibration (an S version needs none)")
        cfg = boards_cfg(3, "master")
        cfg.run.clock, cfg.run.start = "chain", "first_trigger"
        cfg.boards[1].startup_calibration = False
        steps = [C.run_steps(cfg, k) for k in range(3)]
        self.assertEqual(steps[0][:2], ["check the clock: internal (the master: SW2 = INT), PLL locked (0x8104)",
                                        "Software Clock Sync (WriteRegister 0x813C), from the first board to the last"])
        self.assertEqual(steps[1][0], "check the clock: from CLK-IN (SW2 = EXT), PLL locked (0x8104)")
        self.assertEqual(steps[1][2], "Calibrate (the ADCs) (needed after the clock sync)")
        self.assertEqual(steps[0][-2:], ["SendSWtrigger before its own start: the start pulse for the other boards (no "
                                         "board records it)", "SWStartAcquisition: the run starts (the last of the boards)"])
        for k in (1, 2):
            self.assertEqual(steps[k][-2:], ["SetAcquisitionMode(FIRST_TRG_CONTROLLED)", "SWStartAcquisition arms it: it "
                                             "starts on its first TRG-IN pulse (that pulse is no trigger)"])
        kinds = {}
        for start, setup, cabling in (("software", "master", "chain"), ("first_trigger", "master", "chain"),
                                      ("first_trigger", "external", "fanout"), ("sin_chain", "external", "fanout"),
                                      ("sin_fanout", "external", "fanout")):
            cfg.run.start, cfg.trigger.setup, cfg.trigger.external_cabling = start, setup, cabling
            kinds[(start, cabling)] = ([C.start_kind(cfg, k) for k in range(3)], C.start_pulse(cfg))
            self.assertEqual([C.acquisition_mode(cfg, k) for k in range(3)],
                             [{"command": "SW_CONTROLLED", "trigger": "FIRST_TRG_CONTROLLED", "sin": "S_IN_CONTROLLED"}[x]
                              for x in kinds[(start, cabling)][0]])
            last = [C.run_steps(cfg, k)[-1] for k in range(3)]
            for x, text in zip(kinds[(start, cabling)][0], last):
                self.assertTrue(text.startswith({"command": "SWStartAcquisition: the run starts",
                                                 "trigger": "SWStartAcquisition arms it: it starts on its first TRG-IN",
                                                 "sin": "SWStartAcquisition arms it: it runs while its S-IN is high"}[x]))
        self.assertEqual(kinds, {("software", "chain"): (["command"] * 3, False),
                                 ("first_trigger", "chain"): (["command", "trigger", "trigger"], True),
                                 ("first_trigger", "fanout"): (["trigger"] * 3, False),
                                 ("sin_chain", "fanout"): (["command", "sin", "sin"], False),
                                 ("sin_fanout", "fanout"): (["sin"] * 3, False)})
        self.assertEqual(C.start_order(cfg), [2, 1, 0])          # the master last

    def test_lab_setup_and_live_settings(self):
        """The lab's crate: three V1725 on one V1718 with the runbook's pedestal settings; a channel's DC offset and
        threshold during a run."""
        cfg = C.lab_setup()
        self.assertEqual([(b.name, C.address_text(b), b.model, len(b.channels), b.record_length, b.post_trigger)
                          for b in cfg.boards],
                         [("b426", "USB 0 0x04260000", "V1725", 16, 200, 80), ("b488", "USB 0 0x32100000", "V1725", 16, 200, 80),
                          ("b421", "USB 0 0x32120000", "V1725", 16, 200, 80)])
        self.assertEqual((cfg.trigger.setup, cfg.trigger.software_rate_hz, cfg.trigger.software_target), ("software", 10.0, "each"))
        self.assertEqual(C.address_text(C.default_config().boards[0]), "USB 0 0x32100000")
        b = C.Board(link="PCI", link_num=1, node=2, vme_base=0x32100000)
        self.assertEqual(C.address_text(b), "PCI 1 2 0x32100000")
        b.link, b.pid = "USB_A4818", 12345
        self.assertEqual(C.address_text(b), "USB_A4818 12345 2 0x32100000")
        b = cfg.boards[0]
        self.assertEqual(C.live_setting(b, 3, "dc_offset", 40000), ("SetChannelDCOffset", [3, 40000]))
        self.assertEqual(C.live_setting(b, 3, "threshold", 8300.0), ("SetChannelTriggerThreshold", [3, 8300]))
        for bad in ((16, "threshold", 100), (-1, "dc_offset", 0), (0, "dc_offset", 65536), (0, "dc_offset", -1),
                    (0, "threshold", ADC + 1), (0, "threshold", 10.5), (0, "record_length", 100)):
            with self.assertRaises(C.ConfigError, msg=bad):
                C.live_setting(b, *bad)
        self.assertEqual((C.role(0, 1), C.role(0, 3), C.role(1, 3), C.role(2, 3)), ("single", "master", "middle", "last"))
        self.assertEqual((C.pre_trigger(b), C.event_bytes(b)), (40, 16 + 2 * 16 * 200))
        self.assertEqual(C.branch_name("b-4.2"), "b_4_2")


# ---- WaveDump's files ----
PEDESTAL_SLOT3 = """[COMMON]
OPEN USB 0 0x04260000

RECORD_LENGTH  200
DECIMATION_FACTOR  1
POST_TRIGGER  80
PULSE_POLARITY  POSITIVE
EXTERNAL_TRIGGER   DISABLED
FPIO_LEVEL  NIM
OUTPUT_FILE_FORMAT  ASCII
OUTPUT_FILE_HEADER  NO
TEST_PATTERN   NO

ENABLE_INPUT          YES
BASELINE_LEVEL        50
TRIGGER_THRESHOLD     100
CHANNEL_TRIGGER       DISABLED
""" + "".join(f"[{c}]\nENABLE_INPUT           YES\n" for c in range(16))


class WdConfigTests(unittest.TestCase):
    def test_the_runbooks_pedestal_file(self):
        """The runbook's pedestal_slot3.txt gives the lab setup's first board; DECIMATION_FACTOR is not for a 725."""
        b, notes, seen = wdconfig.read(PEDESTAL_SLOT3, C.Board("b426"))
        self.assertEqual(dataclasses.asdict(b), dataclasses.asdict(C.lab_setup().boards[0]))
        self.assertEqual(notes, ["line 5: DECIMATION_FACTOR not used: only 724 and 740 boards decimate"])
        self.assertIn("ENABLE_INPUT[15]", seen)
        self.assertIn("RECORD_LENGTH", seen)

    def test_write_and_read(self):
        b = C.lab_setup().boards[1]
        b.channels[3].trigger = "ACQUISITION_AND_TRGOUT"
        b.channels[5].baseline, b.channels[5].dc_offset = "offset", -20.0
        b.channels[6].polarity, b.channels[6].baseline_level = "NEGATIVE", 30.5
        b.channels[7].enabled = False
        b.registers = [[0x8000, 0x10, 0xFFFFFFFF], [0x811C, 0x4000, 0xC000]]
        b.output_format, b.output_header, b.test_pattern, b.startup_calibration = "BINARY", True, True, False
        b.max_events_blt, b.fpio_level, b.external_trigger, b.record_length, b.post_trigger = 500, "TTL", \
            "ACQUISITION_AND_TRGOUT", 520, 75
        text = wdconfig.write(b, "pedestal")
        self.assertIn("# WaveDump configuration file of board b488 (V1725): pedestal", text)
        self.assertIn("\nOPEN USB 0 0x32100000\n", text)
        self.assertIn("\nWRITE_REGISTER  811C 4000 C000\n", text)
        self.assertLess(text.index("[6]\nENABLE_INPUT  YES\nPULSE_POLARITY  NEGATIVE"), text.index("BASELINE_LEVEL  30.5"))
        back, notes, _ = wdconfig.read(text, C.Board(b.name, model=b.model))
        self.assertEqual(notes, [])
        self.assertEqual(dataclasses.asdict(back), dataclasses.asdict(b))
        for link, words, place in (("USB", "OPEN USB 1 0x32100000", (1, 0, 0x32100000, 0, "")),
                                   ("USB", "OPEN USB 2 32120000", (2, 0, 0x32120000, 0, "")),      # without 0x: hex
                                   ("USB", "OPEN USB 3", (3, 0, 0, 0, "")),                         # a desktop board
                                   ("PCI", "OPEN PCI 0 2 0x32100000", (0, 2, 0x32100000, 0, "")),
                                   ("USB_A4818", "OPEN USB_A4818 12345 1 0x32100000", (0, 1, 0x32100000, 12345, "")),
                                   ("USB_A4818", "OPEN USB_A4818_V3718 7 0 32100000", (0, 0, 0x32100000, 7, "")),
                                   ("USB_V4718", "OPEN USB_V4718 4321 3 0x32120000", (0, 3, 0x32120000, 4321, "")),
                                   ("ETH_V4718", "OPEN ETH_V4718 192.168.0.10 0 0x32100000", (0, 0, 0x32100000, 0, "192.168.0.10")),
                                   ("ETH_V4718", "OPEN ETH_V4718 10.0.0.2 0x32110000", (0, 0, 0x32110000, 0, "10.0.0.2"))):
            got, notes, _ = wdconfig.read(f"[COMMON]\n{words}\n")
            self.assertEqual(([], got.link, (got.link_num, got.node, got.vme_base, got.pid, got.host)), (notes, link, place), words)
            again, _, _ = wdconfig.read(wdconfig.write(got))
            self.assertEqual(wdconfig.open_line(again), wdconfig.open_line(got), words)

    def test_the_rules_of_the_file(self):
        text = """# a comment
[COMMON]
RECORD_LENGTH  520   # samples
POST_TRIGGER  30
TRIGGER_THRESHOLD  100
BASELINE_LEVEL  40
@OFF
RECORD_LENGTH  999
FPIO_LEVEL  TTL
@ON
[3]
TRIGGER_THRESHOLD  250
DC_OFFSET  -10
RECORD_LENGTH  1030
[COMMON]
CHANNEL_TRIGGER  ACQUISITION_ONLY
[5]
CHANNEL_TRIGGER  DISABLED
[TR0]
TRIGGER_THRESHOLD  7
[20]
TRIGGER_THRESHOLD  9
[COMMON]
MAX_NUM_EVENTS_BLT  0x10
EXTERNAL_TRIGGER  MAYBE
POST_TRIGGER  much
DRS4_FREQUENCY  0
GNUPLOT_PATH  /usr/bin/
FAST_TRIGGER  ACQUISITION_ONLY
NO_SUCH_SETTING  1
OPEN  SERIAL 0
"""
        old = C.Board("b7", record_length=200, max_events_blt=100, fpio_level="NIM")
        old.channels = C.channels_for(old.model)
        for ch in old.channels:
            ch.polarity = "NEGATIVE"
        b, notes, seen = wdconfig.read(text, old)
        self.assertEqual((b.record_length, b.post_trigger, b.fpio_level, b.max_events_blt, b.external_trigger),
                         (1030, 30, "NIM", 16, "ACQUISITION_ONLY"))         # in order: [3]'s RECORD_LENGTH came later
        self.assertEqual([ch.threshold for ch in b.channels], [100] * 3 + [250] + [100] * 12)
        self.assertEqual((b.channels[3].baseline, b.channels[3].dc_offset, b.channels[2].baseline, b.channels[2].baseline_level),
                         ("offset", -10.0, "level", 40.0))
        self.assertEqual([ch.trigger for ch in b.channels].count("DISABLED"), 1)
        self.assertEqual(b.channels[5].trigger, "DISABLED")
        self.assertEqual({ch.polarity for ch in b.channels}, {"NEGATIVE"})   # not in the file: the board's own
        self.assertEqual(b.name, "b7")
        self.assertEqual(old.record_length, 200)                    # the board given is not changed
        lines = {int(n.split(":")[0].split()[1]): n for n in notes}
        self.assertEqual(sorted(lines), [14, 19, 21, 25, 26, 27, 28, 29, 30, 31])
        self.assertIn("RECORD_LENGTH in [3] applies to the whole board", lines[14])
        self.assertIn("[TR0] is not a section of a 725/730 board", lines[19])
        self.assertIn("b7 has channels 0-15", lines[21])
        self.assertIn("MAYBE is not one of DISABLED, ACQUISITION_ONLY, ACQUISITION_AND_TRGOUT", lines[25])
        self.assertIn("POST_TRIGGER much", lines[26])
        self.assertIn("DRS4_FREQUENCY not used: 742 boards only", lines[27])
        self.assertIn("GNUPLOT_PATH not used", lines[28])
        self.assertIn("FAST_TRIGGER not used", lines[29])
        self.assertIn("NO_SUCH_SETTING is not a WaveDump setting V17webDAQ knows", lines[30])
        self.assertIn("SERIAL is not a link type", lines[31])
        self.assertTrue({"TRIGGER_THRESHOLD", "TRIGGER_THRESHOLD[3]", "CHANNEL_TRIGGER[5]", "MAX_NUM_EVENTS_BLT"} <= seen)
        self.assertNotIn("FPIO_LEVEL", seen)
        d = folder("wdconfig_main")
        with open(os.path.join(d, "x.txt"), "w") as f:
            f.write(PEDESTAL_SLOT3)
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(wdconfig.main([os.path.join(d, "x.txt")]), 0)
        self.assertEqual(json.loads(said.getvalue())["board"]["record_length"], 200)


class WaveDumpOutputTests(unittest.TestCase):
    def data(self, d, ettt=False, max_bytes=2 << 30, events=3):
        w = R.RawWriter(os.path.join(d, "run00002_b1"), {"run": "run00002", "extended_ttt": ettt,
                                                         "board": {"name": "b1", "output_format": "ASCII", "output_header": True,
                                                                   "dc_offsets": {"1": 32767, "4": 1000}}},
                        max_bytes=max_bytes)
        for k in range(events):
            w.write(R.encode_event(7 + k, 100 * (k + 1) + (5 << 32 if ettt else 0), [1, 4],
                                   np.array([[k, 10 + k, 100, 16383], [9, 99, 999, 9999]], np.uint16), board_id=5,
                                   pattern=0x12AB, ettt=ettt))
        w.close()
        return w.files

    def test_formats(self):
        """WaveDump 3.12's WriteOutputFiles, byte for byte: waveN.txt or waveN.dat per channel, with and without
        the header of each event."""
        d = folder("wavedump_formats")
        raw = self.data(d)[0]
        s = wavedump_out.write(raw)                             # the file's own settings: ASCII with the header
        self.assertEqual((s["format"], s["header"], s["events"], s["channels"], s["parts"], s["folder"]),
                         ("ASCII", True, 3, [1, 4], 1, os.path.join(d, "run00002_b1_wavedump")))
        with open(os.path.join(s["folder"], "wave1.txt"), "rb") as f:
            text = f.read()
        self.assertEqual(text, b"".join(b"Record Length: 4\nBoardID:  5\nChannel: 1\nEvent Number: %d\nPattern: 0x12AB\n"
                                        b"Trigger Time Stamp: %d\nDC offset (DAC): 0x7FFF\n%d\n%d\n100\n16383\n"
                                        % (7 + k, 100 * (k + 1), k, 10 + k) for k in range(3)))
        with open(os.path.join(s["folder"], "wave4.txt"), "rb") as f:
            self.assertIn(b"DC offset (DAC): 0x03E8\n9\n99\n999\n9999\n", f.read())
        s = wavedump_out.write(raw, os.path.join(d, "plain"), "ASCII", False)
        with open(os.path.join(d, "plain", "wave4.txt"), "rb") as f:
            self.assertEqual(f.read(), b"9\n99\n999\n9999\n" * 3)
        s = wavedump_out.write(raw, os.path.join(d, "bin"), "BINARY", True)
        self.assertEqual(s["files"], [os.path.join(d, "bin", "wave1.dat"), os.path.join(d, "bin", "wave4.dat")])
        with open(os.path.join(d, "bin", "wave1.dat"), "rb") as f:
            self.assertEqual(f.read(), b"".join(struct.pack("<6I", 24 + 2 * 4, 5, 0x12AB, 1, 7 + k, 100 * (k + 1))
                                                + struct.pack("<4H", k, 10 + k, 100, 16383) for k in range(3)))
        wavedump_out.write(raw, os.path.join(d, "bin_plain"), "BINARY", False)
        with open(os.path.join(d, "bin_plain", "wave4.dat"), "rb") as f:
            self.assertEqual(f.read(), struct.pack("<4H", 9, 99, 999, 9999) * 3)
        # with the extended time tag the PATTERN field holds bits 47-32 of the time tag; the word is bits 31-0
        ext = self.data(folder("wavedump_ettt"), ettt=True)[0]
        s = wavedump_out.write(ext, None, "BINARY", True)
        with open(os.path.join(s["folder"], "wave1.dat"), "rb") as f:
            self.assertEqual(struct.unpack_from("<6I", f.read()), (32, 5, 5, 1, 7, 100))
        values = np.array([0, 9, 10, 99, 100, 999, 1000, 9999, 10000, 16383])
        self.assertEqual(wavedump_out.ascii_samples(values), "".join(f"{v}\n" for v in values).encode())

    def test_parts_into_one_folder(self):
        d = folder("wavedump_parts")
        files = self.data(d, max_bytes=2 * 32, events=5)        # 32 bytes an event: two per file
        self.assertEqual([os.path.basename(p) for p in files], ["run00002_b1.raw", "run00002_b1_001.raw", "run00002_b1_002.raw"])
        self.assertEqual(wavedump_out.parts(files[1]), files)
        self.assertEqual(wavedump_out.folder_name(files[2]), os.path.join(d, "run00002_b1_wavedump"))
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(wavedump_out.main([files[1], "--format", "binary", "--no-header"]), 0)
        self.assertIn("wrote " + os.path.join(d, "run00002_b1_wavedump") + ": 5 events, channels 1, 4 (BINARY, without header)",
                      said.getvalue())
        with open(os.path.join(d, "run00002_b1_wavedump", "wave1.dat"), "rb") as f:
            self.assertEqual(f.read(), b"".join(struct.pack("<4H", k, 10 + k, 100, 16383) for k in range(5)))
        with open(os.path.join(d, "broken.raw"), "wb") as f:
            f.write(b"not a data file")
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(wavedump_out.main([os.path.join(d, "broken.raw")]), 2)
        self.assertIn("ERROR:", said.getvalue())


# ---- the simulator and the sync check ----
class SimulatorTests(unittest.TestCase):
    def crate(self, options="--rate 0", cfg=None):
        from v17webdaq.daq.sim import Crate, layout_of
        cfg = cfg or boards_cfg(1)
        crate = Crate(options, cfg.boards, layout_of(cfg))
        return crate, [crate.open(b) for b in cfg.boards]

    def test_commands_read_the_clock_under_the_lock(self):
        """A command takes its time under the crate lock (taken before, another call holding the lock could make
        events past the moment of a stop that the other boards then lack)."""
        crate, (board,) = self.crate("--rate 10")
        owned, real = [], crate.now
        crate.now = lambda: (owned.append(crate.lock._is_owned()), real())[1]
        for name in ("Reset", "SWStartAcquisition", "SendSWtrigger", "SWStopAcquisition"):
            board.call(name)
        board.read_register(0x8104)
        board.read_data()
        self.assertTrue(owned)
        self.assertTrue(all(owned), owned)

    def test_the_board_takes_the_calls(self):
        from v17webdaq.daq.boards import BoardError, identify, send_step
        cfg = boards_cfg(1)
        b = cfg.boards[0]
        for c, ch in enumerate(b.channels):
            ch.enabled = c < 2
        b.record_length, b.test_pattern = 205, True
        crate, (board,) = self.crate(cfg=cfg)
        for s in C.plan(cfg, 0):
            send_step(board, s)
        self.assertEqual((board.get("GetRecordLength"), board.get("GetChannelEnableMask")), (210, 0x3))  # 10 samples a step
        self.assertEqual(board.read_register(0x811C) >> 21 & 3, 0b10)        # the extended time tag
        f = identify(board)
        self.assertEqual((f["model"], f["family_code"], f["firmware"], f["version_name"], f["memory"], f["pll_ok"],
                          f["clock_external"], f["running"]), ("V1725", 14, "waveform recording", "V1725", "640 kS/ch", True,
                                                               False, False))
        board.call("SWStartAcquisition")
        self.assertTrue(board.read_register(0x8104) >> 2 & 1)
        board.call("SendSWtrigger")
        e = R.decode_event(board.read_data(), 0, True)
        self.assertEqual((e.channels, e.samples, e.event_counter, e.board_id), ([0, 1], 210, 0, 3))
        self.assertEqual(e.waveforms[0, :5].tolist(), [0, 1, 2, 3, 4])      # TEST_PATTERN: a triangle
        self.assertEqual(board.read_data(), b"")
        with self.assertRaises(BoardError):
            board.call("SetChannelEnableMask", 0xF)                          # not while it runs
        with self.assertRaises(BoardError):
            board.call("SetChannelDCOffset", 16, 100)
        board.close()
        with self.assertRaises(BoardError):
            board.read_register(0x8104)
        from v17webdaq.daq.sim import parse_options
        for bad in ("--rate x", "--share 2", "--fail melt:b0", "--colour red"):
            with self.assertRaises(ValueError, msg=bad):
                parse_options(bad)

    def test_software_triggers_and_the_memory(self):
        """Every software trigger becomes an event while the board is read; unread, its memory (1024 events of 200
        samples on a 640 kS board) fills and it loses the rest."""
        cfg = boards_cfg(1)
        cfg.boards[0].record_length = 200
        crate, (board,) = self.crate(cfg=cfg)
        from v17webdaq.daq.boards import send_step
        for s in C.plan(cfg, 0):
            send_step(board, s)
        board.call("SWStartAcquisition")
        events = 0
        for k in range(3000):
            board.call("SendSWtrigger")
            if k % 100 == 99:
                events += R.scan(board.read_data()).events
        self.assertEqual((events, board.lost), (3000, 0))
        for k in range(1500):
            board.call("SendSWtrigger")
        self.assertEqual((board.capacity(), len(board.events), board.lost), (1024, 1024, 476))
        self.assertTrue(board.read_register(0x8104) >> 4 & 1)          # the memory is full
        self.assertEqual(R.scan(board.read_data()).events, 1023)       # one block: MAX_NUM_EVENTS_BLT events

    def test_a_clock_chain_syncs_from_the_first_board(self):
        """0x813C lines a board's clock up with CLK-IN only once the board before it has been synced; the first
        board of a chain runs on its own clock, the others on CLK-IN."""
        cfg = boards_cfg(3)
        cfg.run.clock = "chain"
        crate, boards = self.crate(cfg=cfg)
        self.assertEqual([b.clock_external() for b in boards], [False, True, True])
        boards[2].write_register(C.REG_CLOCK_SYNC, 1)
        self.assertFalse(boards[2].synced)
        for b in boards:
            b.write_register(C.REG_CLOCK_SYNC, 1)
        self.assertEqual([b.synced for b in boards], [True, True, True])


class SyncCheckTests(unittest.TestCase):
    def test_counts(self):
        """One clock: the timestamps less their offset at the first common counter, within the window."""
        from v17webdaq.daq.sync import SyncCheck
        ids = np.arange(100, dtype=np.int64)
        s = SyncCheck(["m", "a", "b"], 1000, same_clock=True)
        a_ids = np.delete(ids, 50)                              # a lacks counter 50
        a_ts = a_ids * 1000 + 40
        a_ts[a_ids == 60] += 500                                # and its counter 60 is 4 µs late
        s.add(0, ids[:40], ids[:40] * 1000)
        s.add(1, a_ids[:30], a_ts[:30])
        s.add(2, ids, ids * 1000 + 3)                           # b: always 3 ticks (24 ns) later: the cables
        s.process()
        self.assertEqual(s.checked, 30)                         # only the counters every board has passed
        s.add(0, ids[40:], ids[40:] * 1000)
        s.add(1, a_ids[30:], a_ts[30:])
        s.process(final=True)
        v = s.view()
        self.assertEqual((v["checked"], v["built"], v["out_of_sync"], v["same_clock"]), (100, 98, 1, True))
        self.assertEqual(v["missing"], {"m": 0, "a": 1, "b": 0})
        self.assertEqual((v["offsets"]["b"]["mean_ns"], v["offsets"]["b"]["zero_ns"], v["offsets"]["a"]["zero_ns"]),
                         (0.0, 24, 320))
        self.assertEqual(v["offsets"]["a"]["max_ns"], 4000.0)
        self.assertEqual(v["first_bad"], {"trigger_id": 60, "timestamps": {"m": 60000, "a": 60540, "b": 60003}})
        self.assertIn("missing: a 1", s.summary())
        self.assertIn("(timestamps)", s.summary())

    def test_independent_clocks(self):
        """Own clocks: the times between triggers are compared (the window plus 200 ppm of the time); a board that
        lost a trigger has its counters shifted from there on."""
        from v17webdaq.daq.sync import SyncCheck
        rng = np.random.default_rng(4)
        t = np.cumsum(rng.integers(100_000, 2_000_000, 400)).astype(np.int64)        # 0.8-16 ms apart
        ids = np.arange(len(t), dtype=np.int64)
        s = SyncCheck(["m", "a"], 1000, same_clock=False)
        s.add(0, ids, t)
        s.add(1, ids, np.round(t * (1 + 80e-6)).astype(np.int64) + 123456)          # 80 ppm fast, started apart
        s.process(final=True)
        self.assertEqual((s.view()["built"], s.view()["out_of_sync"]), (400, 0))
        self.assertIn("(times between triggers)", s.summary())
        lost = SyncCheck(["m", "a"], 1000, same_clock=False)
        lost.add(0, ids, t)
        lost.add(1, ids[:-1], np.delete(t, 200))                # a lost the trigger at 200: its counters shift
        lost.process(final=True)
        v = lost.view()
        self.assertEqual((v["missing"], v["out_of_sync"] > 0, v["first_bad"]["trigger_id"]), ({"m": 0, "a": 1}, True, 200))

    def test_the_masters_start_pulse(self):
        """skip: the first events of a board that no other board has (the start pulse the master recorded) are left
        out and its counters shifted down."""
        from v17webdaq.daq.sync import SyncCheck
        ids = np.arange(10, dtype=np.int64)
        s = SyncCheck(["m", "a"], 1000, same_clock=True, skip=[1, 0])
        s.add(0, np.arange(11, dtype=np.int64), np.concatenate(([5], ids * 1000 + 900)))
        s.add(1, ids, ids * 1000 + 950)
        s.process(final=True)
        self.assertEqual((s.view()["checked"], s.view()["built"], s.view()["missing"]), (10, 10, {"m": 0, "a": 0}))


# ---- whole runs ----
class DaqRunTests(unittest.TestCase):
    """Whole runs of python -m v17webdaq.daq run with simulated boards (a few seconds each)."""

    def files(self, d):
        raw = os.path.join(d, "raw")
        return {n: os.path.join(raw, n) for n in sorted(os.listdir(raw)) if n.endswith(".raw")}

    def heads(self, d):
        out = {}
        for n, p in self.files(d).items():
            with R.RawFile(p) as f:
                out[n[len("run00007_"):-4]] = f.headers()
        return out

    def applied(self, d):
        out = {}
        for n, p in self.files(d).items():
            with R.RawFile(p) as f:
                out[n[len("run00007_"):-4]] = f.header["applied"]
        return out

    def assert_clean(self, code, log, status, n_boards=3):
        self.assertEqual(code, 0, log)
        self.assertEqual(status["phase"], "finished")
        self.assertEqual([b["ended"] for b in status["boards"]], ["drained"] * n_boards)
        self.assertNotIn("ERROR", log)

    def assert_in_sync(self, status, same_clock=True, at_least=20):
        """The sync check: every board has every trigger, within the window."""
        m = status["matching"]
        n = status["boards"][0]["events"]
        self.assertGreaterEqual(n, at_least)
        self.assertEqual((m["applies"], m["same_clock"]), (True, same_clock))
        self.assertEqual((m["checked"], m["built"], m["out_of_sync"]), (n, n, 0), m)
        self.assertEqual(set(m["missing"].values()) | set(m["late"].values()), {0})
        self.assertEqual({b["events"] for b in status["boards"]}, {n})

    def built(self, d, raw_name="run00007_b421.raw"):
        """The event building of the run (python -m v17webdaq.core.eventbuild): (its output, the events tree, its
        settings)."""
        import uproot
        p = tool("eventbuild", self.files(d)[raw_name])
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        with uproot.open(os.path.join(d, "raw", "run00007_built.root")) as r:
            return p.stdout, r["events"].arrays(library="np"), json.loads(str(r["settings"]))

    def test_pedestal(self):
        """The lab's pedestal run: software triggers to each board, BASELINE_LEVEL (the baselines found, the thresholds
        from them), the data files and their headers, the housekeeping, the live files; then the ROOT file and
        WaveDump's files of a board."""
        import uproot
        from v17webdaq.core import rootconv
        cfg = small(C.lab_setup())
        cfg.boards[2].channels[1].polarity, cfg.boards[2].channels[1].baseline_level = "NEGATIVE", 20.0
        self.assertEqual(errors(cfg), set())
        code, log, status, d = run_daq("pedestal", cfg, "--rate 0 --seed 3", note="pedestal, 源 off")
        self.assert_clean(code, log, status)
        self.assertEqual(status["matching"], {"applies": False, "why": "each board triggers by itself"})
        self.assertEqual((status["force_targets"], status["simulator"], status["stop_reason"]),
                         (["b426", "b488", "b421"], True, "run time reached"))
        for b, cb in zip(status["boards"], cfg.boards):
            self.assertGreaterEqual(b["events"], 12, b["name"])          # 10 per second for 2 s
            self.assertEqual((b["first_trigger"], b["last_trigger"]), (0, b["events"] - 1))
            self.assertEqual(sorted(b["baselines"]), ["0", "1", "2", "3"])
            for c, base in b["baselines"].items():
                ch = cb.channels[int(c)]
                self.assertLessEqual(abs(base - C.target_baseline(ch, ADC)), 0.002 * ADC, (b["name"], c, base))
                want = base + ch.threshold if ch.polarity == "POSITIVE" else base - ch.threshold
                self.assertEqual(b["thresholds"][c], round(want), (b["name"], c))
        self.assertGreater(status["boards"][2]["baselines"]["1"], 13000)     # 20 % below the top: negative pulses
        files = self.files(d)
        self.assertEqual(sorted(files), ["run00007_b421.raw", "run00007_b426.raw", "run00007_b488.raw"])
        raw = files["run00007_b488.raw"]
        n = status["boards"][1]["events"]
        with R.RawFile(raw) as f:
            h = f.header
            self.assertEqual((h["format"], h["run"], h["note"], h["simulator"], h["extended_ttt"], h["trigger_setup"],
                              h["common_trigger"], h["clock"]),
                             ("v17webdaq-raw", "run00007", "pedestal, 源 off", True, True, "software", False, "independent"))
            self.assertEqual((h["board"]["name"], h["board"]["role"], h["board"]["model"], h["board"]["sample_ns"],
                              h["board"]["record_length"], h["board"]["pre_trigger"], h["board"]["address"]),
                             ("b488", "middle", "V1725", 4.0, 200, 40, "USB 0 0x32100000"))
            self.assertEqual(h["applied"], [s.text() for s in C.plan(cfg, 1)])
            self.assertEqual((h["board"]["thresholds"], h["board"]["dc_offsets"]),
                             (status["boards"][1]["thresholds"], status["boards"][1]["dacs"]))
            self.assertEqual(len(f), n)
            ev = f.event(0)
            self.assertEqual((ev.channels, ev.samples, ev.board_id), ([0, 1, 2, 3], 200, 5))
            w = ev.waveforms.astype(float)                      # a pedestal: the baseline and its noise only
            self.assertLess(np.abs(w - np.median(w, axis=1, keepdims=True)).max(), 20)
        hk = rootconv.read_hk(status["boards"][1]["hk_file"])
        self.assertEqual(os.path.dirname(status["boards"][1]["hk_file"]), cfg.run.data_dir)
        self.assertGreaterEqual(len(hk["time"]), 3)
        for col in ("run_s", "temp_ch0", "temp_ch3", "temp_max", "acq_status", "failure", "events_stored", "pll_ok", "events"):
            self.assertIn(col, hk)
        self.assertEqual(int(hk["events"][-1]), n)              # the last reading: after the stop
        self.assertEqual(status["boards"][1]["monitors"]["pll_ok"], 1)
        with open(os.path.join(d, "live", "b426.evt"), "rb") as f:
            self.assertEqual(R.decode_event(f.read(), 0, True).channels, [0, 1, 2, 3])
        with open(os.path.join(d, "live", "combined.set"), "rb") as f:
            info, events = R.unpack_set(f.read())
        self.assertEqual((info["common"], info["matched_by"], sorted(events)), (False, "none", ["b421", "b426", "b488"]))
        # the ROOT file: the note edited after the run, the housekeeping beside the data
        with open(raw[:-4] + ".json", "w", encoding="utf-8") as f:
            json.dump({"note": "edited note"}, f)
        p = tool("rootconv", raw)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(f"check: {n} events in the raw file, {n} in the ROOT file", p.stdout)
        with uproot.open(raw[:-4] + ".root") as r, R.RawFile(raw) as f:
            t = r["events"]
            self.assertEqual((t.num_entries, t["ch3"].typename), (n, "uint16_t[200]"))
            self.assertNotIn("ch4", t.keys())
            self.assertEqual(str(r["note"]), "edited note")
            settings = json.loads(str(r["settings"]))
            self.assertEqual((settings["board"]["name"], settings["truncated"]), ("b488", False))
            k = n // 2
            self.assertTrue(np.array_equal(t["ch3"].array(library="np", entry_start=k, entry_stop=k + 1)[0],
                                           f.event(k).waveform(3)))
            hd = f.headers()
            self.assertTrue(np.array_equal(t["time_ns"].array(library="np"), hd["timestamp"] * np.uint64(8)))
            self.assertTrue(np.array_equal(t["event_counter"].array(library="np"), hd["event_counter"]))
            self.assertEqual(r["hk"].num_entries, len(hk["time"]))
            self.assertIn("temp_ch0", r["hk"].keys())
        # WaveDump's files of the board: its settings (ASCII, no header), a sample per line
        s = wavedump_out.write(raw)
        self.assertEqual((s["format"], s["header"], s["events"], s["channels"], s["folder"]),
                         ("ASCII", False, n, [0, 1, 2, 3], os.path.join(cfg.run.data_dir, "run00007_b488_wavedump")))
        with open(os.path.join(s["folder"], "wave1.txt")) as f:
            values = [int(x) for x in f.read().split()]
        self.assertEqual(len(values), n * 200)
        self.assertLess(abs(np.median(values) - status["boards"][1]["baselines"]["1"]), 5)

    def test_master_and_clock_chain(self):
        """The master triggers on its channels and passes the trigger on TRG-OUT -> TRG-IN; one clock along the
        chain; the others start on the master's start pulse: the same triggers on every board, the same event
        counters, timestamps a constant apart; then the event building of the run."""
        cfg = lab_cfg("master", clock="chain", start="first_trigger")
        self.assertEqual(errors(cfg), set())
        code, log, status, d = run_daq("master_chain", cfg, "--rate 60 --seed 5")
        self.assert_clean(code, log, status)
        self.assert_in_sync(status)
        self.assertIn("clock chain: Software Clock Sync sent from the first board to the last", log)
        self.assertIn("start pulse sent: b488, b421 started on it", log)
        self.assertEqual(log.count("armed: it starts on its first TRG-IN pulse"), 2)
        self.assertEqual((status["master_skip"], status["force_targets"]), (0, ["b426"]))
        lines = log.splitlines()                                # the writer threads log at once: whole lines only
        self.assertNotIn("", lines)
        self.assertEqual([ln.count(": data file ") for ln in lines if ": data file " in ln], [1, 1, 1])
        heads = self.heads(d)
        for name in ("b488", "b421"):
            self.assertTrue(np.array_equal(heads[name]["event_counter"], heads["b426"]["event_counter"]), name)
            dt = heads[name]["timestamp"].astype(np.int64) - heads["b426"]["timestamp"].astype(np.int64)
            self.assertLessEqual(int(dt.max() - dt.min()), 2, name)      # one clock: within 16 ns
        applied = self.applied(d)
        self.assertEqual([[s for s in applied[b] if s.startswith("WriteRegister(0x8170")] for b in ("b426", "b488", "b421")],
                         [["WriteRegister(0x8170, 0x0002, mask 0x00FF)"], ["WriteRegister(0x8170, 0x0001, mask 0x00FF)"],
                          ["WriteRegister(0x8170, 0x0000, mask 0x00FF)"]])
        self.assertIn("SetChannelSelfTrigger(ACQ_AND_EXTOUT, 0x0003)", applied["b426"])
        with open(os.path.join(d, "live", "combined.set"), "rb") as f:
            info, events = R.unpack_set(f.read())
        self.assertEqual((info["common"], info["matched_by"]), (True, "event counter"))
        self.assertEqual(len({e.trigger_id for e in events.values()}), 1)
        out, a, settings = self.built(d)
        n = status["boards"][0]["events"]
        self.assertIn(f"check: {n} triggers of b426, {n} entries", out)
        self.assertTrue(a["complete"].all() and (a["n_boards"] == 3).all())
        self.assertLessEqual(int(np.abs(a["b488_dt_ns"]).max()), 24)          # 2 ticks, from an offset between ticks
        self.assertTrue(np.array_equal(a["b421_event_counter"], a["event_counter"]))
        self.assertEqual((settings["format"], settings["reference"], settings["window_ns"], settings["ids_differ"]),
                         ("v17webdaq-built", "b426", 1000, {"b426": 0, "b488": 0, "b421": 0}))
        self.assertEqual(a["b421_ch3"].shape, (n, 200))
        with R.RawFile(self.files(d)["run00007_b421.raw"]) as f:
            self.assertTrue(np.array_equal(a["b421_ch3"][5], f.event(5).waveform(3)))

    def test_common_triggers(self):
        """An external trigger along the TRG-OUT -> TRG-IN chain, one into every TRG-IN (every board started by its
        first pulse), and the OR of every board's channel triggers in a logic unit: every board records every
        trigger, with the same event counter."""
        for name, setup, cabling, start in (("external_chain", "external", "chain", "software"),
                                            ("external_fanout", "external", "fanout", "first_trigger"),
                                            ("logic_or", "logic_or", "chain", "software")):
            cfg = lab_cfg(setup, clock="chain", start=start, cabling=cabling)
            self.assertEqual(errors(cfg), set(), name)
            code, log, status, d = run_daq(name, cfg, "--rate 60 --seed 5")
            self.assert_clean(code, log, status)
            self.assert_in_sync(status)
            heads = self.heads(d)
            for b in ("b488", "b421"):
                self.assertTrue(np.array_equal(heads[b]["event_counter"], heads["b426"]["event_counter"]), (name, b))
            if name == "external_fanout":       # one pulse into every TRG-IN started every board: one time for all
                self.assertEqual(log.count("armed: it starts on its first TRG-IN pulse"), 3)
                self.assertIn("the run starts on the first board's start signal (its first TRG-IN pulse): waiting for it", log)
                self.assertIn("run started: the first board saw its start signal", log)
                for b in ("b488", "b421"):
                    self.assertTrue(np.array_equal(heads[b]["timestamp"], heads["b426"]["timestamp"]), b)
            self.assertEqual(status["force_targets"], {"external_chain": ["b426"], "external_fanout": [],
                                                       "logic_or": []}[name])
            if name == "logic_or":
                self.assertIn("SetChannelSelfTrigger(EXTOUT_ONLY, 0x0003)", self.applied(d)["b421"])

    def test_s_in_starts(self):
        """sin_chain: TRG-OUT of each board carries its RUN into S-IN of the next; sin_fanout: one gate into every
        S-IN, which the run waits for (its run time counts from it)."""
        cfg = lab_cfg("external", clock="chain", start="sin_chain", cabling="fanout")
        self.assertEqual(errors(cfg), set())
        code, log, status, d = run_daq("sin_chain", cfg, "--rate 60 --seed 5")
        self.assert_clean(code, log, status)
        self.assert_in_sync(status)
        self.assertEqual(log.count("armed: it runs while its S-IN is high"), 2)
        self.assertIn("b426: started", log)
        run_out = "WriteRegister(0x811C, 0x00010000, mask 0x001F0000)"
        self.assertEqual([run_out in a for a in self.applied(d).values()], [False, True, True])   # b421, b426, b488
        cfg = lab_cfg("external", clock="chain", start="sin_fanout", cabling="fanout", seconds=1)
        code, log, status, d = run_daq("sin_fanout", cfg, "--rate 60 --seed 5 --sin 0.5")
        self.assert_clean(code, log, status)
        self.assert_in_sync(status, at_least=15)
        self.assertEqual(log.count("armed: it runs while its S-IN is high"), 3)
        self.assertIn("the run starts on the first board's start signal (S-IN): waiting for it", log)
        self.assertIn("run started: the first board saw its start signal", log)
        self.assertGreater(status["boards"][0]["last_timestamp"] * 8e-9, 0.8)       # a whole second after the gate
        heads = self.heads(d)
        for b in ("b488", "b421"):
            self.assertTrue(np.array_equal(heads[b]["timestamp"], heads["b426"]["timestamp"]), b)

    def test_independent_clocks(self):
        """Every board on its own oscillator (up to 50 ppm apart): the sync check compares the times between
        triggers, and the event building maps each board's time onto the first's (an offset and a rate)."""
        cfg = lab_cfg("master")
        code, log, status, d = run_daq("independent", cfg, "--rate 60 --seed 5 --ppm 50")
        self.assert_clean(code, log, status)
        self.assert_in_sync(status, same_clock=False)
        self.assertIn("on every board within 1000 ns (times between triggers), 0 out of sync", log)
        heads = self.heads(d)
        t0 = heads["b426"]["timestamp"].astype(np.int64)
        drift = {}
        for b in ("b488", "b421"):
            dt = heads[b]["timestamp"].astype(np.int64) - t0
            drift[b] = (dt[-1] - dt[0]) / (t0[-1] - t0[0]) * 1e6                # ppm
            self.assertTrue(1 < abs(drift[b]) < 100, drift)
        out, a, settings = self.built(d)
        self.assertEqual(settings["complete"], settings["triggers"])
        self.assertTrue(a["complete"].all())
        self.assertLessEqual(int(np.abs(a["b421_dt_ns"]).max()), 24)
        for b in settings["boards"][1:]:
            self.assertAlmostEqual(b["rate_ppm"], -drift[b["name"]], delta=1.0)
            self.assertEqual(b["ids_differ"], 0)

    def test_boards_that_trigger_by_themselves(self):
        """WaveDump's own settings: each board on its own channels and clock (one board with negative pulses); such
        a run has no sync check and is not built."""
        cfg = lab_cfg("wavedump")
        for ch in cfg.boards[2].channels:
            ch.polarity = "NEGATIVE"
        self.assertEqual(errors(cfg), set())
        code, log, status, d = run_daq("self_trigger", cfg, "--rate 40 --seed 7")
        self.assert_clean(code, log, status)
        self.assertEqual(status["matching"], {"applies": False, "why": "each board triggers by itself"})
        for name, path in self.files(d).items():
            with R.RawFile(path) as f:
                self.assertGreater(len(f), 20, name)
                up = down = 0
                for k in range(len(f)):
                    w = f.event(k).waveforms.astype(np.int64)
                    base = np.median(w, axis=1, keepdims=True)
                    up += int((w - base).max() > 300)
                    down += int((base - w).max() > 300)
                self.assertGreater(max(up, down), 0.6 * len(f), name)          # pulses (besides the software triggers)
                self.assertEqual(min(up, down), 0, name)                         # all in the board's direction
                self.assertEqual(down > 0, "b421" in name, name)
        p = tool("eventbuild", self.files(d)["run00007_b426.raw"])
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("skipped: run run00007: its boards did not share their triggers", p.stdout)
        self.assertFalse(os.path.exists(os.path.join(d, "raw", "run00007_built.root")))

    def test_failures(self):
        """A board that cannot be opened, whose PLL is not locked, whose clock is not the chain's, that refuses a
        call: the run ends before it starts. A read error during the run: that board fails, the others end cleanly."""
        cfg = small(C.lab_setup(), seconds=3)
        code, log, status, d = run_daq("fail_open", cfg.copy(), "--fail open:b488")
        self.assertEqual((code, status["phase"]), (1, "failed"))
        self.assertIn("ERROR: b488: cannot open the board at USB 0 0x32100000: CAEN_DGTZ_OpenDigitizer2: DigitizerNotFound "
                      "(-24)", log)
        self.assertEqual([b["state"] for b in status["boards"]], ["connected", "error", "waiting"])
        self.assertEqual(os.listdir(os.path.join(d, "raw")), [])
        code, log, status, d = run_daq("fail_pll", cfg.copy(), "--fail pll:b421")
        self.assertEqual(code, 1)
        self.assertIn("ERROR: b421: its PLL is not locked: 0x8104 bit 7 still 0 after 1 s", log)
        self.assertIn("It runs on its own clock: check SW2 = INT and a ref50 PLL file", log)
        self.assertIn("the runbook, steps 0, 4 and 5", status["boards"][2]["message"])
        code, log, status, d = run_daq("fail_call", cfg.copy(), "--fail call:b488:SetChannelSelfTrigger")
        self.assertEqual(code, 1)
        self.assertIn("ERROR: b488: the board refused SetChannelSelfTrigger(DISABLED, 0x0002): "
                      "CAEN_DGTZ_SetChannelSelfTrigger: GenericError (-2)", log)
        self.assertEqual(os.listdir(os.path.join(d, "raw")), [])
        chain = cfg.copy()
        chain.run.clock = "chain"
        code, log, status, d = run_daq("fail_clock", chain.copy(), "--fail clock:b488:int")
        self.assertEqual(code, 1)
        self.assertIn("ERROR: b488: it runs on its internal clock, but the clock chain needs its clock from CLK-IN", log)
        code, log, status, d = run_daq("fail_clock_master", chain.copy(), "--fail clock:b426:ext")
        self.assertEqual(code, 1)
        self.assertIn("ERROR: b426: the master of the clock chain runs on CLK-IN", log)
        slow = cfg.copy()
        slow.run.duration_s = 5                                 # (BASELINE_LEVEL takes some 50 reads; then 2 ms a read)
        code, log, status, d = run_daq("fail_read", slow, "--rate 0 --fail read:b488:150")
        self.assertEqual((code, status["phase"], status["stop_reason"]), (1, "failed", "a board failed"))
        self.assertIn("ERROR: b488: CAEN_DGTZ_ReadData: CommError (-1) (simulated)", log)
        self.assertEqual([b["ended"] for b in status["boards"]], ["drained", "error", "drained"])
        self.assertEqual([b["state"] for b in status["boards"]], ["stopped", "error", "stopped"])
        self.assertIn("run run00007 FAILED (a board failed)", log)
        self.assertLess(status["t"], 4)

    def test_a_full_board_and_a_dead_channel(self):
        """A board whose memory holds 2 events loses triggers: the sync check counts them missing (its counters
        shift), the event building finds every event it has; a channel that reads 0 is a warning of BASELINE_LEVEL."""
        cfg = lab_cfg("master", clock="chain", start="first_trigger")
        code, log, status, d = run_daq("full_board", cfg, "--rate 300 --seed 2 --fail full:b488 --fail dead:b421:2")
        self.assert_clean(code, log, status)                    # warnings only
        self.assertIn("WARNING: b421: the baseline of ch2 (0, wanted 8192) did not reach its level: a dead channel", log)
        self.assertEqual(status["boards"][2]["baselines"]["2"], 0.0)
        ev = {b["name"]: b["events"] for b in status["boards"]}
        self.assertEqual(ev["b421"], ev["b426"])
        self.assertGreater(ev["b426"], 200)
        self.assertLess(ev["b488"], ev["b426"])
        m = status["matching"]
        self.assertEqual(m["missing"], {"b426": 0, "b488": ev["b426"] - ev["b488"], "b421": 0})
        self.assertGreater(m["out_of_sync"], 0)
        self.assertIn("WARNING: sync check:", log)
        out, a, settings = self.built(d)
        self.assertEqual((settings["found"]["b488"], settings["complete"], settings["triggers"]),
                         (ev["b488"], ev["b488"], ev["b426"]))
        self.assertGreater(settings["ids_differ"]["b488"], 0)
        self.assertEqual(settings["ids_differ"]["b421"], 0)
        self.assertIn("event counters differ from the reference's in b488", out)
        self.assertTrue(a["b421_found"].all())
        self.assertFalse(a["b488_ch0"][~a["b488_found"]].any())          # zeros where the board lacks the trigger

    def test_stop_and_max_events(self):
        """Stop (SIGTERM) during the run, and the event limit (the software triggers, 10 per second, reach it in
        about a second; the run time of 20 s is the bound)."""
        cfg = small(C.lab_setup(), seconds=20)
        code, log, status, d = run_daq("sigterm", cfg.copy(), "--rate 0", stop_after=1.0)
        self.assert_clean(code, log, status)
        self.assertEqual(status["stop_reason"], "Stop (SIGTERM)")
        self.assertIn("stopping: Stop (SIGTERM)", log)
        self.assertGreater(min(b["events"] for b in status["boards"]), 3)
        self.assertLess(status["t"], 10)
        cfg.run.max_events = 8
        code, log, status, d = run_daq("max_events", cfg, "--rate 0")
        self.assert_clean(code, log, status)
        self.assertEqual(status["stop_reason"], "8 events on b426")
        self.assertGreaterEqual(status["boards"][0]["events"], 8)
        self.assertLess(status["t"], 10)

    def test_a_configuration_with_errors_is_refused(self):
        """The DAQ program checks the configuration as the page does (config.check_config) and refuses one with
        errors before it touches a board: an unknown trigger setup (one of another program's, which would never
        trigger), no rate for the software setup, two boards at one address."""
        cfg = small(C.lab_setup())
        cfg.trigger.setup = "periodic"
        cfg.boards[1].vme_base = cfg.boards[0].vme_base
        t0 = time.monotonic()
        code, log, status, d = run_daq("refused", cfg, "--rate 40")
        self.assertLess(time.monotonic() - t0, 20)
        self.assertEqual((code, status["phase"]), (1, "failed"))
        self.assertIn("ERROR: the configuration has an error (trigger.setup): must be one of wavedump, master, external, "
                      "software, logic_or", log)
        self.assertIn("ERROR: the configuration has an error (boards[1].vme_base): b488 and b426 have the same link and "
                      "VME base address", log)
        self.assertIn("run run00007 FAILED", log)
        self.assertNotIn("data file", log)
        self.assertEqual([b["state"] for b in status["boards"]], ["waiting"] * 3)
        self.assertEqual(os.listdir(os.path.join(d, "raw")), [])
        cfg = small(C.lab_setup())
        cfg.trigger.software_rate_hz = 0
        code, log, status, d = run_daq("refused_rate", cfg, "--rate 40")
        self.assertEqual(code, 1)
        self.assertIn("ERROR: the configuration has an error (trigger.software_rate_hz): the setup software needs a rate of "
                      "software triggers (more than 0 Hz)", log)
        self.assertEqual(status["errors"], ["the configuration has an error (trigger.software_rate_hz): the setup software "
                                            "needs a rate of software triggers (more than 0 Hz)"])

    def test_control_during_the_run(self):
        """The server's commands during a run (control/N.json): a Force trigger to the first board, which passes it
        on; a channel's DC offset and threshold; anything else refused."""
        cfg = small(C.lab_setup(), seconds=30)
        cfg.run.clock, cfg.trigger.software_target = "chain", "first"
        p, d = start_daq("control", cfg, "--rate 0 --seed 2")

        def ask(n, req):
            path = os.path.join(d, "control", f"{n}.json")
            with open(f"{path}.part", "w") as f:
                json.dump(req, f)
            os.replace(f"{path}.part", path)
            for _ in range(200):
                time.sleep(0.02)
                try:
                    with open(os.path.join(d, "control", f"{n}.done")) as f:
                        return json.load(f)
                except (OSError, ValueError):
                    pass
            self.fail(f"no answer to {req}")
        try:
            self.assertTrue(wait_for_phase(d, p))
            r = ask("001", {"cmd": "swtrigger", "user": "tester"})
            self.assertEqual((r["ok"], r["boards"]), (True, ["b426"]))
            r = ask("002", {"cmd": "set", "user": "tester", "board": "b488", "channel": 1, "what": "dc_offset", "value": 40000})
            self.assertEqual((r["ok"], r["value"]), (True, 40000))
            r = ask("003", {"cmd": "set", "user": "tester", "board": "b488", "channel": 1, "what": "threshold", "value": 9000})
            self.assertEqual((r["ok"], r["value"]), (True, 9000))
            for n, bad in (("004", {"cmd": "set", "board": "b488", "channel": 1, "what": "record_length", "value": 64}),
                           ("005", {"cmd": "set", "board": "b488", "channel": 16, "what": "threshold", "value": 9000}),
                           ("006", {"cmd": "set", "board": "b488", "channel": 0, "what": "threshold", "value": "x"}),
                           ("007", {"cmd": "set", "board": "nope", "channel": 0, "what": "threshold", "value": 9}),
                           ("008", {"cmd": "explode"}), ("009", [1, 2])):
                self.assertFalse(ask(n, bad)["ok"], bad)
            time.sleep(0.3)
            p.send_signal(signal.SIGTERM)
            out = finish(p)
        finally:
            stop(p)
        self.assertEqual(p.returncode, 0, out)
        self.assertIn("Force trigger (tester): software trigger to b426", out)
        self.assertIn("changed during the run (tester): b488 ch1 dc_offset = 40000", out)
        st = status_of(d)
        self.assertEqual([(c["board"], c["channel"], c["what"], c["value"], c["ok"]) for c in st["changes"]],
                         [("b488", 1, "dc_offset", 40000, True), ("b488", 1, "threshold", 9000, True)])
        self.assertEqual((st["boards"][1]["dacs"]["1"], st["boards"][1]["thresholds"]["1"]), (40000, 9000))
        m = st["matching"]                                      # the forced trigger is on every board too
        self.assertEqual((m["out_of_sync"], set(m["missing"].values())), (0, {0}))
        self.assertEqual(len({b["events"] for b in st["boards"]}), 1)

    def test_board_checks(self):
        """What a board says it is must fit the run: the waveform recording firmware, a 725 or 730, the model and
        channels of the configuration, a locked PLL, the clock of its place in a clock chain."""
        from v17webdaq.daq.engine import Run
        d = folder("board_checks")
        C.save_config(C.lab_setup(), os.path.join(d, "config.json"), run_name="run00001")
        run = Run(d, "", out=io.StringIO())
        br = run.boards[0]
        good = {"model": "V1725", "family_code": 14, "channels": 16, "adc_bits": 14, "firmware": "waveform recording",
                "pll_ok": True, "board_ready": True, "clock_external": False}
        for change, why in (({"firmware": "DPP", "amc_fw": "136.09"}, "it runs a DPP firmware (AMC 136.09)"),
                            ({"model": "V1751", "family_code": 5}, "V17webDAQ drives 725 and 730 boards only"),
                            ({"model": "V1730", "family_code": 11}, "the configuration says V1725"),
                            ({"channels": 8}, "it has 8 channels; the configuration has 16"),
                            ({"pll_ok": False}, "its PLL is not locked: 0x8104 bit 7 still 0")):
            br.facts = dict(good, **change)
            self.assertIn(why, run.check_board(br), change)
        br.facts = dict(good, adc_bits=14, model="V1725B")
        self.assertEqual(run.check_board(br), "")
        self.assertEqual((br.model.family, br.model.adc_max), ("725", ADC))
        br.facts = dict(good, clock_external=True)              # independent clocks: a warning only
        self.assertEqual(run.check_board(br), "")
        self.assertIn("it takes its clock from CLK-IN (SW2 = EXT) while the run's clocks are independent", run.warnings[-1])
        run.same_clock = True
        self.assertIn("the master of the clock chain runs on CLK-IN", run.check_board(br))
        slave = run.boards[1]
        slave.facts = dict(good, clock_external=False)
        self.assertIn("the clock chain needs its clock from CLK-IN", run.check_board(slave))
        slave.facts = dict(good, clock_external=True)
        self.assertEqual(run.check_board(slave), "")

    def test_real_board_errors(self):
        """Without libCAENDigitizer.so the real board's code gives a BoardError, no crash (the library is looked for
        in an empty folder only: no board is reached)."""
        from v17webdaq.daq.boards import BoardError, RealBoard
        empty = folder("no_library")
        with self.assertRaises(BoardError) as err:
            RealBoard(C.lab_setup().boards[0], lib_folder=empty)
        self.assertIn("CAENDigitizer cannot be loaded", str(err.exception))


class RootTests(unittest.TestCase):
    def test_records_of_different_lengths_and_exit_codes(self):
        """A file whose events change their length (a jagged branch), the check of a ROOT file against the raw
        file, and the exit codes: 0 they agree, 1 they differ, 2 it failed."""
        import uproot
        from v17webdaq.core import rootconv
        d = folder("root_files")

        def raw_file(name, n, value=100):
            w = R.RawWriter(os.path.join(d, name), {"run": "run00003", "extended_ttt": False, "board": {"name": "b0"}})
            for k in range(n):
                w.write(R.encode_event(k, 1000 * k, [0, 2], np.full((2, 8 if k < 3 else 16), value + k, np.uint16)))
            w.close()
            return w.files[0]
        raw = raw_file("run00003_b0", 6)
        out = os.path.join(d, "run00003_b0.root")
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(rootconv.main([raw]), 0)
        self.assertIn("check: 6 events in the raw file, 6 in the ROOT file", said.getvalue())
        with uproot.open(out) as r:
            t = r["events"]
            self.assertEqual([len(x) for x in t["ch2"].array(library="np")], [8, 8, 8, 16, 16, 16])
            self.assertEqual(t["n_samples"].array(library="np").tolist(), [8] * 3 + [16] * 3)
            self.assertEqual(t["ch2"].array(library="np")[4].tolist(), [104] * 16)
            self.assertEqual(str(r["note"]), "")
        self.assertEqual(rootconv.check(raw, out), (6, 6, True, ""))
        self.assertEqual(rootconv.check(raw_file("run00004_b0", 5), out)[2:], (False, "the numbers of events differ"))
        self.assertEqual(rootconv.check(raw_file("run00005_b0", 6, value=200), out)[2:],
                         (False, "the samples of event 0, channel 0 differ"))
        with mock.patch.object(rootconv, "check", return_value=(6, 5, False, "the numbers of events differ")), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(rootconv.main([raw, os.path.join(d, "again.root")]), 1)
        self.assertIn("check: 6 events in the raw file, 5 in the ROOT file; the numbers of events differ", said.getvalue())
        with open(os.path.join(d, "broken.raw"), "wb") as f:
            f.write(b"not a data file")
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(rootconv.main([os.path.join(d, "broken.raw")]), 2)
        self.assertIn("ERROR: broken.raw is not a V17webDAQ data file", said.getvalue())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(rootconv.main([]), 2)


class DaqCommandTests(unittest.TestCase):
    """check, apply and reg: one JSON line per board (the Check boards button, Send to boards, the Boards tool)."""

    def config(self, name):
        d = folder(name)
        path = os.path.join(d, "lab.json")
        cfg = C.lab_setup()
        cfg.boards[2].enabled = False
        C.save_config(cfg, path)
        return d, path, cfg

    def test_check(self):
        d, path, cfg = self.config("cmd_check")
        code, res, text = daq("check", path, "--simulate", "--rate 5", "--registers", os.path.join(d, "regs"))
        self.assertEqual((code, [r["name"] for r in res]), (0, ["b426", "b488", "b421"]), text)    # also one switched off
        for k, r in enumerate(res):
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["address"], C.address_text(cfg.boards[k]))
            f = r["facts"]
            self.assertEqual((f["model"], f["family"], f["channels"], f["adc_bits"], f["firmware"], f["serial"], f["pll_ok"],
                              f["version_name"], f["memory"], f["form_factor"]),
                             ("V1725", "725", 16, 14, "waveform recording", 400 + k, True, "V1725", "640 kS/ch", "VME64"))
            self.assertIn("temp_ch15", r["monitors"])
            self.assertNotIn("warnings", r)
            with open(r["tree"], encoding="utf-8") as fh:
                regs = json.load(fh)["registers"]
            names = {x[1] for x in regs}
            self.assertTrue({"Acquisition Status", "Board Failure Status", "DC Offset (ch15)", "Trigger Threshold (ch0)"} <= names)
            self.assertEqual(len(regs), 25 + 8 * 16)
        code, res, text = daq("check", path, "--simulate", "--fail open:b421 --fail pll:b488")
        self.assertEqual((code, [r["ok"] for r in res]), (1, [True, True, False]), text)
        self.assertIn("its PLL is not locked", res[1]["warnings"][0])
        self.assertIn("DigitizerNotFound", res[2]["error"])
        code, res, text = daq("check", path, "--simulate", "", "--board", "b488")
        self.assertEqual((code, [r["name"] for r in res]), (0, ["b488"]))

    def test_apply(self):
        """Send to boards: every board switched on reset and programmed as at the start of a run (the calls of
        plan(), the calibration, BASELINE_LEVEL), without data."""
        d, path, cfg = self.config("cmd_apply")
        code, res, text = daq("apply", path, "--simulate", "--rate 5")
        self.assertEqual((code, [r["name"] for r in res]), (0, ["b426", "b488"]), text)
        for k, r in enumerate(res):
            self.assertTrue(r["ok"] and not r["warnings"], r)
            self.assertEqual((r["record_length"], r["post_trigger"], r["sent"]), (200, 80, len(C.plan(cfg, k))))
            self.assertEqual(sorted(r["baselines"], key=int), [str(c) for c in range(16)])
            for c, base in r["baselines"].items():
                self.assertLessEqual(abs(base - ADC / 2), 0.002 * ADC)
                self.assertEqual(r["thresholds"][c], round(base + 100))
        self.assertEqual(os.listdir(d), ["lab.json"])           # no data, no run folder
        code, res, text = daq("apply", path, "--simulate", "--fail call:b426:SetChannelSelfTrigger")
        self.assertEqual((code, [r["ok"] for r in res]), (1, [False, False]), text)
        self.assertIn("the board refused SetChannelSelfTrigger", res[0]["error"])
        self.assertIn("b426: the board refused", res[1]["error"])         # not reached: the board before it failed
        code, res, text = daq("apply", path, "--simulate", "--fail dead:b488:5")
        self.assertEqual((code, [r["ok"] for r in res]), (0, [True, True]), text)
        self.assertIn("the baseline of ch5 (0, wanted 8192) did not reach its level", res[1]["warnings"][0])
        code, res, text = daq("apply", path, "--simulate", "--rate x")
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", text)
        self.assertIn("simulator options", res[-1]["error"])
        code, res, text = daq("apply", path, "--simulate", "", "--board", "b421")      # switched off
        self.assertEqual((code, res), (1, [{"error": "no board b421 switched on in the configuration"}]))
        bad = cfg.copy()                                        # a configuration with errors reaches no board
        bad.trigger.setup = "periodic"
        C.save_config(bad, path)
        code, res, text = daq("apply", path, "--simulate", "--rate 5")
        refused = "the configuration has an error (trigger.setup): must be one of wavedump, master, external, software, logic_or"
        self.assertEqual((code, [(r.get("name"), r.get("ok"), r["error"]) for r in res]),
                         (1, [("b426", False, refused), ("b488", False, refused), (None, None, refused)]), text)
        self.assertEqual([r["sent"] for r in res[:2]], [0, 0])

    def test_reg(self):
        """The Boards tool's manual controller: one register read or written, or a command; bad addresses, values
        and commands refused."""
        from v17webdaq.daq.boards import COMMANDS
        d, path, cfg = self.config("cmd_reg")
        code, res, text = daq("reg", path, "--board", "b488", "--simulate", "", "--write", "8170", "0x5")
        self.assertEqual((code, res), (0, [{"board": "b488", "ok": True, "address": 0x8170, "value": 5}]), text)
        code, res, text = daq("reg", path, "--board", "b488", "--simulate", "", "--read", "0x8104")
        self.assertEqual((code, res[0]["ok"], res[0]["address"]), (0, True, 0x8104), text)
        self.assertTrue(res[0]["value"] >> 7 & 1)               # the PLL is locked
        for cmd in COMMANDS:
            code, res, text = daq("reg", path, "--board", "b426", "--simulate", "", "--cmd", cmd)
            self.assertEqual((code, res), (0, [{"board": "b426", "ok": True, "command": cmd}]), text)
        for args in (("--write", "8171", "1"), ("--write", "10000", "1"), ("--write", "8170", "100000000"),
                     ("--read", "8106"), ("--read", "12345"), ("--read", "zz"), ("--write", "8170", "x"),
                     ("--cmd", "Explode")):
            code, res, text = daq("reg", path, "--board", "b488", "--simulate", "", *args)
            self.assertEqual((code, res[0]["ok"]), (1, False), args)
            self.assertNotIn("value", res[0], args)
        code, res, text = daq("reg", path, "--board", "nope", "--simulate", "", "--read", "8104")
        self.assertEqual((code, res), (1, [{"ok": False, "error": "no board nope in the configuration"}]))
        code, res, text = daq("reg", path, "--board", "b488", "--simulate", "--fail open:b488", "--read", "8104")
        self.assertEqual((code, res[0]["ok"]), (1, False))
        self.assertIn("DigitizerNotFound", res[0]["error"])


class RepositoryTests(unittest.TestCase):
    """Only the code, the scripts and their documents go into git: no data, ever."""

    ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    SUFFIXES = (".py", ".js", ".css", ".html", ".svg", ".sh", ".md", ".toml", ".lock", ".txt")
    OTHERS = {".gitignore", "src/v17webdaq/web/static/i18n/zh.json", "src/v17webdaq/web/static/i18n/ja.json",
              "src/v17webdaq/web/static/vendor/uplot/LICENSE"}

    def git(self, *args, stdin=None):
        return subprocess.run(["git", "-C", self.ROOT, "--no-optional-locks", *args], input=stdin, capture_output=True,
                              text=True)

    def setUp(self):
        if self.git("rev-parse", "--is-inside-work-tree").stdout.strip() != "true":
            self.skipTest("not a git repository")

    def committed(self) -> list[str]:
        """What git has and what git add -A would take: the tracked files and those neither tracked nor ignored."""
        tracked = self.git("ls-files", "-z").stdout.split("\0")
        status = self.git("status", "--porcelain", "-z", "--untracked-files=all").stdout.split("\0")
        untracked = [e[3:] for e in status if e.startswith("?? ")]
        return sorted({f for f in tracked + untracked if f and os.path.isfile(os.path.join(self.ROOT, f))})

    def test_only_code(self):
        files = self.committed()
        self.assertGreater(len(files), 30)
        self.assertIn("src/v17webdaq/core/rawdata.py", files)
        self.assertEqual([f for f in files if not f.endswith(self.SUFFIXES) and f not in self.OTHERS], [])
        self.assertEqual([f for f in files if os.path.getsize(os.path.join(self.ROOT, f)) > 200_000], [])

    def test_data_are_ignored(self):
        data = ["run00001_b0.raw", "elsewhere/run00001_b0_001.raw", "x/run00001_b0.root", "a.root.part", "live/b0.evt",
                "x/live/combined.set", "x/control/1.done", "data/run00001_b0.json", "runs/20261111_141418/config.json",
                "my_config.json", "status.json", "x/run.json", "daq.log", "x/daq.pid", "x/daq.exit",
                "mydata/run00001_b0_hk.csv", "x/run00001_b0_wavedump/wave0.dat", "a.npy", "b.h5", "V17_ENV/bin/python",
                "wheels/numpy.whl", ".test_tmp/core/a.raw", "src/v17webdaq/__pycache__/a.pyc", "tests/__pycache__/b.pyc"]
        out = self.git("check-ignore", "--no-index", "--stdin", stdin="\n".join(data)).stdout.split("\n")
        self.assertEqual(sorted(set(data) - set(out)), [])
        code = ["src/v17webdaq/web/static/i18n/zh.json", "src/v17webdaq/core/rawdata.py", "tests/test_core.py", "setup.sh",
                "README.md", "pyproject.toml", "requirements.lock", "src/v17webdaq/web/static/vendor/uplot/uPlot.iife.min.js"]
        self.assertEqual(self.git("check-ignore", "--no-index", "--stdin", stdin="\n".join(code)).stdout.split(), [])


if __name__ == "__main__":
    unittest.main()
