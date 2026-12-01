"""The rules that came from the review of Vx27webDAQ's core and DAQ code (2026-11-10), as they apply to V17webDAQ and
its 725/730 boards, and the defects found while these tests were ported (2026-11-12): each test fails on code without
its rule or fix. Each docstring names its finding: C1, D2, ... from Vx27webDAQ's review, V1, V2, ... found here.

Everything the tests write stays in .test_tmp/core/<test>. No test touches a real board.
"""

import contextlib
import copy
import io
import json
import os
import signal
import struct
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

import numpy as np

from v17webdaq.core import config as C
from v17webdaq.core import rawdata as R
from tests.test_core import (STARTED, boards_cfg, daq, errors, finish, folder, lab_cfg, run_daq, small, start_daq,
                             status_of, stop, wait_for_phase, warnings)


def tearDownModule():
    for p in STARTED:
        stop(p)


# ---- the configuration ----
class ConfigFixTests(unittest.TestCase):
    def test_numbers_that_are_no_settings(self):
        """C11: NaN, Infinity and 1e400 (JSON reads it as Infinity) are refused as ConfigError, never an
        OverflowError, and never stored; so are numbers too large for any register."""
        too_long = "1" + "0" * 400
        for text in ('{"run": {"duration_s": 1e400}}', '{"run": {"hk_s": 1e400}}', '{"run": {"hk_s": NaN}}',
                     '{"run": {"hk_s": Infinity}}', '{"run": {"duration_s": "Infinity"}}', '{"run": {"hk_s": "nan"}}',
                     '{"boards": [{"record_length": 1e400}]}', '{"boards": [{"channels": [{"dc_offset": -Infinity}]}]}',
                     '{"run": {"duration_s": %s}}' % too_long, '{"run": {"hk_s": %s}}' % too_long,
                     '{"boards": [{"vme_base": 1e400}]}', '{"boards": [{"vme_base": "%s"}]}' % too_long,
                     '{"boards": [{"run_delay": NaN}]}', '{"boards": [{"registers": [[32768, 1e400]]}]}',
                     '{"trigger": {"software_rate_hz": Infinity}}', '{"boards": [{"channels": [{"threshold": NaN}]}]}'):
            with self.assertRaises(C.ConfigError, msg=text):
                C.from_dict(json.loads(text))
        cfg = C.from_dict({"run": {"duration_s": 12.0, "hk_s": "2.5"}})
        self.assertEqual((cfg.run.duration_s, cfg.run.hk_s), (12, 2.5))

    def test_board_names_and_count_in_from_dict(self):
        """A3, K11: a board name that fails the name rule is refused (it reaches file paths), and so are more boards
        than a run can have (16)."""
        d = C.to_dict(C.default_config())
        for bad in ("../users", "", "a b", "x" * 40, "-b", "b/0", ".b"):
            d2 = copy.deepcopy(d)
            d2["boards"][0]["name"] = bad
            with self.assertRaises(C.ConfigError, msg=bad):
                C.from_dict(d2)
        many = copy.deepcopy(d)
        many["boards"] = [dict(copy.deepcopy(d["boards"][0]), name=f"b{k}", vme_base=0x32100000 + (k << 16))
                          for k in range(C.MAX_BOARDS + 1)]
        with self.assertRaises(C.ConfigError):
            C.from_dict(many)
        many["boards"] = many["boards"][:C.MAX_BOARDS]
        self.assertEqual(len(C.from_dict(many).boards), C.MAX_BOARDS)

    def test_board_names_that_collide(self):
        """C5, C9: names that become the same branch name in RUN_built.root, or the same file on a disk that does
        not tell upper from lower case, names like the further files of a board (b0_001), like the folders of the
        WaveDump files (b0_wavedump), and the name built."""
        cases = ((["b.0", "b_0"], 1), (["b-1", "b_1"], 1), (["B0", "b0"], 1), (["b0", "b0_001"], 1), (["Built", "b1"], 0),
                 (["b0", "built"], 1), (["b0_123", "b1"], 0), (["x_wavedump", "b1"], 0), (["b0", "B1_WaveDump"], 1))
        for names, bad in cases:
            cfg = boards_cfg(2)
            for b, n in zip(cfg.boards, names):
                b.name = n
            self.assertIn(f"boards[{bad}].name", errors(cfg), names)
        for names in (["b0", "b1"], ["v1725_1234", "v1730"], ["b_01", "b.1x"], ["built2", "b0_12"]):
            cfg = boards_cfg(2)
            for b, n in zip(cfg.boards, names):
                b.name = n
            self.assertFalse({w for w in errors(cfg) if w.endswith(".name")}, names)

    def test_switched_off_board(self):
        """C12: a board switched off takes no part in the run: its link, model, address or what it said when checked
        must not stop the run (only its name is checked)."""
        cfg = boards_cfg(2)
        off = cfg.boards[1]
        off.enabled, off.link, off.model, off.vme_base = False, "LAN", "V1751", 0x1234
        self.assertEqual(errors(cfg, facts={"b1": {"model": "V1730", "channels": 7}}), set())
        off.link, off.model, off.vme_base = "USB", "V1725", cfg.boards[0].vme_base     # the address of a board in the run
        self.assertEqual(errors(cfg), set())
        off.name = "a b"                                        # its name still counts
        self.assertIn("boards[1].name", errors(cfg))
        on = boards_cfg(2)                                       # switched on, the same problems stop the run
        on.boards[1].link = "LAN"
        self.assertIn("boards[1].link", errors(on))
        self.assertIn("boards[1].model", errors(boards_cfg(2), facts={"b1": {"model": "V1730"}}))

    def test_a_switched_off_board_inside_a_chain(self):
        """M3, as V17webDAQ has it: a board switched off between boards of the run is a warning when a chain's cables
        go through it (trigger chain, S-IN chain, clock chain); not at the end of the boards, and not without a chain."""
        def warned(cfg):
            return [p.message for p in C.check_config(cfg, check_paths=False)
                    if p.level == "warning" and p.where == "boards[1].enabled"]
        for setup, clock, start, chains in (("master", "independent", "software", "TRG-OUT → TRG-IN"),
                                            ("external", "chain", "first_trigger", "TRG-OUT → TRG-IN and CLK-OUT → CLK-IN"),
                                            ("software", "chain", "software", "CLK-OUT → CLK-IN")):
            cfg = lab_cfg(setup, clock=clock, start=start)
            cfg.boards[1].enabled = False
            got = warned(cfg)
            self.assertEqual(len(got), 1, (setup, clock))
            self.assertIn(f"The {chains} cables go through it", got[0])
        none = lab_cfg("software")                               # software triggers to each board: no cable
        none.boards[1].enabled = False
        self.assertEqual(warned(none), [])
        last = lab_cfg("master")                                 # the last board switched off: no board after it
        last.boards[2].enabled = False
        self.assertEqual([p for p in C.check_config(last, check_paths=False) if p.where == "boards[2].enabled"], [])

    def test_relative_data_folder(self):
        """R13: a relative data folder is a warning (the DAQ program runs in the run's folder, the server elsewhere)."""
        cfg = boards_cfg(1)
        cfg.run.data_dir = "data/runs"
        self.assertIn("run.data_dir", warnings(cfg))
        for whole in ("/NAS/V17webDAQ_data", "~/data"):          # the home folder is a whole path
            cfg.run.data_dir = whole
            self.assertNotIn("run.data_dir", warnings(cfg), whole)

    def test_the_couple_named_in_its_reason(self):
        """V1: the reason of a couple's self-trigger (in the log and in What this board gets) named the channels from
        the lowest one taking part: "channels 5-6" for the couple 4-5 when only channel 5 triggers, "channels 15-16" on
        a board of 16 inputs. It names the couple."""
        cfg = boards_cfg(1, "wavedump")
        for c, ch in enumerate(cfg.boards[0].channels):
            ch.trigger = "ACQUISITION_ONLY" if c % 2 else "DISABLED"     # the odd channel of every couple
        steps = [s for s in C.plan(cfg, 0) if s.call == "SetChannelSelfTrigger"]
        self.assertEqual([s.args for s in steps], [[1, 0x2 << c] for c in range(0, 16, 2)])
        self.assertEqual([s.why for s in steps], [f"CHANNEL_TRIGGER of channels {c}-{c + 1} (ACQ_ONLY)" for c in range(0, 16, 2)])

    def test_the_start_pulse_in_the_run_steps(self):
        """V2: run_steps said the master sends the start pulse after its own start and records it as its first event;
        the DAQ program sends it before (no board records it). The steps follow the program's own order."""
        from v17webdaq.daq import sim
        cfg = lab_cfg("master", clock="chain", start="first_trigger", seconds=1)
        steps = C.run_steps(cfg, 0)
        self.assertEqual(steps[-2:], ["SendSWtrigger before its own start: the start pulse for the other boards (no board "
                                      "records it)", "SWStartAcquisition: the run starts (the last of the boards)"])
        run, d, log = make_run("fix_start_pulse", cfg, "--rate 20 --seed 3")
        order, real = [], sim.SimBoard.call

        def call(board, name, *a):
            if run.phase == "arming" and name in ("SendSWtrigger", "SWStartAcquisition"):
                order.append((board.name, name))
            return real(board, name, *a)
        with signals_kept(), mock.patch.object(sim.SimBoard, "call", call):
            self.assertEqual(run.main(), 0, log.getvalue())
        self.assertEqual(order, [("b421", "SWStartAcquisition"), ("b488", "SWStartAcquisition"), ("b426", "SendSWtrigger"),
                                 ("b426", "SWStartAcquisition")])
        self.assertEqual(run.master_skip, 0)                    # the master did not record it


# ---- raw files ----
class RawFixTests(unittest.TestCase):
    def write(self, d, n=12, tail=b""):
        w = R.RawWriter(os.path.join(d, "run00001_b0"), {"board": {"name": "b0"}, "extended_ttt": True})
        for k in range(n):
            w.write(R.encode_event(k, 100 * k, [0, 1], np.full((2, 8), k, np.uint16), ettt=True))
        if tail:
            w.write(tail)
        w.close()
        return w.files[0]

    def test_zero_filled_tail(self):
        """C6: a file whose end is zeros (a crash or a full disk: the file system made the file longer than the data
        that reached it) keeps every complete event before the zeros and is truncated, not unreadable; so is a file
        whose last event runs past its end. A word that starts no event, not zero, is a broken file."""
        path = self.write(folder("fix_zero_tail"), tail=b"\0" * 4096)
        with R.RawFile(path) as f:
            self.assertEqual((len(f), f.truncated), (12, True))
            self.assertEqual(f.event(11).event_counter, 11)
        self.assertTrue(R.describe(path)["truncated"])
        for word in (0xA0000000 | 500, 0xAFFFFFFF):              # a size running past the end, or too large for any file
            path = self.write(folder("fix_cut_tail"), tail=struct.pack("<IIII", word, 0, 0, 0))
            with R.RawFile(path) as f:
                self.assertEqual((len(f), f.truncated), (12, True), hex(word))
        path = self.write(folder("fix_short_tail"), tail=b"\xA0" * 8)    # less than a header
        with R.RawFile(path) as f:
            self.assertEqual((len(f), f.truncated), (12, True))
        path = self.write(folder("fix_broken"), tail=struct.pack("<IIII", 0x12345678, 0, 0, 0))
        with R.RawFile(path) as f, self.assertRaises(R.RawFormatError) as err:
            f.index()
        self.assertIn("0x12345678 at byte", str(err.exception))

    def test_scan_raises_only_raw_format_errors(self):
        """Decision 5 (D8): a header claiming fewer than its 4 words, a buffer shorter than a header, an event whose
        samples do not divide among its channels, are RawFormatError, never struct.error (which would end the
        writer's analysis of a block)."""
        ev = R.encode_event(1, 2, [0], np.zeros((1, 4), np.uint16))
        short = struct.pack("<IIII", 0xA0000002, 0, 0, 0)
        for data in (short, ev + short, ev + struct.pack("<I", 0x0000000A) + b"\0" * 12):
            with self.assertRaises(R.RawFormatError):
                R.scan(data)
        self.assertEqual(R.scan(ev + b"\xA0\x00\x00").events, 1)          # a short tail: no event yet
        for data in (b"\xA0" * 3, ev[:-4], struct.pack("<IIII", 0xA0000007, 0x3, 0, 0) + b"\0" * 12):
            with self.assertRaises(R.RawFormatError):
                R.decode_event(data)

    def test_writer_after_close(self):
        """Decision 5 (D3): a write after close() raises instead of opening a new file part."""
        d = folder("fix_writer_closed")
        w = R.RawWriter(os.path.join(d, "run00001_b0"), {"board": {"name": "b0"}})
        w.write(R.encode_event(0, 0, [0], np.zeros((1, 2), np.uint16)))
        w.close()
        with self.assertRaises(ValueError):
            w.write(R.encode_event(1, 1, [0], np.zeros((1, 2), np.uint16)))
        self.assertEqual(sorted(os.listdir(d)), ["run00001_b0.raw"])
        w.close()                                               # closing twice is fine


class ConverterFixTests(unittest.TestCase):
    def test_a_crash_is_exit_code_2(self):
        """C10: any failure of the conversion is exit code 2 (failed); exit code 1 means "written, but it differs
        from the raw file". The WaveDump files follow the same rule."""
        from v17webdaq.core import rootconv, wavedump_out
        d = folder("fix_rootconv_crash")
        out = io.StringIO()
        for exc in (RuntimeError("boom"), MemoryError(), KeyError("x"), TypeError("y")):
            with mock.patch.object(rootconv, "convert", side_effect=exc), contextlib.redirect_stdout(out):
                self.assertEqual(rootconv.main([os.path.join(d, "x.raw"), os.path.join(d, "x.root")]), 2, repr(exc))
            with mock.patch.object(wavedump_out, "write", side_effect=exc), contextlib.redirect_stdout(out):
                self.assertEqual(wavedump_out.main([os.path.join(d, "x.raw")]), 2, repr(exc))
        self.assertIn("ERROR: the conversion failed", out.getvalue())
        self.assertIn("ERROR: the WaveDump files failed", out.getvalue())


def fake_run(d: str, boards: list, run: str = "run00009", clock: str = "chain", common: bool = True, ettt: bool = True,
             window_ns: int = 1000, file_run: str | None = None) -> str:
    """The raw files of a run: boards = [(name, [(event counter, timestamp), ...], {options})], the options
    channels (0, 1), samples 8 and max_bytes (a file part's size). Every sample of an event is its timestamp (mod
    16384: a sample has 14 bits), so the waveforms tell which event went where. Returns the first board's file.
    file_run: the run's name in the file names, when it is not the one in the headers."""
    cfg = {"run": {"clock": clock, "sync_window_ns": window_ns}}
    for k, (name, events, *more) in enumerate(boards):
        opt = dict({"channels": (0, 1), "samples": 8, "max_bytes": 2 << 30}, **(more[0] if more else {}))
        header = {"run": run, "clock": clock, "common_trigger": common, "extended_ttt": ettt, "config": cfg,
                  "board": {"name": name, "index": k, "model": "V1725", "sample_ns": 4.0, "pre_trigger": 2}}
        w = R.RawWriter(os.path.join(d, f"{file_run or run}_{name}"), header, max_bytes=opt["max_bytes"])
        for counter, ts in events:
            w.write(R.encode_event(counter, ts, list(opt["channels"]),
                                   np.full((len(opt["channels"]), opt["samples"]), ts % 16384, np.uint16), ettt=ettt))
        w.close()
    return os.path.join(d, f"{file_run or run}_{boards[0][0]}.raw")


class HeaderNameTests(unittest.TestCase):
    def test_names_from_a_header_stay_in_the_run_folder(self):
        """A11, the core side: the housekeeping file and RUN_built.root are named from the header's run and board, so a
        header naming its run "../../secret" could put a file from outside the run's folder into the ROOT file, or
        name the built file outside it. Such a name is not taken; a run named by hand (not runNNNNN) still is."""
        import uproot
        from v17webdaq.core import eventbuild, rootconv
        d = folder("fix_header_names")
        sub = os.path.join(d, "a", "b")
        os.makedirs(sub)
        with open(os.path.join(d, "secret_m_hk.csv"), "w") as f:
            f.write("time,temp_ch0\n1,42\n")
        raw = fake_run(sub, [("m", [(0, 100), (1, 200)])], run="../../secret", file_run="run00003")
        header, _ = R.read_header(raw)
        self.assertEqual(rootconv.hk_path(raw, header), "")
        out = os.path.join(sub, "run00003_m.root")
        self.assertEqual(rootconv.convert(raw, out), 2)
        with uproot.open(out) as r:
            self.assertNotIn("hk", {k.split(";")[0] for k in r.keys()})
        with self.assertRaises(R.RawFormatError):
            eventbuild.built_name(raw)
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(eventbuild.main([raw]), 2)
        self.assertIn("cannot be part of a file name", said.getvalue())
        self.assertEqual(sorted(os.listdir(d)), ["a", "secret_m_hk.csv"])
        for good in ("run00003", "run1", "my-run.2", "b_0"):
            self.assertEqual(R.name_part(good), good)
        for bad in ("../x", "a/b", "..", ".hidden", "", "run1\n", None, 3, "x" * 65):
            self.assertEqual(R.name_part(bad), "", repr(bad))


class EventBuildTests(unittest.TestCase):
    def built(self, raw, **kw):
        import uproot
        from v17webdaq.core import eventbuild
        out = os.path.join(os.path.dirname(raw), "out.root")
        s = eventbuild.build(raw, out, **kw)
        with uproot.open(out) as r:
            return s, r["events"].arrays(library="np"), json.loads(str(r["settings"]))

    def test_a_board_that_missed_a_trigger(self):
        """C2: with a common trigger, a board that missed one trigger has every later event counter one lower:
        matched by counter, all its later events would be lost; by time only the missed one is missing (and the
        counters that differ are counted)."""
        d = folder("fix_build_missed")
        rng = np.random.default_rng(5)
        ts = (1000 + np.cumsum(rng.integers(5000, 50000, 30))).tolist()
        ref = list(enumerate(ts))
        b1 = [(j, t + 2) for j, t in enumerate(t for i, t in enumerate(ts) if i != 5)]   # it lacks trigger 5
        b2 = [(i, t + 1) for i, t in enumerate(ts)]
        s, a, settings = self.built(fake_run(d, [("m", ref), ("b1", b1), ("b.2", b2)]))
        self.assertEqual(list(np.flatnonzero(~a["b1_found"])), [5])
        self.assertEqual((s["triggers"], s["complete"], s["match"]), (30, 29, "time"))
        self.assertTrue(np.array_equal(a["b1_timestamp"][a["b1_found"]], np.array(ts)[a["b1_found"]] + 2))
        self.assertEqual(set(a["b1_dt_ns"][a["b1_found"]].tolist()), {0})                 # its offset taken off
        self.assertEqual(a["b1_event_counter"][6:].tolist(), list(range(5, 29)))          # its own, one lower
        self.assertEqual((s["ids_differ"], settings["ids_differ"]), ({"m": 0, "b1": 24, "b.2": 0},) * 2)
        self.assertEqual((settings["found"]["b1"], settings["boards"][1]["offset_ns"]), (29, -16.0))
        for i in (0, 7, 29):                                    # the samples are those of the matched event
            self.assertEqual(int(a["b1_ch1"][i][0]), (ts[i] + 2) % 16384)
            self.assertEqual(int(a["b_2_ch0"][i][0]), (ts[i] + 1) % 16384)
        self.assertFalse(a["b1_ch0"][5].any())                  # zeros where the board lacks the trigger

    def test_coincidences_of_boards_on_one_clock(self):
        """C2: boards on the clock chain that trigger by themselves see mostly the same hits: an event is matched by
        its time within the window, the others' own events stay out."""
        d = folder("fix_build_self")
        rng = np.random.default_rng(6)
        hits = 5000 + np.cumsum(rng.integers(20000, 400000, 200))
        on_m, on_b = rng.random(200) < 0.9, rng.random(200) < 0.9
        ref = list(enumerate(hits[on_m].tolist()))
        b1 = list(enumerate((hits[on_b] + 3).tolist()))
        s, a, settings = self.built(fake_run(d, [("m", ref), ("b1", b1)], common=False))
        want = on_b[on_m]                                       # for each reference event: did b1 see that hit
        self.assertTrue(np.array_equal(a["b1_found"], want))
        self.assertTrue(np.array_equal(a["b1_timestamp"][want], hits[on_m & on_b] + 3))
        self.assertEqual(set(a["b1_dt_ns"][want].tolist()), {0})

    def test_a_periodic_trigger(self):
        """V3: with a periodic trigger (a pulser) the times between triggers agree at every shift; the first mapping
        took the first shift tried (-8) and paired every event with the one 8 triggers earlier, and, the counters
        differing by a constant, ids_differ said 0. On a tie the smallest shift wins."""
        d = folder("fix_build_periodic")
        ts = [1000 + 125000 * i for i in range(100)]            # 1 ms apart
        s, a, settings = self.built(fake_run(d, [("m", list(enumerate(ts))), ("b1", [(i, t + 3) for i, t in enumerate(ts)])]))
        self.assertTrue(a["b1_found"].all())
        self.assertTrue(np.array_equal(a["b1_event_counter"], a["event_counter"]))
        self.assertEqual(settings["boards"][1]["start_shift"], 0)
        self.assertAlmostEqual(settings["boards"][1]["offset_ns"], -24.0, places=3)
        # a board that has one trigger more at the start (a start pulse) still gets its shift
        d = folder("fix_build_periodic_shift")
        b1 = [(0, 500)] + [(i + 1, t + 3) for i, t in enumerate(ts)]
        s, a, settings = self.built(fake_run(d, [("m", list(enumerate(ts))), ("b1", b1)]))
        self.assertTrue(a["b1_found"].all())
        self.assertTrue(np.array_equal(a["b1_event_counter"], a["event_counter"] + 1))

    def test_parts_without_the_extended_time_tag(self):
        """V4: without the extended time tag each part of a board's data begins with its 31-bit time tag unwrapped;
        the building added one wrap (17.2 s) per part, so after a part holding more than one wrap every later part was
        that much off and its events were not found. Each part now goes on from the wraps of the part before."""
        from v17webdaq.core import eventbuild
        d = folder("fix_build_parts")
        rng = np.random.default_rng(3)
        ts = (5 + np.cumsum(rng.integers(1 << 28, 3 << 28, 40))).tolist()     # about 4 events per wrap (2**31)
        raw = fake_run(d, [("m", list(enumerate(ts)), {"channels": (0,), "max_bytes": 10 * 32}),
                           ("b1", [(i, t + 1) for i, t in enumerate(ts)], {"channels": (0,), "max_bytes": 7 * 32})],
                       ettt=False)
        run, entries = eventbuild.run_files(raw)
        self.assertEqual([len(e["paths"]) for e in entries], [4, 6])           # parts of 10 and of 7 events
        for e, off in zip(entries, (0, 1)):
            be = eventbuild.BoardEvents(e)
            try:
                self.assertEqual(be.ts.tolist(), [t + off for t in ts], e["name"])
            finally:
                be.close()
        s, a, settings = self.built(raw)
        self.assertTrue(a["b1_found"].all())
        self.assertTrue(np.array_equal(a["b1_event_counter"], a["event_counter"]))
        self.assertEqual(a["timestamp"].tolist(), ts)

    def test_independent_boards_are_not_built(self):
        """Decision 2: boards each triggering by itself on its own clock have no common time: the building is refused
        with exit code 3 (the converter: skipped), and no file is written. A common trigger on independent clocks is
        built (offset and rate per board), and so is one board alone."""
        from v17webdaq.core import eventbuild
        d = folder("fix_build_independent")
        raw = fake_run(d, [("m", [(0, 100)]), ("b1", [(0, 100)])], clock="independent", common=False)
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(eventbuild.main([raw]), 3)
        self.assertIn("skipped: run run00009: its boards did not share their triggers (each triggered by itself) and ran "
                      "on their own clocks", said.getvalue())
        self.assertFalse(os.path.exists(os.path.join(d, "run00009_built.root")))
        raw = fake_run(folder("fix_build_common"), [("m", [(0, 100), (1, 9000)]), ("b1", [(0, 50), (1, 8951)])],
                       clock="independent", common=True)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(eventbuild.main([raw]), 0)
            self.assertEqual(eventbuild.main([fake_run(folder("fix_build_one"), [("m", [(0, 100)])], clock="independent",
                                                       common=False)]), 0)

    def test_batches_by_bytes(self):
        """C3: the batches of entries are sized by bytes, not a number of events (500 events of 16 channels of
        655 360 samples are 10 GB per board)."""
        from uproot.writing.writable import WritableTree
        from v17webdaq.core import eventbuild
        d = folder("fix_build_batches")
        ts = [1000 + 10000 * i + 37 * i * i for i in range(40)]
        opt = {"channels": (0, 1, 2, 3), "samples": 1024}
        raw = fake_run(d, [("m", list(enumerate(ts)), opt), ("b1", list(enumerate(ts)), opt)])
        per_entry = 2 * (2 * 4 * 1024 + 64)
        sizes, real = [], WritableTree.extend

        def extend(tree, data, **kw):
            sizes.append(sum(v.nbytes for k, v in data.items() if "_ch" in k))
            return real(tree, data, **kw)
        with mock.patch.object(eventbuild, "BATCH_BYTES", 5 * per_entry), mock.patch.object(WritableTree, "extend", extend):
            s, a, _ = self.built(raw)
        self.assertEqual((s["triggers"], s["complete"], len(a["m_ch0"])), (40, 40, 40))
        self.assertEqual(len(sizes), 8)
        self.assertLessEqual(max(sizes), 5 * per_entry)
        self.assertEqual(int(a["b1_ch3"][39][1023]), ts[39] % 16384)


class RunningDaqTests(unittest.TestCase):
    def test_only_real_daq_runs_count(self):
        """R4: only a process that is a DAQ run on the real boards counts (PYTHON -m v17webdaq.daq run ...): not a
        simulated run, the wrapper, a shell, an editor or a grep whose line contains the text."""
        from v17webdaq.core.system import is_daq_run, running_daq
        py = "/opt/V17webDAQ/V17_ENV/bin/python"
        self.assertTrue(is_daq_run([py, "-m", "v17webdaq.daq", "run", "/runs/x"]))
        self.assertTrue(is_daq_run(["/usr/bin/python3.11", "-m", "v17webdaq.daq", "run", "/runs/x"]))
        for argv in ([py, "-m", "v17webdaq.daq", "run", "/runs/x", "--simulate", "--rate 20"],
                     [py, "-m", "v17webdaq.daq", "run", "/runs/x", "--simulate=--rate 20"],
                     [py, "-m", "v17webdaq.web.wrapper", "--pid-file", "p", "--", py, "-m", "v17webdaq.daq", "run", "x"],
                     ["grep", "v17webdaq.daq run"], ["vim", "notes about v17webdaq.daq run"],
                     ["bash", "-c", f"{py} -m v17webdaq.daq run x"], [py, "-m", "v17webdaq.daq", "check", "c.json"],
                     ["tail", "-m", "v17webdaq.daq", "run"], [py]):
            self.assertFalse(is_daq_run(argv), argv)
        # a process whose command line contains the text, but is no DAQ run
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "v17webdaq.daq run"])
        try:
            for _ in range(50):                 # until its command line is in /proc
                try:
                    with open(f"/proc/{p.pid}/cmdline", "rb") as f:
                        if b"v17webdaq.daq run" in f.read():
                            break
                except OSError:
                    pass
                time.sleep(0.02)
            self.assertNotIn(p.pid, [pid for pid, _ in running_daq()])
        finally:
            p.kill()
            p.wait()


# ---- the DAQ program ----
def make_run(name: str, cfg: C.DaqConfig, options: str = "--rate 40 --seed 5"):
    """A run of the DAQ program in this process (engine.Run) with simulated boards, in a folder of its own: (run,
    folder, its log)."""
    from v17webdaq.daq import engine
    assert options is not None, "the tests never drive real boards"
    d = folder(name)
    cfg.run.data_dir = os.path.join(d, "raw")
    os.makedirs(cfg.run.data_dir)
    C.save_config(cfg, os.path.join(d, "config.json"), run_name="run00007")
    log = io.StringIO()
    return engine.Run(d, options, out=log), d, log


@contextlib.contextmanager
def signals_kept():
    """Run.main installs its own signal handlers: the test runner's are back after it."""
    old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        yield
    finally:
        for s, h in old.items():
            signal.signal(s, h)


def start_writers(run):
    for br in run.boards:
        br.thread = threading.Thread(target=run.writer, args=(br,), name=f"write-{br.name}", daemon=True)
        br.thread.start()
    run.reading_started = True


class FakeBoard:
    """A board for the engine without the simulator: it takes every call and register write, reads 0 from every
    register, and sends the blocks given, then nothing (or, chatty, an event at every read whatever it is told: a
    board whose stop never came)."""

    def __init__(self, reads=(), chatty=False):
        self.reads, self.chatty = list(reads), chatty
        self.calls, self.closed = [], False
        self.event = R.encode_event(1, 100, [0], np.zeros((1, 4), np.uint16), ettt=True)

    def call(self, name, *args):
        self.calls.append(name)

    def get(self, name, *args):
        return 0

    def read_register(self, addr):
        return 0

    def write_register(self, addr, value):
        pass

    def temperature(self, channel):
        return 40

    def read_data(self):
        if self.reads:
            return self.reads.pop(0)
        return self.event if self.chatty else b""

    def close(self):
        self.closed = True


class SendStepTests(unittest.TestCase):
    def test_optional_and_required_steps(self):
        """C1, as V17webDAQ has it (no alternatives): a refused optional step (the 48-bit time tag) is a warning and
        the board goes on without it; any other refusal ends the board's configuration, with the call in the error."""
        from v17webdaq.daq.boards import BoardError, send_step

        class Refusing:
            def __init__(self):
                self.regs, self.calls = {0x811C: 0x1}, []

            def read_register(self, addr):
                return self.regs.get(addr, 0)

            def write_register(self, addr, value):
                if addr == 0x811C and value & 0x00400000:
                    raise BoardError("write register 0x811C: CommError (-1)")
                self.regs[addr] = value

            def call(self, name, *args):
                if name == "SetPostTriggerSize":
                    raise BoardError("CAEN_DGTZ_SetPostTriggerSize: InvalidParam (-3)")
                self.calls.append(name)
        steps = C.plan(boards_cfg(1), 0)
        b, took, said = Refusing(), [], []
        ettt = next(s for s in steps if s.optional)
        send_step(b, ettt, took.append, said.append)
        self.assertEqual((took, b.regs[0x811C]), ([], 0x1))
        self.assertEqual(said, ["the board refused WriteRegister(0x811C, 0x00400000, mask 0x00600000) (write register "
                                "0x811C: CommError (-1)); it goes on without it"])
        with self.assertRaises(BoardError) as err:
            send_step(b, next(s for s in steps if s.call == "SetPostTriggerSize"), took.append, said.append)
        self.assertEqual(str(err.exception), "the board refused SetPostTriggerSize(50): CAEN_DGTZ_SetPostTriggerSize: "
                                             "InvalidParam (-3)")
        rl = next(s for s in steps if s.call == "SetRecordLength")
        send_step(b, rl, took.append)
        self.assertEqual((took, b.calls, len(said)), ([rl], ["SetRecordLength"], 1))


class HousekeepingRuleTests(unittest.TestCase):
    def test_a_transient_error_keeps_the_column(self):
        """D15: a channel's temperature is dropped only when its first reading fails; one failing reading later is a
        gap in that reading, and the channel is asked again next time. A register that cannot be read is left out."""
        from v17webdaq.daq.boards import BoardError, housekeeping

        class Flaky:
            def __init__(self):
                self.fail = set()

            def temperature(self, c):
                if c in self.fail:
                    raise BoardError(f"temperature of channel {c}: CommError (-1)")
                return 40 + c

            def read_register(self, addr):
                if addr in self.fail:
                    raise BoardError(f"read register 0x{addr:04X}: CommError (-1)")
                return {0x8104: 0x184, 0x8178: 0, 0x812C: 3}.get(addr, 0)
        b, state = Flaky(), {}

        def temps():
            v = housekeeping(b, [0, 1, 2, 3], state)
            return {k: x for k, x in v.items() if k.startswith("temp")}
        b.fail = {2}                                            # its first reading fails: it has none
        self.assertEqual(temps(), {"temp_ch0": 40, "temp_ch1": 41, "temp_ch3": 43, "temp_max": 43})
        b.fail = {0}                                            # read once before: only this reading misses it
        self.assertEqual(temps(), {"temp_ch1": 41, "temp_ch3": 43, "temp_max": 43})
        b.fail = set()
        self.assertEqual(temps(), {"temp_ch0": 40, "temp_ch1": 41, "temp_ch3": 43, "temp_max": 43})     # 2: not asked
        b.fail = {0x8178}
        v = housekeeping(b, [0], state)
        self.assertEqual((v["events_stored"], v["running"], v["pll_ok"], v["board_ready"], "failure" in v),
                         (3, 1, 1, 1, False))


class DaqCommandFixTests(unittest.TestCase):
    def test_bad_simulator_options_and_registers_folder(self):
        """D16: check and reg answer bad simulator options with a JSON line (not a traceback); a --registers folder
        that cannot be made is a warning of each board, and every board is still checked."""
        d = folder("fix_commands")
        path = os.path.join(d, "c.json")
        C.save_config(C.lab_setup(), path)
        code, res, text = daq("check", path, "--simulate", "--nonsense 3")
        self.assertEqual((code, len(res)), (1, 1), text)
        self.assertIn("simulator", res[0]["error"])
        self.assertNotIn("Traceback", text)
        code, res, text = daq("reg", path, "--board", "b426", "--read", "8104", "--simulate", "--rate x")
        self.assertEqual((code, res[0]["ok"]), (1, False), text)
        self.assertIn("simulator", res[0]["error"])
        blocker = os.path.join(d, "a_file")
        with open(blocker, "w") as f:
            f.write("not a folder")
        code, res, text = daq("check", path, "--simulate", "--rate 5", "--registers", os.path.join(blocker, "regs"))
        self.assertEqual((code, [r["name"] for r in res], [r["ok"] for r in res]), (0, ["b426", "b488", "b421"], [True] * 3),
                         text)
        self.assertTrue(all("cannot save its registers" in r["warnings"][0] for r in res))

    def test_reg_reads_only_the_boards_registers(self):
        """V5: reg --read took any number: an address past 16 bits reaches past the board's 64 kB on the VME bus (the
        next board's, at its base address + 0x10000), one not a multiple of 4 is no register. Like --write, it is
        refused."""
        d = folder("fix_reg_read")
        path = os.path.join(d, "c.json")
        C.save_config(C.lab_setup(), path)
        for addr in ("12345", "10000", "8106", "-4"):
            code, res, text = daq("reg", path, "--board", "b488", "--simulate", "", "--read", addr)
            self.assertEqual((code, res[0]["ok"]), (1, False), (addr, text))
            self.assertIn("an address of 16 bits (a multiple of 4)", res[0]["error"])
        code, res, text = daq("reg", path, "--board", "b488", "--simulate", "", "--read", "FFFC")
        self.assertEqual((code, res[0]["ok"], res[0]["address"]), (0, True, 0xFFFC), text)


class SyncFixTests(unittest.TestCase):
    def test_a_board_far_behind(self):
        """D10: the counters of a board more than LAG_IDS behind were counted missing on it, and counted again when
        they came: now they are taken off its count (late) and not compared."""
        from v17webdaq.daq import sync
        with mock.patch.object(sync, "LAG_IDS", 500):
            s = sync.SyncCheck(["m", "a"], 1000, same_clock=True)
            ids = np.arange(1000, dtype=np.int64)
            s.add(0, ids, ids * 1000)
            s.add(1, ids[:100], ids[:100] * 1000)
            s.process()                                         # a is 900 behind: up to 499 settled, 400 missing on a
            self.assertEqual(s.missing, [0, 400])
            s.add(1, ids[100:], ids[100:] * 1000)               # they come after all
            s.process(final=True)
        v = s.view()
        self.assertEqual(v["missing"], {"m": 0, "a": 0})
        self.assertEqual((v["checked"], v["built"], v["out_of_sync"], v["late"]), (1000, 600, 0, {"m": 0, "a": 400}))
        self.assertIn("late (not compared, the board was far behind): a 400", s.summary())


class EngineFixTests(unittest.TestCase):
    """The DAQ program's run (engine.Run): in this process with simulated or fake boards, or as the server starts
    it."""

    def test_which_runs_have_a_sync_check(self):
        """Decision 3 (M2), as V17webDAQ has it: the sync check needs one trigger for all boards; with independent
        clocks it compares the times between triggers instead of the timestamps. The page says why there is none."""
        for cfg, why, same in ((small(C.lab_setup()), "each board triggers by itself", None),
                               (lab_cfg("master"), "", False), (lab_cfg("master", clock="chain"), "", True)):
            run, d, _ = make_run("fix_sync_check", cfg)
            self.assertEqual((run.sync_why, run.common, run.same_clock), (why, why == "", bool(same)))
            run.status(force=True)
            if why:
                self.assertEqual(status_of(d)["matching"], {"applies": False, "why": why})
        one = small(C.lab_setup())
        one.boards = one.boards[:1]
        self.assertEqual(make_run("fix_sync_one", one)[0].sync_why, "one board")

    def test_a_board_without_the_48_bit_time_tag(self):
        """V6: a board that refuses or ignores the 48-bit time tag (0x811C bits 22-21) sends 31-bit time tags. The DAQ
        reads 0x811C back after configuring: that board's file header, live views and status say extended_ttt false
        (before, every file said true, so its timestamps were read with the wrong layout), and the run goes on."""
        from v17webdaq.daq import sim
        cfg = lab_cfg("master", clock="chain", start="first_trigger", seconds=3)
        run, d, log = make_run("fix_ettt_refused", cfg)
        write = sim.SimBoard.write_register

        def ignores_ettt(board, addr, value):
            if addr == C.REG_FRONT_PANEL and board.name == "b488":
                value &= ~C.ETTT_MASK
            return write(board, addr, value)
        with signals_kept(), mock.patch.object(sim.SimBoard, "write_register", ignores_ettt):
            code = run.main()
        self.assertEqual(code, 0, log.getvalue()[-2000:])
        self.assertIn("b488: it did not keep the 48-bit time tag", log.getvalue())
        self.assertEqual([(b["name"], b["extended_ttt"]) for b in status_of(d)["boards"]],
                         [("b426", True), ("b488", False), ("b421", True)])
        for name, ettt in (("b426", True), ("b488", False), ("b421", True)):
            f = R.RawFile(os.path.join(d, "raw", f"run00007_{name}.raw"))
            ts = f.headers()["timestamp"]
            self.assertEqual(f.ettt, ettt, name)
            self.assertTrue(len(ts) > 5 and (np.diff(ts.astype(np.int64)) > 0).all(), name)
        sync = status_of(d)["matching"]
        self.assertEqual((sync["applies"], sync["out_of_sync"]), (True, 0))

    def test_a_disk_error_at_the_flush_ends_the_run(self):
        """D2: an error at the writer's flush (ENOSPC, EIO) must not end its thread silently with the run going on:
        the board fails and the run stops."""
        run, d, log = make_run("fix_flush_error", lab_cfg(seconds=8), "--rate 0")

        def flush(writer):
            raise OSError(28, "No space left on device")
        t0 = time.monotonic()
        with signals_kept(), mock.patch.object(R.RawWriter, "flush", flush):
            code = run.main()
        self.assertEqual((code, run.stop_reason), (1, "a board failed"))
        self.assertIn("cannot write the data: [Errno 28] No space left on device", log.getvalue())
        self.assertLess(time.monotonic() - t0, 6)
        self.assertTrue(all(b.done for b in run.boards))

    def test_an_unexpected_writer_error(self):
        """D2: any exception of a board's writer thread ends the board with an error, and the writer is done."""
        run, d, log = make_run("fix_writer_error", lab_cfg())
        br = run.boards[0]
        br.queue.put(42)                                        # not (block, time): the writer cannot take it
        run.writer(br)
        self.assertEqual((br.state, br.ended, br.done), ("error", "error", True))
        self.assertIn("b426: its data writer failed: TypeError(", log.getvalue())

    def test_the_file_first_then_the_analysis(self):
        """D8, decision 5: a block the analysis does not understand is written to the file first; a warning once, and
        the writer goes on with the next block."""
        run, d, log = make_run("fix_write_first", lab_cfg())
        br = run.boards[0]
        bad = struct.pack("<IIII", 0x12345678, 0, 0, 0)          # not the first word of an event
        short = struct.pack("<IIII", 0xA0000002, 0, 0, 0)        # an event of 2 words
        good = R.encode_event(3, 500, [0, 1], np.full((2, 4), 7, np.uint16), ettt=True)
        br.writer = R.RawWriter(os.path.join(d, "raw", "run00007_b426"), {"board": {"name": "b426"}})
        for block in (bad, short, good, None):
            br.queue.put(None if block is None else (block, time.monotonic()))
        run.writer(br)
        br.writer.close()
        self.assertEqual((br.events, br.blocks, br.bytes, br.done, br.last_counter), (1, 3, 64, True, 3))
        self.assertEqual(log.getvalue().count("data that are not events of the waveform recording firmware"), 1)
        header, start = R.read_header(br.writer.files[0])
        with open(br.writer.files[0], "rb") as f:
            self.assertEqual(f.read()[start:], bad + short + good)

    def test_an_error_in_the_run_still_stops_the_boards(self):
        """D3: an exception while the data are taken must not skip the stop: the boards are stopped and read to their
        end before they are closed, and the run says it failed."""
        run, d, log = make_run("fix_internal_error", lab_cfg(seconds=6), "--rate 0")
        calls = []

        def boom():
            calls.append(1)
            if len(calls) > 15:
                raise RuntimeError("boom")
        with signals_kept(), mock.patch.object(run, "poll_control", boom):
            code = run.main()
        self.assertEqual(code, 1)
        self.assertIn("internal error: RuntimeError('boom')", log.getvalue())
        self.assertEqual([(b.ended, b.done, b.state) for b in run.boards], [("drained", True, "stopped")] * 3)
        self.assertEqual(status_of(d)["phase"], "failed")

    def test_a_housekeeping_file_that_cannot_be_written(self):
        """D3: a disk or NAS error on the housekeeping file is a warning, once; the housekeeping file stops, the run
        goes on."""
        run, d, log = make_run("fix_hk_error", lab_cfg())
        br = run.boards[0]

        class Broken:
            def write(self, text):
                raise OSError(5, "Input/output error")

            def flush(self):
                pass

            def close(self):
                pass
        br.hk_out, br.hk_cols, br.hk_file = Broken(), [], "/somewhere/run00007_b426_hk.csv"
        run.write_hk(br, 1.0, {}, {})
        run.write_hk(br, 2.0, {}, {})
        self.assertIs(br.hk_out, False)
        self.assertEqual(len([w for w in run.warnings if "cannot write its housekeeping file" in w]), 1)

    def test_a_board_that_keeps_sending_after_the_stop(self):
        """D4: a board that keeps sending after the stop must not make the stop wait forever: after STOP_LIMIT_S its
        reading ends (time-out, a warning: the end of its data is missing). A second Stop means: do not wait."""
        from v17webdaq.daq import engine
        for kill in (False, True):
            run, d, log = make_run("fix_keeps_sending", lab_cfg())
            for br in run.boards:
                br.board = FakeBoard(chatty=True)
            start_writers(run)
            run.kill_requested = kill                           # (with a second Stop the limit is not shortened here)
            with mock.patch.object(engine, "STOP_LIMIT_S", engine.STOP_LIMIT_S if kill else 1.0):
                stopper = threading.Thread(target=run.stop_all, daemon=True)
                t0 = time.monotonic()
                stopper.start()
                stopper.join(10)
                self.assertFalse(stopper.is_alive(), "the stop waits forever")
            self.assertLess(time.monotonic() - t0, 3 if kill else 5)
            if not kill:
                self.assertGreaterEqual(time.monotonic() - t0, 1.0)
            for br in run.boards:
                self.assertEqual((br.ended, br.done, br.board.calls.count("SWStopAcquisition")), ("time-out", True, 1))
            said = [w for w in run.warnings if "the end of its data is missing" in w]
            self.assertEqual(len(said), 3)
            self.assertEqual(all("(a second Stop)" in w for w in said), kill)
            run.close_all()                                     # (its housekeeping files)

    def test_a_failed_board_stops_the_run(self):
        """D5: the main loop also stops for a board that ended with an error (its state could be overwritten)."""
        run, d, log = make_run("fix_failed_board", lab_cfg(seconds=4))
        for br in run.boards:
            br.board, br.state = FakeBoard(), "running"
        run.boards[1].ended = "error"
        run.t_start, run.mono_start = time.time(), time.monotonic()
        t0 = time.monotonic()
        run.take_data()
        self.assertEqual(run.stop_reason, "a board failed")
        self.assertLess(time.monotonic() - t0, 2)

    def test_a_board_that_refuses_its_start(self):
        """D5, as V17webDAQ has it: a board that refuses SWStartAcquisition ends the run before it starts; the boards
        started before it (the last of the chain first) are stopped and read to their end."""
        cfg = lab_cfg(seconds=5)
        for b in cfg.boards:
            for ch in b.channels:
                ch.baseline = "offset"                          # no BASELINE_LEVEL: the start is the first one
        code, log, status, d = run_daq("fix_refused_start", cfg, "--rate 0 --fail call:b426:SWStartAcquisition")
        self.assertEqual((code, status["stop_reason"]), (1, "a board could not start"))
        self.assertIn("ERROR: b426: CAEN_DGTZ_SWStartAcquisition: GenericError (-2) (simulated refusal)", log)
        self.assertEqual([b["ended"] for b in status["boards"]], ["error", "drained", "drained"])
        self.assertIn("b421: started", log)
        self.assertNotIn("run started", log)

    def test_the_end_of_the_s_in_gate_ends_the_run(self):
        """D6, D11: boards that run while their S-IN is high stop with the gate: the end of the run, not an error."""
        cfg = lab_cfg("external", clock="chain", start="sin_fanout", cabling="fanout", seconds=20)
        code, log, status, d = run_daq("fix_sin_end", cfg, "--rate 40 --seed 3 --sin 0.3:1.3")
        self.assertEqual(code, 0, log)
        self.assertEqual(status["stop_reason"], "the start signal of the first board ended (its run stopped)")
        self.assertEqual([b["ended"] for b in status["boards"]], ["drained"] * 3)
        self.assertGreater(status["boards"][0]["events"], 10)
        self.assertLess(status["t"], 5)

    def test_a_stop_before_the_hardware_start(self):
        """D11: Stop before the start signal came: a normal stop; each board says it sent nothing and asks whether it
        started (its S-IN)."""
        cfg = lab_cfg("external", clock="chain", start="sin_fanout", cabling="fanout", seconds=30)
        code, log, status, d = run_daq("fix_no_hw_start", cfg, "--rate 40 --sin 100", stop_after=1.0)
        self.assertEqual(code, 0, log)
        self.assertEqual(status["stop_reason"], "Stop (SIGTERM)")
        self.assertIn("the run starts on the first board's start signal (S-IN): waiting for it", log)
        self.assertEqual(log.count("sent no event in this run: did anything trigger it, and did it start (its first TRG-IN "
                                   "pulse, its S-IN)?"), 3)
        self.assertEqual([b["events"] for b in status["boards"]], [0, 0, 0])

    def test_a_second_stop_before_the_stop(self):
        """D7: a second SIGTERM before the stop began counts as one Stop; only during the stop does it mean "do not
        wait" (the test of D4 shows what it does then)."""
        run, d, log = make_run("fix_double_stop", lab_cfg())
        run.on_signal(signal.SIGTERM, None)
        run.on_signal(signal.SIGTERM, None)
        self.assertEqual((run.stop_requested, run.kill_requested), ("SIGTERM", False))
        run.stopping_since = time.monotonic()                   # the stop is going on
        run.on_signal(signal.SIGINT, None)
        self.assertEqual((run.stop_requested, run.kill_requested), ("SIGTERM", True))

    def test_sighup_is_a_stop(self):
        """D17: SIGHUP (the wrapper passes it on) is a Stop like SIGTERM."""
        p, d = start_daq("fix_sighup", small(C.lab_setup(), seconds=30), "--rate 0 --seed 4")
        try:
            self.assertTrue(wait_for_phase(d, p))
            time.sleep(0.5)
            p.send_signal(signal.SIGHUP)
            out = finish(p)
        finally:
            stop(p)
        self.assertEqual(p.returncode, 0, out)
        st = status_of(d)
        self.assertEqual((st["phase"], st["stop_reason"]), ("finished", "Stop (SIGHUP)"))

    def test_close_all_goes_on_after_a_failure(self):
        """D9: one error in close_all() (the last write of a data file) must not leave the boards after it running
        and open."""
        run, d, log = make_run("fix_close_all", lab_cfg())
        for br in run.boards:
            br.board = FakeBoard()

        class BadFile:
            def close(self):
                raise OSError(5, "Input/output error")
        run.boards[0].writer, run.boards[0].hk_out = BadFile(), BadFile()
        run.close_all()
        self.assertEqual([(b.board.closed, b.board.calls) for b in run.boards], [(True, ["SWStopAcquisition"])] * 3)
        self.assertIn("b426: cannot close its data file", log.getvalue())
        self.assertIn("b426: cannot close its housekeeping file", log.getvalue())
        self.assertEqual(run.boards[0].ended, "error")         # its last data may be lost: the run failed

    def test_the_end_of_the_run_is_always_written(self):
        """D9: an exception in close_all() must not skip the summary and the final phase (status.json said
        "stopping" for good)."""
        from v17webdaq.daq import engine
        run, d, log = make_run("fix_final_phase", lab_cfg(seconds=1))
        with signals_kept(), mock.patch.object(engine.Run, "close_all", side_effect=RuntimeError("boom")):
            code = run.main()
        engine.Run.close_all(run)                               # (the files and boards the failed one left open)
        self.assertEqual(code, 1)
        self.assertIn("run run00007 FAILED", log.getvalue())
        self.assertEqual(status_of(d)["phase"], "failed")

    def test_live_files_and_kept_events_are_capped(self):
        """D12: a live file holds at most LIVE_MAX_BYTES (the first samples of every channel), the combined view
        keeps no event above it and only the newest PICK_KEEP events of a board."""
        from v17webdaq.daq import engine
        run, d, log = make_run("fix_caps", lab_cfg())
        br = run.boards[0]
        os.makedirs(run.live_dir, exist_ok=True)
        waves = (np.arange(16 * 1024, dtype=np.uint16) % 997).reshape(16, 1024)
        big = R.encode_event(5, 7000, list(range(16)), waves, ettt=True)         # 32 kB
        with mock.patch.object(engine, "LIVE_MAX_BYTES", 8 << 10):
            run.write_live(br, big, 0, True)
            run.write_live(br, big, 0, True)
            with open(os.path.join(run.live_dir, "b426.evt"), "rb") as f:
                data = f.read()
            run.analyse(br, big, time.monotonic())
        self.assertLessEqual(len(data), 8 << 10)
        ev = R.decode_event(data, 0, True)
        self.assertEqual((ev.event_counter, ev.timestamp, ev.channels), (5, 7000, list(range(16))))
        self.assertTrue(np.array_equal(ev.waveforms, waves[:, :ev.samples]))
        self.assertGreater(ev.samples, 200)
        self.assertEqual(log.getvalue().count("the live view shows their first samples"), 1)
        self.assertEqual(len(br.picks), 0)
        stream = b"".join(R.encode_event(k, 100 * k, [0], np.zeros((1, 4), np.uint16), ettt=True) for k in range(100))
        run.analyse(br, stream, time.monotonic())
        self.assertEqual([p[0] for p in br.picks], list(range(100 - engine.PICK_KEEP, 100)))

    def test_the_combined_set(self):
        """D13, as V17webDAQ has it: with one trigger for all, the combined live set is the newest trigger every
        board has, by event counter, the master's start pulse left out (not each board's newest event)."""
        run, d, log = make_run("fix_combined", lab_cfg("master", clock="chain", start="first_trigger"))
        os.makedirs(run.live_dir, exist_ok=True)
        run.master_skip = 1                                     # the master's first event: the start pulse

        def feed(br, counters):
            stream = b"".join(R.encode_event(c, 1000 + c, [0], np.full((1, 4), c, np.uint16), ettt=True) for c in counters)
            run.analyse(br, stream, time.monotonic())
        feed(run.boards[0], range(6))
        feed(run.boards[1], range(4))
        feed(run.boards[2], range(5))
        run.write_set()
        with open(os.path.join(run.live_dir, "combined.set"), "rb") as f:
            info, events = R.unpack_set(f.read())
        self.assertEqual({n: e.event_counter for n, e in events.items()}, {"b426": 4, "b488": 3, "b421": 3})
        self.assertEqual(([b["trigger_id"] for b in info["boards"]], info["matched_by"]), ([3, 3, 3], "event counter"))

    def test_a_stop_before_the_boards_start(self):
        """D14: a SIGTERM while the boards are connected or configured ends the run without starting them."""
        from v17webdaq.daq import engine
        run, d, log = make_run("fix_stop_early", lab_cfg())
        real = engine.Run.check_board

        def check(self, br):
            self.stop_requested = "SIGTERM"                     # Stop while the first board is being connected
            return real(self, br)
        with signals_kept(), mock.patch.object(engine.Run, "check_board", check):
            code = run.main()
        text = log.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("Stop (SIGTERM) before the boards were started: the run ends without data", text)
        self.assertNotIn("armed", text)
        self.assertNotIn("run started", text)
        self.assertEqual(status_of(d)["stop_reason"], "Stop (SIGTERM) before the start")
        self.assertEqual(os.listdir(os.path.join(d, "raw")), [])

    def test_an_overheated_board_stops_the_run(self):
        """A board whose ADCs reach 70 °C switches its channels off (0x8104 bit 19): a warning at the run's limit
        (65 °C), then the error, and the run stops; every board is read to its end. (The simulated board starts at
        69 °C here: it heats up while it runs.)"""
        from v17webdaq.daq import sim
        run, d, log = make_run("fix_hot", lab_cfg(seconds=20), "--rate 0 --fail hot:b488")
        real = sim.SimBoard.reset

        def reset(board):
            real(board)
            if "hot" in board.fails:
                board.temp = 69.0
        t0 = time.monotonic()
        with signals_kept(), mock.patch.object(sim.SimBoard, "reset", reset):
            code = run.main()
        text = log.getvalue()
        self.assertEqual((code, run.stop_reason), (1, "a board switched its channels off (over temperature)"), text)
        self.assertIn("WARNING: b488: an ADC at ", text)
        self.assertIn("at or above the warning of 65 °C", text)
        self.assertIn("ERROR: b488: its channels are switched off (over temperature, 70 °C: 0x8104 bit 19); the board "
                      "stopped", text)
        self.assertIn("WARNING: b488: board failure status 0x20 (temperature failure)", text)
        self.assertEqual([b.ended for b in run.boards], ["drained"] * 3)
        self.assertLess(time.monotonic() - t0, 10)

    def test_status_files_are_strict_json(self):
        """The DAQ program wrote NaN into status.json (a reading a board could not make). JSON has no NaN, and a
        strict reader (the browser's JSON.parse) refuses the whole file for one: such numbers are written as null."""
        from v17webdaq.daq import engine
        path = os.path.join(folder("fix_status_nan"), "status.json")
        engine.write_json(path, {"boards": [{"temp": float("nan"), "rate": np.float64("inf"), "n": 3,
                                             "dt": (1.5, -float("inf")), "name": "b0"}]})

        def refuse(name):
            raise ValueError(f"{name} in status.json")
        with open(path, encoding="utf-8") as f:
            data = json.loads(f.read(), parse_constant=refuse)
        self.assertEqual(data, {"boards": [{"temp": None, "rate": None, "n": 3, "dt": [1.5, None], "name": "b0"}]})


# ---- the PLL lock after the clock sync (dbar, 2026-12-01: a false "PLL not locked" on the master) ----
class PllLockTests(unittest.TestCase):
    @staticmethod
    def chain(seconds: float = 2):
        """b426 (master, its own clock) -> b488 (CLK-IN), the report's chain."""
        cfg = lab_cfg("master", clock="chain", start="first_trigger", seconds=seconds)
        cfg.boards[2].enabled = False
        return cfg

    def test_wait_pll_reads_until_the_latched_flag_clears(self):
        """V9: 0x8104 bit 7 is latched (UM5118: 0 after an unlock until a read; 0xEF04 restores it). wait_pll reads,
        waits, reads (WaveDump's sequence) until bit 7 holds or the time is up, and gives the last values."""
        from v17webdaq.daq import boards

        class Board:
            def __init__(self, unlocked_reads):
                self.left, self.reads = unlocked_reads, []

            def read_register(self, addr):
                self.reads.append(addr)
                if addr != 0x8104:
                    return 0
                self.left -= 1
                return 0x120 if self.left >= 0 else 0x1A0          # CLK-IN, ready; bit 7 once relocked

        b = Board(3)
        self.assertEqual(boards.wait_pll(b, 1.0, 0.001), (True, [0x120, 0x1A0]))
        self.assertEqual(b.reads[:3], [0x8104, 0xEF04, 0x8104])
        t0 = time.monotonic()
        locked, values = boards.wait_pll(Board(10 ** 6), 0.2, 0.01)
        self.assertEqual((locked, values), (False, [0x120, 0x120]))
        self.assertTrue(0.2 <= time.monotonic() - t0 < 1.0)
        text = boards.pll_problem(values, 0.2, "b426")
        self.assertIn("0x8104 bit 7 still 0 after 0.2 s (the last reads of 0x8104: 0x00000120, 0x00000120; clock "
                      "source CLK-IN). It takes its clock from b426: check the cable from b426's CLK-OUT to its CLK-IN", text)
        self.assertIn("its CLK IN LED must be on", text)
        self.assertIn("ref50_pll_out62_5, as it feeds the clock chain", boards.pll_problem([0x100], 1, "", True))
        self.assertIn("CLK IN off", boards.pll_problem([0x100], 1))
        cfg = self.chain()
        cfg.run.pll_timeout_s = 0
        self.assertIn("run.pll_timeout_s", errors(cfg))

    def test_a_pll_that_relocks_after_the_clock_sync(self):
        """V9: the clock sync re-aligns the PLLs, and a lock lost for a moment then is normal (UM5118, 0x813C). The DAQ
        program read 0x8104 twice at once right after it and stopped the run: "b426: after the clock sync its PLL is
        not locked", on the master, with advice about a cable before it. It now waits for the lock (run.pll_timeout_s),
        fails only when it does not come, and says what to check for the board's place in the chain."""
        code, log, status, d = run_daq("fix_pll_relock", self.chain(), "--rate 40 --seed 5 --relock-ms 150")
        self.assertEqual((code, status["phase"]), (0, "finished"), log[-2000:])
        events = [b["events"] for b in status["boards"]]
        self.assertTrue(events[0] > 0 and events[0] == events[1], events)
        self.assertNotIn("ERROR", log)

        cfg = self.chain()
        cfg.run.pll_timeout_s = 0.5
        t0 = time.monotonic()
        code, log, status, d = run_daq("fix_pll_cable", cfg, "--rate 40 --seed 5 --fail pll:b488:sync")  # cable pulled
        self.assertEqual(code, 1)
        self.assertIn("ERROR: b488: after the clock sync its PLL is not locked: 0x8104 bit 7 still 0 after 0.5 s", log)
        self.assertIn("It takes its clock from b426: check the cable from b426's CLK-OUT to its CLK-IN, SW2 = EXT", log)
        self.assertNotIn("ERROR: b426", log)
        self.assertLess(time.monotonic() - t0, 30)
        self.assertEqual(os.listdir(os.path.join(d, "raw")), [])

        code, log, status, d = run_daq("fix_pll_never", self.chain(), "--rate 40 --seed 5 --fail pll:b488")
        self.assertEqual(code, 1)                                       # before the run: the same advice
        self.assertIn("ERROR: b488: its PLL is not locked: 0x8104 bit 7 still 0 after 1 s", log)
        self.assertIn("It takes its clock from b426", log)
        code, log, status, d = run_daq("fix_pll_master", self.chain(), "--rate 40 --seed 5 --fail pll:b426")
        self.assertIn("ERROR: b426: its PLL is not locked", log)
        self.assertIn("It runs on its own clock: check SW2 = INT and a ref50 PLL file (ref50_pll_out62_5, as it feeds "
                      "the clock chain); its PLL LOCK LED must be on and CLK IN off", log)

        one = lab_cfg("software", seconds=1)                            # one board, its own clock, no chain
        for b in one.boards[1:]:
            b.enabled = False
        code, log, status, d = run_daq("fix_pll_single", one, "--rate 40 --seed 5")
        self.assertEqual((code, status["phase"]), (0, "finished"), log[-2000:])


# ---- the V1718's USB device (dbar, 2026-12-01: a udev rule gave it to one account) ----
class V1718AccessTests(unittest.TestCase):
    RULE = ('SUBSYSTEM=="usbmisc", KERNEL=="v1718_[0-9]*", OWNER:="root", GROUP:="caen", MODE:="0660", '
            'SYMLINK+="usb/%k"')
    SCRIPT = os.path.join(os.path.dirname(__file__), "..", "v1718_access.sh")

    def test_why_the_v1718_cannot_be_opened(self):
        """V7: CAEN's libraries call a V1718 this account may not open, one without its /dev/usb link, a missing driver
        and a missing V1718 all DEVICE_NOT_FOUND (CommError). The DAQ program says which one it is, and what to do."""
        import grp
        import pwd
        from v17webdaq.core import system
        me = pwd.getpwuid(os.getuid()).pw_name
        top = folder("fix_v1718_problem")
        dev, sysfs = os.path.join(top, "dev"), os.path.join(top, "sys")
        self.assertIn("CAENUSBdrvB is not loaded", system.v1718_problem(0, dev, sysfs))
        os.makedirs(os.path.join(sysfs, "module", "CAENUSBdrvB"))
        os.makedirs(os.path.join(sysfs, "class", "usbmisc"))
        self.assertIn("no V1718 on the USB bus", system.v1718_problem(0, dev, sysfs))
        os.makedirs(os.path.join(sysfs, "class", "usbmisc", "v1718_0"))
        self.assertIn("the path CAEN's libraries open (a udev rule makes it)", system.v1718_problem(0, dev, sysfs))
        self.assertIn("is the board's link number right?", system.v1718_problem(1, dev, sysfs))
        node = os.path.join(dev, "usb", "v1718_0")
        os.makedirs(os.path.dirname(node))
        with open(node, "w"):
            pass
        os.chmod(node, 0o600)
        self.assertEqual(system.v1718_problem(0, dev, sysfs), "")
        real_stat = os.stat
        fake = os.stat_result((0o20660, 1, 1, 1, 0, 4242) + tuple(real_stat(node))[6:])    # a device root:4242 0660
        for members, groups, says in (([me], [], "but this program started before that"),
                                      ([], [], f"is not in the group caen: sudo usermod -aG caen {me}")):
            with mock.patch.object(system.os, "access", return_value=False), \
                    mock.patch.object(system.os, "stat", side_effect=lambda p, *a, **k: fake if p == node
                                      else real_stat(p, *a, **k)), \
                    mock.patch.object(system.os, "getgroups", return_value=groups), \
                    mock.patch.object(system.grp, "getgrgid", return_value=grp.struct_group(("caen", "x", 4242, members))):
                why = system.v1718_problem(0, dev, sysfs)
            self.assertIn(f"{node} is root:caen 0660", why)
            self.assertIn(says, why)
        # the board's error carries it
        from v17webdaq.daq import boards, caendgtz
        with mock.patch.object(caendgtz, "load", return_value=None), \
                mock.patch.object(caendgtz, "Digitizer", side_effect=caendgtz.CaenError("OpenDigitizer2", -1)), \
                mock.patch.object(system, "v1718_problem", return_value="the reason") as asked:
            with self.assertRaisesRegex(boards.BoardError, r"OpenDigitizer2: CommError \(-1\); the reason$"):
                boards.RealBoard(C.Board("b0", "USB", 3, 0, 0x32100000, model="V1725"))
        asked.assert_called_once_with(3)

    def access(self, top, *args):
        env = dict(os.environ, V1718_SYS_CLASS=os.path.join(top, "sys"), V1718_DEV=os.path.join(top, "dev"),
                   V1718_USB_BUS=os.path.join(top, "usb"), V1718_MODULE=os.path.join(top, "module"),
                   V1718_UNIT=os.path.join(top, "no.service"))
        p = subprocess.run(["bash", self.SCRIPT, "--rules-dir", os.path.join(top, "rules"), "--group", "caen",
                            "--user", self.me, *args], env=env, capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout + p.stderr

    def test_v1718_access_script(self):
        """V8: on dbar a udev rule (OWNER:="ezqi", MODE:="0600") gave the V1718 to one account: everybody else got
        DEVICE_NOT_FOUND. v1718_access.sh gives it to a group with V17webDAQ's own rule, reports every rule that gives it
        away (without touching it), says what is missing (the /dev/usb link), and changes nothing when run again."""
        import pwd
        self.me = pwd.getpwuid(os.getuid()).pw_name
        top = folder("fix_v1718_access")
        rules = os.path.join(top, "rules")
        for d in ("sys/v1718_0", "dev", "usb/1-12", "module", "rules"):
            os.makedirs(os.path.join(top, d))
        for path, text in (("sys/v1718_0/uevent", "MAJOR=180\nMINOR=0\nDEVNAME=v1718_0\n"), ("dev/v1718_0", ""),
                           ("usb/1-12/idVendor", "0547\n"), ("usb/1-12/idProduct", "1002\n"),
                           ("rules/10-CAEN-USB.rules", 'KERNEL=="v1718_[0-9]", PROGRAM="/usr/bin/v1718_name.sh", '
                                                        'SYMLINK+="usb/%c", MODE="0666"\n'),
                           ("rules/11-CAEN-V2594.rules", 'SUBSYSTEM=="usb", DRIVER=="usb", ATTR{idVendor}=="21e1", '
                                                          'MODE:="0666"\n'),
                           ("rules/50-early.rules", '# a comment about v1718 OWNER:="nobody"\nSUBSYSTEM=="usbmisc", '
                                                     'KERNEL=="v1718_0", OWNER:="ezqi", MODE:="0600"\n'),
                           ("rules/99-caen-v1718-ezqi.rules", 'SUBSYSTEM=="usbmisc", KERNEL=="v1718_0", '
                            'ATTRS{idVendor}=="0547", ATTRS{idProduct}=="1002", OWNER:="ezqi", MODE:="0600", '
                            'SYMLINK+="usb/%k"\n'),
                           ("rules/99-caen-v1718.rules", 'SUBSYSTEM=="usbmisc", KERNEL=="v1718_0", ATTRS{idVendor}=="0547"'
                            ', ATTRS{idProduct}=="1002", GROUP:="caen", MODE:="0660", SYMLINK+="usb/%k"\n')):
            with open(os.path.join(top, path), "w", encoding="utf-8") as f:
                f.write(text)
        os.chmod(os.path.join(top, "dev/v1718_0"), 0o600)
        lines = lambda out, key: [ln for ln in out.splitlines() if key in ln]     # noqa: E731

        code, out = self.access(top, "--check")
        self.assertEqual(code, 1, out)
        self.assertIn(f"FIX   {top}/dev/v1718_0 is {self.me}:", out)                   # not open to the group
        self.assertIn(f"FIX   {top}/dev/usb/v1718_0 is missing", out)
        self.assertIn("ok    CAEN on the USB bus: 0547:1002 (at 1-12)", out)
        self.assertIn("WARN  V17webDAQ's rule", out)
        for name, level in (("50-early.rules:2", "FIX "), ("99-caen-v1718-ezqi.rules:1", "FIX "),
                            ("10-CAEN-USB.rules:1", "note"), ("99-caen-v1718.rules:1", "note")):
            self.assertEqual([ln[2:6] for ln in lines(out, name)], [level], (name, out))
        self.assertIn('sets OWNER:="ezqi" MODE:="0600", final', lines(out, "99-caen-v1718-ezqi.rules")[0])
        self.assertIn("same owner, group and mode: no conflict", lines(out, "99-caen-v1718.rules")[0])
        self.assertEqual(lines(out, "11-CAEN-V2594") + lines(out, '"nobody"'), [])     # other devices; comments

        code, out = self.access(top, "--dry-run")                     # the set-up, without root: says, changes nothing
        rule = [ln[6:] for ln in out.splitlines() if ln.startswith("    | ")]
        self.assertEqual(rule[-1], self.RULE, out)
        self.assertIn("would run: udevadm control --reload", out)
        self.assertIn(f"would run: udevadm trigger --action=add {top}/sys/v1718_0", out)
        self.assertFalse(os.path.exists(os.path.join(rules, "70-v17webdaq-v1718.rules")))
        with open(os.path.join(rules, "70-v17webdaq-v1718.rules"), "w", encoding="utf-8") as f:
            f.write("\n".join(rule) + "\n")
        code, out = self.access(top, "--dry-run")                     # once the rule is there: the same rule again
        self.assertIn("is up to date", out)
        self.assertNotIn("udevadm control", out)
        self.assertEqual([ln[2:6] for ln in lines(out, "50-early.rules:2")], ["FIX "])     # before ours and final
        self.assertEqual([ln[2:6] for ln in lines(out, "99-caen-v1718-ezqi.rules:1")], ["WARN"])   # after ours
        self.assertIn("V17webDAQ's rule replaces that", lines(out, "10-CAEN-USB.rules")[0])
        if os.getuid() != 0:
            code, out = self.access(top)
            self.assertEqual(code, 2)
            self.assertIn("the set-up needs root", out)
        code, out = self.access(top, "--check", "--group", "Bad Name")
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
