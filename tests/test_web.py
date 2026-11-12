"""The web server, without a browser: accounts and roles, whole runs with simulated boards, Stop and Kill, a
server restart during a run, the board check, Send to boards, the manual controller, ROOT and WaveDump files, data
files, the configuration (and WaveDump's configuration files), and the page.

Every test has its own settings, accounts and folders in .test_tmp/web/<test>. No test ever reaches a real board:
every DAQ program a test starts runs with --simulate (SimulatedOnly refuses any other before it starts; this
computer has CAEN's libraries, and may have the boards).
"""

import asyncio
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import unittest
from dataclasses import asdict
from unittest import mock

import numpy as np
from aiohttp.test_utils import TestClient, TestServer

from v17webdaq.core import config as C
from v17webdaq.core import rawdata as R
from v17webdaq.web import runs as runs_module
from v17webdaq.web.accounts import AccountError, Accounts, check_password, hash_password
from v17webdaq.web.boardcheck import register_rows
from v17webdaq.web.files import board_lines, envelope, event_summary, measure
from v17webdaq.web.settings import PROJECT, ServerSettings, save_settings
from v17webdaq.web.station import Station

TMP = os.environ.get("V17WEBDAQ_TEST_TMP", os.path.join(os.path.dirname(__file__), "..", ".test_tmp"))
STATIC = PROJECT / "src" / "v17webdaq" / "web" / "static"
CHANGE = {"X-V17": "1"}
NOTE = "Cs-137 源 at 10 cm\nHV 1450 V"
PASSWORD = "correct horse 42"
WAVEDUMP_TEXT = """# a WaveDump configuration file, as the lab keeps them
[COMMON]
OPEN USB 0 32120000
RECORD_LENGTH  520
POST_TRIGGER  60
EXTERNAL_TRIGGER  DISABLED
FPIO_LEVEL  TTL
OUTPUT_FILE_FORMAT  BINARY
OUTPUT_FILE_HEADER  YES
GNUPLOT_PATH  "/usr/bin/"
DRS4_FREQUENCY  0
WRITE_REGISTER  1070 10 FF
PULSE_POLARITY  NEGATIVE
BASELINE_LEVEL  80
TRIGGER_THRESHOLD  150
CHANNEL_TRIGGER  DISABLED
[0]
ENABLE_INPUT  YES
CHANNEL_TRIGGER  ACQUISITION_ONLY
[1]
ENABLE_INPUT  NO
@OFF
[2]
TRIGGER_THRESHOLD  999
@ON
[3]
DC_OFFSET  -20
TRIGGER_THRESHOLD  5000
"""


class SimulatedOnly(subprocess.Popen):
    """subprocess.Popen while a test runs: a DAQ program (python -m v17webdaq.daq ...) without --simulate is refused
    before it starts, so a mistake in the code or in a test can never reach the boards."""

    def __init__(self, args, *rest, **kw):
        argv = [str(a) for a in args] if isinstance(args, (list, tuple)) else [str(args)]
        if "v17webdaq.daq" in argv and "--simulate" not in argv:         # python -m v17webdaq.daq run|check|apply|reg
            raise AssertionError("a test started a DAQ program without the simulator: " + " ".join(argv)[:300])
        super().__init__(args, *rest, **kw)


def two_boards() -> C.DaqConfig:
    """The tests' boards, on one V1718 (USB link 0): b0 a V1725 (4 ns) at 0x32100000, 200 samples, 75 % after the
    trigger; b1 a V1730 (2 ns) at 0x32120000, 300 samples, 50 %. Channels 0-3 are read out and trigger their board
    (CHANNEL_TRIGGER ACQUISITION_ONLY): each board triggers by itself (setup wavedump), on one clock (CLK-OUT ->
    CLK-IN), started together (TRG-OUT carries the master's RUN into S-IN of b1), so the same hit has the same time
    on both boards."""
    cfg = C.DaqConfig()
    for name, model, base, length, post in (("b0", "V1725", 0x32100000, 200, 75), ("b1", "V1730", 0x32120000, 300, 50)):
        b = C.Board(name, vme_base=base, model=model, record_length=length, post_trigger=post)
        b.channels = [C.Channel(enabled=c < 4, trigger="ACQUISITION_ONLY" if c < 4 else "DISABLED") for c in range(16)]
        cfg.boards.append(b)
    cfg.trigger.setup = "wavedump"
    cfg.run.clock, cfg.run.start = "chain", "sin_chain"
    return cfg


class ViewTests(unittest.TestCase):
    def test_envelope(self):
        s = np.full(32042, 8500, dtype=np.uint16)
        s[12345] = 9000
        e = envelope(s, 0, None, 400)
        self.assertEqual(e["mode"], "envelope")
        self.assertIn(9000, e["y"])
        r = envelope(s, 12300, 12400, 400)
        self.assertEqual((r["mode"], r["x0"], len(r["y"]), r["y"][45]), ("raw", 12300, 100, 9000))

    def test_measure_uses_the_sample_time(self):
        s = np.full(100, 100, dtype=np.uint16)
        s[30], s[31] = 50, 75
        m = measure(s, 25, 40, 100.0, 4.0)
        self.assertEqual((m["n"], m["min"], m["peak"], m["peak_at"]), (15, 50, -50.0, 30))
        self.assertAlmostEqual(m["area"], (-50 - 25) * 4.0)             # ADC x 4 ns per sample (V1725)

    def test_lines(self):
        """Where the page draws the trigger and the threshold: the threshold register (an ADC level) and the same
        counted from the baseline, for BASELINE_LEVEL (the threshold counts from the baseline, in the pulse's
        direction) and DC_OFFSET (it is the ADC level); the run's own values when it has them."""
        cfg = two_boards()
        b = cfg.boards[1]                                              # a V1730: baseline at 50 %, threshold 100
        b.channels[2].polarity = "NEGATIVE"
        b.channels[3].baseline, b.channels[3].threshold = "offset", 9000
        info = board_lines(cfg, b)
        self.assertEqual((info["sample_ns"], info["adc_max"], info["record_length"], info["pre_trigger"]),
                         (2.0, 16383, 300, 150))
        self.assertEqual(info["lines"][0], {"trigger_at": 150, "threshold": 100, "threshold_level": 8292,
                                            "threshold_used": True})
        self.assertEqual((info["lines"][2]["threshold"], info["lines"][2]["threshold_level"]), (-100, 8092))
        self.assertEqual((info["lines"][3]["threshold"], info["lines"][3]["threshold_level"]),
                         (round(9000 - C.expected_baseline(b.channels[3], 16383)), 9000))
        self.assertFalse(info["lines"][4]["threshold_used"])            # not read out
        run = {"thresholds": {"0": 9100}, "baselines": {"0": 8000.0}, "record_length": 310, "pre_trigger": 152}
        self.assertEqual(board_lines(cfg, b, run)["lines"][0], {"trigger_at": 152, "threshold": 1100,
                                                                "threshold_level": 9100, "threshold_used": True})
        cfg.trigger.setup = "external"                                 # the boards take their trigger on TRG-IN
        self.assertFalse(board_lines(cfg, b)["lines"][0]["threshold_used"])

    def test_summary(self):
        w = np.full((2, 64), 1000, dtype=np.uint16)
        w[1, 30] = 600
        ev = R.Event(0, 0, 0, 0, False, 0, 0b101, [0, 2], w)
        s = event_summary([ev], 4)
        self.assertEqual((s["baseline"][0], s["noise"][0], s["peak"][2], s["baseline"][1]), (1000.0, 0.0, -400.0, None))

    def test_register_rows(self):
        """The rows of the Boards tool from a register dump of Check boards: the address and the value in hex, a
        register the board did not give with its error."""
        rows = register_rows({"registers": [[0x8104, "Acquisition Status", 0x1A4],
                                            [0x1F98, "DC Offset (ch15)", None, "CommError (-1)"]]})
        self.assertEqual(rows, [{"address": "0x8104", "name": "Acquisition Status", "value": 0x1A4, "hex": "0x000001A4",
                                 "error": ""},
                                {"address": "0x1F98", "name": "DC Offset (ch15)", "value": None, "hex": None,
                                 "error": "CommError (-1)"}])


class SettingsTests(unittest.TestCase):
    def test_own_folders_and_defaults(self):
        """The settings and the state are V17webDAQ's own (XDG_CONFIG_HOME/v17webdaq, XDG_STATE_HOME/v17webdaq): the
        folders of the programs it came from (Vx27webDAQ, ALAB DAQ) are neither read nor moved. The CAEN libraries
        are the system's unless a folder is given; the server's port is 8780; there is no simulated pulse choice."""
        from v17webdaq.web.settings import DEFAULT_PORT, config_dir, load_settings, state_dir
        root = os.path.abspath(os.path.join(TMP, "web", "own_folders"))
        shutil.rmtree(root, ignore_errors=True)
        others = [os.path.join(root, "config", n) for n in ("vx27webdaq", "alab_daq")] + \
                 [os.path.join(root, "state", n) for n in ("vx27webdaq", "alab_daq")]
        for d in others:
            os.makedirs(d)
            with open(os.path.join(d, "web.json"), "w", encoding="utf-8") as f:
                json.dump({"refresh_ms": 300, "runs_dir": "/somewhere"}, f)
        env = {k: os.environ.get(k) for k in ("XDG_CONFIG_HOME", "XDG_STATE_HOME")}
        os.environ["XDG_CONFIG_HOME"], os.environ["XDG_STATE_HOME"] = os.path.join(root, "config"), os.path.join(root, "state")
        try:
            self.assertEqual((str(config_dir()), str(state_dir())),
                             (os.path.join(root, "config", "v17webdaq"), os.path.join(root, "state", "v17webdaq")))
            s = load_settings()
            self.assertEqual((s.refresh_ms, s.runs_dir), (ServerSettings().refresh_ms, ServerSettings().runs_dir))
            self.assertTrue(all(os.path.isfile(os.path.join(d, "web.json")) for d in others))     # left as they were
            os.makedirs(config_dir())
            with open(config_dir() / "web.json", "w", encoding="utf-8") as f:
                json.dump({"refresh_ms": 300, "simulator_pulses": "staircase", "caen_lib_dir": "  "}, f)
            s = load_settings()
            self.assertEqual(s.refresh_ms, 300)
            self.assertNotIn("simulator_pulses", asdict(s))             # a setting of the old program: not taken
        finally:
            for k, v in env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertEqual((ServerSettings().caen_lib_dir, ServerSettings().lib_env(), DEFAULT_PORT), ("", {}, 8780))
        self.assertEqual(ServerSettings(simulator_options="--rate 5").sim_options(), "--rate 5")


class GuardTests(unittest.TestCase):
    def test_no_daq_program_without_the_simulator(self):
        """The tests' own guard (SimulatedOnly): a run, a board check, Send to boards or a register access of the DAQ
        program without --simulate is refused before any process starts; other programs start."""
        for cmd in ([sys.executable, "-m", "v17webdaq.daq", "check", "x.json", "--registers", "trees"],
                    [sys.executable, "-m", "v17webdaq.daq", "reg", "x.json", "--board", "b0", "--read", "8104"],
                    [sys.executable, "-m", "v17webdaq.web.wrapper", "--pid-file", "p", "--exit-file", "e", "--",
                     sys.executable, "-m", "v17webdaq.daq", "run", "folder"]):
            with self.assertRaises(AssertionError):
                SimulatedOnly(cmd, stdin=subprocess.DEVNULL)
        p = SimulatedOnly([sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL)
        self.assertEqual(p.wait(timeout=30), 0)


class AccountTests(unittest.TestCase):
    def test_accounts(self):
        d = os.path.join(TMP, "web", "accounts")
        shutil.rmtree(d, ignore_errors=True)
        h = hash_password("secret-pass")
        self.assertTrue(check_password("secret-pass", h))
        self.assertFalse(check_password("secret-pas", h))
        acc = Accounts(os.path.join(d, "users.json"))
        acc.add("Alice", "long enough 1", "operator")
        self.assertEqual(acc.role("alice"), "operator")
        with self.assertRaises(AccountError):
            acc.add("alice", "long enough 2", "viewer")
        with self.assertRaises(AccountError):
            acc.add("bob", "short", "viewer")


class WebTestCase(unittest.IsolatedAsyncioTestCase):
    """A server of its own for every test, with simulated boards."""

    convert_to_root = False
    wavedump_files = False      # WaveDump's files after every run (the whole run's test makes them)
    duration = 3
    options = "--rate 30 --seed 3"

    async def asyncSetUp(self):
        guard = mock.patch("subprocess.Popen", SimulatedOnly)
        guard.start()
        self.addCleanup(guard.stop)
        self.root = os.path.abspath(os.path.join(TMP, "web", self.id().rsplit(".", 1)[-1]))
        shutil.rmtree(self.root, ignore_errors=True)
        os.makedirs(os.path.join(self.root, "data"))
        self._env = {k: os.environ.get(k) for k in ("XDG_CONFIG_HOME", "XDG_STATE_HOME")}
        self.addCleanup(self.restore_env)
        os.environ["XDG_CONFIG_HOME"] = os.path.join(self.root, "config")
        os.environ["XDG_STATE_HOME"] = os.path.join(self.root, "state")
        cfg = two_boards()
        cfg.run.duration_s = self.duration
        cfg.run.data_dir = os.path.join(self.root, "data")
        cfg.run.wavedump_files = self.wavedump_files
        self.conf = os.path.join(self.root, "test.json")
        C.save_config(cfg, self.conf, note="")
        save_settings(ServerSettings(config_file=self.conf, use_simulator=True, simulator_options=self.options,
                                     runs_dir=os.path.join(self.root, "runs"), data_dirs=[], refresh_ms=200,
                                     convert_to_root=self.convert_to_root, caen_lib_dir=os.path.join(self.root, "nolib")))
        self.client = await self.start_server()
        self.addAsyncCleanup(self.close_server)     # a cleanup: it runs also when the set-up fails after this
        acc = self.station.accounts
        acc.add("admin1", PASSWORD, "admin")
        acc.add("oper1", PASSWORD, "operator")
        acc.add("view1", PASSWORD, "viewer")

    async def start_server(self):
        from v17webdaq.web.server import create_app
        self.station = Station()
        client = TestClient(TestServer(create_app(self.station)))
        await client.start_server()
        return client

    async def close_server(self):
        """The test's server (the last one it started) is closed, and its run ended if it still goes."""
        try:
            await self.client.close()
        finally:
            self.end_leftover_run()

    def restore_env(self) -> None:
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def end_leftover_run(self) -> None:
        """A run of this test that still goes (the test failed before its end) is stopped, then killed: no DAQ program
        of a test is left running. Only the wrapper and the DAQ program of this test's own run folder are signalled."""
        a = self.station.runs.active
        if a is None or not a.run_dir.startswith(self.root + os.sep):
            return
        procs = [(a.wrapper_pid, runs_module.WRAPPER_MARKER),
                 (runs_module.RunManager._read_int(a.path("daq.pid")), runs_module.DAQ_MARKER)]

        def alive():
            return [p for p, marker in procs if runs_module.pid_runs(p, marker)]
        for sig in (signal.SIGCONT, signal.SIGTERM):
            for pid in alive():
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
        end = time.time() + 10
        while alive() and time.time() < end:
            time.sleep(0.1)
        for pid in alive():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    async def login(self, name, password=PASSWORD, client=None):
        r = await (client or self.client).post("/api/login", json={"name": name, "password": password}, headers=CHANGE)
        self.assertEqual(r.status, 200, await r.text())

    async def wait(self, condition, timeout_s, what="it"):
        end = time.time() + timeout_s
        while time.time() < end:
            if await condition():
                return
            await asyncio.sleep(0.1)
        self.fail(f"{what} did not happen within {timeout_s} s")

    async def run_state(self):
        return (await (await self.client.get("/api/state")).json())["run"]

    async def start_run(self, note=None):
        r = await self.client.post("/api/run/start", json={"note": note} if note is not None else {}, headers=CHANGE)
        self.assertEqual(r.status, 200, await r.text())
        return (await r.json())["run_dir"]

    async def ended(self):
        return not (await self.run_state())["active"]

    async def running(self):
        return (await self.run_state()).get("phase") == "running"


class RoleTests(WebTestCase):
    async def test_roles(self):
        r = await self.client.get("/api/state")
        self.assertEqual(r.status, 200)                                 # guests may look
        r = await self.client.post("/api/run/start", json={}, headers=CHANGE)
        self.assertEqual(r.status, 401)
        await self.login("view1")
        self.assertEqual((await self.client.post("/api/run/start", json={}, headers=CHANGE)).status, 403)
        self.assertEqual((await self.client.post("/api/boards/check", headers=CHANGE)).status, 403)
        self.assertEqual((await self.client.post("/api/boards/apply", headers=CHANGE)).status, 403)
        r = await self.client.post("/api/boards/param", json={"board": "b0", "action": "read", "path": "8104"}, headers=CHANGE)
        self.assertEqual(r.status, 403)
        r = await self.client.post("/api/config/wavedump/import", json={"board": "b0", "text": WAVEDUMP_TEXT}, headers=CHANGE)
        self.assertEqual(r.status, 403)
        self.assertEqual((await self.client.get("/api/config/wavedump/export", params={"board": "b0"})).status, 200)
        self.assertEqual((await self.client.get("/api/users")).status, 403)
        await self.login("oper1")
        self.assertEqual((await self.client.get("/api/run/preview")).status, 200)
        self.assertEqual((await self.client.get("/api/users")).status, 403)
        await self.login("admin1")
        self.assertEqual((await self.client.get("/api/users")).status, 200)

    async def test_page_header_and_host(self):
        await self.login("oper1")
        r = await self.client.post("/api/run/start", json={})            # no X-V17 header: not from the page
        self.assertEqual(r.status, 403)
        r = await self.client.get("/api/state", headers={"Host": "evil.example:80"})
        self.assertEqual(r.status, 403)


class RunTests(WebTestCase):
    convert_to_root = True
    wavedump_files = True
    duration = 6                # time for the live checks and the commands during the run

    async def test_whole_run(self):
        await self.login("oper1")
        p = await (await self.client.get("/api/run/preview")).json()
        self.assertEqual((p["errors"], p["boards"], p["simulator"], p["clock"], p["start"]),
                         ([], 2, True, "chain", "sin_chain"))
        sim_dir = os.path.join(self.root, "data", "simulated")    # simulated data: DATA_FOLDER/simulated/
        self.assertEqual((p["data_folder"], p["run_name"]), (sim_dir, "run00001"))
        run_dir = await self.start_run(NOTE)
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "config.json")))
        r = await self.client.post("/api/run/start", json={}, headers=CHANGE)
        self.assertEqual(r.status, 409)                                  # one run at a time

        async def live():
            v = await (await self.client.get("/api/live/waveforms", params={"board": "b1", "channels": "0-3"})).json()
            return v.get("channels") and v["channels"][0].get("present")
        await self.wait(live, 15, "live waveforms of b1")
        v = await (await self.client.get("/api/live/waveforms", params={"board": "b1", "channels": "0-5", "m0": "10", "m1": "40"})).json()
        self.assertEqual((v["settings"]["sample_ns"], v["settings"]["adc_max"], v["n_channels"]), (2.0, 16383, 16))
        self.assertEqual((v["settings"]["record_length"], v["settings"]["pre_trigger"]), (300, 150))
        self.assertEqual(len(v["channels"]), 6)
        self.assertEqual(v["channels"][1]["nsamps"], 300)
        self.assertEqual(v["channels"][1]["measure"]["n"], 30)
        self.assertIn("first", v["channels"][1]["measure"])            # the values at the edges of the range
        self.assertAlmostEqual(v["settings"]["mv_per_adc"], 2000 / 16384)
        full = await (await self.client.get("/api/live/waveforms", params={"board": "b1", "channels": "0", "full": "1", "bins": "16"})).json()
        self.assertEqual((full["channels"][0]["data"]["mode"], len(full["channels"][0]["data"]["y"])), ("raw", 300))   # every sample
        self.assertFalse(v["channels"][5]["present"])                    # not read out
        same = await (await self.client.get("/api/live/waveforms", params={"board": "b1", "since": v["seq"]})).json()
        self.assertTrue(same.get("same") or same.get("seq") != v["seq"])
        ov = await (await self.client.get("/api/live/overview")).json()
        self.assertEqual([b["name"] for b in ov["boards"]], ["b0", "b1"])
        # commands during the run: a Force trigger (each board triggers by itself: to both), a threshold, a DC offset
        await self.wait(self.running, 15, "the boards running")
        r = await self.client.post("/api/run/control", json={"cmd": "swtrigger"}, headers=CHANGE)
        self.assertEqual((r.status, (await r.json())["boards"]), (200, ["b0", "b1"]))
        lb = (await (await self.client.get("/api/live/boards")).json())["boards"][1]
        base = lb["baseline"][2]                                         # b1's measured baseline (BASELINE_LEVEL)
        self.assertTrue(isinstance(base, float) and abs(base - 8191.5) < 400, lb)
        level = int(round(base)) + 300                                   # an ADC level, 300 above the baseline
        r = await self.client.post("/api/run/control", json={"cmd": "set", "board": "b1", "channel": 2, "what": "threshold",
                                                           "value": level, "keep": True}, headers=CHANGE)
        res = await r.json()
        self.assertEqual((r.status, res["ok"], res["value"], res["kept"]), (200, True, level, True), res)
        kept = int(round(abs(level - base)))
        self.assertEqual(self.station.cfg.board("b1").channels[2].threshold, kept)    # from the baseline, for the next runs
        lb = (await (await self.client.get("/api/live/boards")).json())["boards"][1]
        self.assertEqual(lb["threshold"][2], level)                      # the run's own: the level the board has
        r = await self.client.post("/api/run/control", json={"cmd": "set", "board": "b1", "channel": 1, "what": "dc_offset",
                                                           "value": 30000, "keep": True}, headers=CHANGE)
        res = await r.json()
        self.assertEqual((r.status, res["ok"], res["value"], res["kept"]), (200, True, 30000, False), res)
        self.assertIn("BASELINE_LEVEL", res["not_kept"])                 # the next run finds its DC offset itself
        self.assertEqual((self.station.cfg.board("b1").channels[1].baseline, self.station.cfg.board("b1").channels[1].dc_offset),
                         ("level", 0.0))
        for bad in ({"channel": 99}, {"value": 20000}, {"value": 1.5}, {"what": "gain"}):
            body = {"cmd": "set", "board": "b1", "channel": 2, "what": "threshold", "value": 9000, **bad}
            r = await self.client.post("/api/run/control", json=body, headers=CHANGE)
            self.assertEqual(r.status, 400, bad)
        r = await self.client.post("/api/boards/param", json={"board": "b0", "action": "read", "path": "8104"}, headers=CHANGE)
        self.assertEqual(r.status, 409)                                  # not during a run
        r = await self.client.post("/api/config/wavedump/import", json={"board": "b0", "text": "RECORD_LENGTH 400\n"},
                                   headers=CHANGE)
        self.assertEqual(r.status, 200, await r.text())                  # the configuration of the next run: any time
        # the combined view: one moment of both boards (the DAQ's newest set)
        async def matched():
            c = await (await self.client.get("/api/live/combined", params={"traces": "b0:0,b1:1,b1:2"})).json()
            return c.get("matched")
        await self.wait(matched, 15, "a live set of both boards")
        c = await (await self.client.get("/api/live/combined", params={"traces": "b0:0,b1:1", "y": "adc"})).json()
        self.assertEqual((c["chained"], c["common"]), (True, False))      # one clock; each board its own triggers
        self.assertEqual([(b["name"], b["sample_ns"], b["present"]) for b in c["boards"]], [("b0", 4.0, True), ("b1", 2.0, True)])
        self.assertEqual([x["name"] for x in c["available"]], ["b0", "b1"])
        self.assertEqual(c["range_ns"], [-300.0, 600.0])                 # b0 -200 ... 600 ns, b1 -300 ... 300 ns
        r = await self.client.get("/api/live/combined", params={"traces": "b0:0,b1:1", "align": "timestamp"})
        self.assertEqual(r.status, 200)
        for bad in ("b0:0,../x:1", "b0:64", ",".join(f"b0:{k}" for k in range(17))):
            r = await self.client.get("/api/live/combined", params={"traces": bad})
            self.assertEqual(r.status, 400, bad)
        r = await self.client.get("/api/live/combined", params={"traces": "b0:0", "y": "volts"})
        self.assertEqual(r.status, 400)
        await self.wait(self.ended, 30, "the end of the run")
        run = await self.run_state()
        last = run["last"]
        self.assertEqual(last["phase"], "finished", last)
        self.assertEqual(last["matching"], {"applies": False, "why": "each board triggers by itself"})
        self.assertEqual([(x["board"], x["channel"], x["what"], x["ok"], x["read_back"]) for x in last["changes"]],
                         [("b1", 2, "threshold", True, level), ("b1", 1, "dc_offset", True, 30000)])
        hk = await (await self.client.get("/api/live/hk")).json()
        self.assertEqual([b["name"] for b in hk["boards"]], ["b0", "b1"])
        self.assertGreaterEqual(hk["boards"][1]["rows"], 2)                # the start and the end of the run
        self.assertIn("temp_ch0", hk["boards"][1]["columns"])
        self.assertGreater(hk["boards"][0]["monitors"]["temp_max"], 30)
        with open(os.path.join(run_dir, "run.json"), encoding="utf-8") as f:
            summary = json.load(f)
        self.assertEqual((summary["phase"], summary["note"], summary["started_by"]), ("finished", NOTE, "oper1"))
        self.assertEqual([b["ended"] for b in summary["boards"]], ["drained", "drained"])
        files = summary["data_files"]
        self.assertEqual(len(files), 2)
        for path in files:
            self.assertEqual(os.path.dirname(path), sim_dir)              # apart from the real runs' data
            with open(os.path.splitext(path)[0] + ".json", encoding="utf-8") as f:
                side = json.load(f)
            self.assertEqual(side["note"], NOTE)
            self.assertIn("ended", side)
        side_cfg, _ = C.load_config(os.path.splitext(files[1])[0] + ".json")
        self.assertEqual(side_cfg.board("b1").channels[2].threshold, kept)    # the run's configuration has the change
        # the ROOT conversion and WaveDump's files after the run
        wave_dirs = [p[:-4] + "_wavedump" for p in files]

        async def converted():
            return all(os.path.exists(p[:-4] + ".root") for p in files) and all(map(os.path.isdir, wave_dirs)) \
                and not self.station.converter.busy()
        await self.wait(converted, 90, "the ROOT and WaveDump files")
        with open(os.path.join(run_dir, "run.json"), encoding="utf-8") as f:
            summary = json.load(f)
        self.assertEqual({v["status"] for v in summary["root_files"].values()}, {"ok"})
        self.assertEqual({k: v["status"] for k, v in summary["wavedump_files"].items()},
                         {"run00001_b0.raw": "ok", "run00001_b1.raw": "ok"})
        self.assertEqual(sorted(os.listdir(wave_dirs[0])), ["wave0.txt", "wave1.txt", "wave2.txt", "wave3.txt"])
        with open(os.path.join(wave_dirs[0], "wave0.txt"), encoding="ascii") as f:
            n_lines = sum(1 for _ in f)                                  # ASCII, no header: one sample per line
        self.assertEqual(n_lines, summary["boards"][0]["events"] * 200)
        # the data files on the page
        fh = await (await self.client.get("/api/files/hk", params={"path": files[1]})).json()
        self.assertEqual((fh["board"], fh["rows"] >= 2), ("b1", True))   # the housekeeping of a data file's board
        info = await (await self.client.get("/api/files/info", params={"path": files[0]})).json()
        self.assertEqual((info["kind"], info["settings"]["board"], info["settings"]["note"]), ("raw", "b0", NOTE))
        self.assertEqual((info["model"], info["sample_ns"], info["record_length"], info["pre_trigger"]),
                         ("V1725", 4.0, 200, 50))
        w = await (await self.client.get("/api/files/waveforms", params={"path": files[0], "event": 2, "channels": "0,3"})).json()
        self.assertEqual([c["ch"] for c in w["channels"]], [0, 3])
        self.assertEqual(w["channels"][0]["nsamps"], 200)                # the run kept its own record length
        self.assertEqual(self.station.cfg.board("b0").record_length, 400)    # the next run's, read during this one
        root = files[1][:-4] + ".root"
        wr = await (await self.client.get("/api/files/waveforms", params={"path": root, "event": 2, "channels": "1"})).json()
        wraw = await (await self.client.get("/api/files/waveforms", params={"path": files[1], "event": 2, "channels": "1"})).json()
        self.assertEqual(wr["channels"][0]["data"]["y"], wraw["channels"][0]["data"]["y"])     # ROOT = raw
        ov = await (await self.client.get("/api/files/overview", params={"path": root})).json()
        self.assertEqual(ov["boards"][0]["channels"], 16)
        built = os.path.join(os.path.dirname(files[0]), "run00001_built.root")      # every board per trigger
        async def built_ready():
            return os.path.exists(built) and not self.station.converter.busy()
        await self.wait(built_ready, 60, "the event-built ROOT file")
        with open(os.path.join(run_dir, "run.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["built"]["status"], "ok")      # its own key, not among the data files
        r = await self.client.get("/api/files/info", params={"path": built})
        self.assertEqual(r.status, 400)                                  # not one board's file
        ex = await self.client.get("/api/files/export", params={"path": files[1], "first": 1, "count": 2, "channels": "0,1"})
        text = await ex.text()
        self.assertEqual(ex.status, 200, text)
        self.assertIn("attachment", ex.headers["Content-Disposition"])
        self.assertIn("Event number: 2", text)
        self.assertIn("Channels: 0 1", text)
        self.assertEqual(text.count("Event number:"), 2)
        # the combined view of the files: each board triggered by itself, so b0's event is the one nearest in time
        matches = []
        for event in range(10):
            cr = await (await self.client.get("/api/files/combined", params={"path": root, "event": event,
                                                                             "traces": "b0:0,b1:1"})).json()
            if cr["matched"]:
                matches.append(abs(cr["boards"][0]["timestamp"] - cr["boards"][1]["timestamp"]) * 8)
        self.assertGreater(len(matches), 5, matches)                     # nearly every hit is on both boards
        self.assertLessEqual(max(matches), 1000)                         # within the run's sync window (ns)
        self.assertEqual(info["enabled"][:5], [True, True, True, True, False])
        r = await self.client.get("/api/files/info", params={"path": "/etc/passwd"})
        self.assertEqual(r.status, 403)                                  # only the data folders
        r = await self.client.post("/api/root/convert", json={"path": files[0]}, headers=CHANGE)
        self.assertEqual(r.status, 409)                                  # never over an existing ROOT file
        r = await self.client.post("/api/root/wavedump", json={"path": files[0]}, headers=CHANGE)
        self.assertEqual(r.status, 409)                                  # never into an existing WaveDump folder
        self.assertIn("exists already", await r.text())

    async def test_refused_configuration(self):
        await self.login("oper1")
        cfg = (await (await self.client.get("/api/config")).json())["config"]
        cfg["boards"][0]["vme_base"] = 0x32101234                        # a VME base address ends in 0000
        cfg["boards"][1]["link"] = "nonsense"
        r = await self.client.put("/api/config", json={"config": cfg}, headers=CHANGE)
        payload = await r.json()
        self.assertTrue({"boards[0].vme_base", "boards[1].link"} <= {p["where"] for p in payload["problems"]
                                                                     if p["level"] == "error"}, payload["problems"])
        r = await self.client.post("/api/run/start", json={}, headers=CHANGE)
        self.assertEqual(r.status, 409)
        r = await self.client.put("/api/config", json={"config": {"boards": "x"}}, headers=CHANGE)
        self.assertEqual(r.status, 400)
        cfg["boards"][0]["name"] = "../users"                            # never stored
        r = await self.client.put("/api/config", json={"config": cfg}, headers=CHANGE)
        self.assertEqual(r.status, 400)


class SequenceTests(WebTestCase):
    duration = 1

    async def test_scan(self):
        """A scan of the threshold over two values, one run each: two runs one after the other, each with its own
        configuration and note; the configuration being edited stays as it was."""
        await self.login("oper1")
        spec = {"kind": "scan", "target": "threshold", "board": "b1", "values": "40, 90", "runs_per_value": 1, "duration_s": 1}
        r = await self.client.post("/api/sequence/plan", json=spec, headers=CHANGE)
        self.assertEqual((await r.json())["labels"], ["threshold = 40 on b1", "threshold = 90 on b1"])
        r = await self.client.post("/api/sequence/plan", json={**spec, "duration_s": 0}, headers=CHANGE)
        self.assertEqual(r.status, 400)                                  # a sequence's runs must end by themselves
        r = await self.client.post("/api/sequence/start", json=spec, headers=CHANGE)
        self.assertEqual(r.status, 200, await r.text())
        r = await self.client.post("/api/sequence/start", json=spec, headers=CHANGE)
        self.assertEqual(r.status, 409)                                  # one at a time
        async def done():
            s = self.station.sequence.view()
            return s and s["state"] != "running"
        await self.wait(done, 60, "the end of the sequence")
        s = self.station.sequence.view()
        self.assertEqual((s["state"], [x["phase"] for x in s["runs"]]), ("finished", ["finished", "finished"]))
        for run, thr in zip(s["runs"], (40, 90)):
            cfg, note = C.load_config(os.path.join(run["run_dir"], "config.json"))
            self.assertEqual({ch.threshold for ch in cfg.boards[1].channels}, {thr})
            self.assertEqual(cfg.boards[0].channels[0].threshold, 100)   # only b1
            self.assertIn(f"threshold = {thr} on b1", note)
            self.assertEqual(cfg.run.duration_s, 1)
        self.assertEqual(self.station.cfg.boards[1].channels[0].threshold, 100)    # the draft: unchanged
        self.assertEqual(len({x["run_dir"] for x in s["runs"]}), 2)
        self.assertEqual([x["run_name"] for x in s["runs"]], ["run00001", "run00002"])    # numbered in DATA/simulated
        # stop: the run going and the sequence
        r = await self.client.post("/api/sequence/start", json={"kind": "repeat", "count": 3, "duration_s": 30}, headers=CHANGE)
        self.assertEqual(r.status, 200)
        await self.wait(self.running, 15, "the first run of the repeat")
        r = await self.client.post("/api/run/stop", json={}, headers=CHANGE)
        self.assertEqual(r.status, 200)
        await self.wait(self.ended, 30, "the end of the run")
        self.assertTrue(self.station.sequence.view()["state"].startswith("stopped by oper1"))
        self.assertEqual(len(self.station.sequence.view()["runs"]), 1)

    async def test_scan_targets(self):
        """What a scan can change (WaveDump's settings): every channel's TRIGGER_THRESHOLD, BASELINE_LEVEL (the channels
        take BASELINE_LEVEL) or DC_OFFSET (they take DC_OFFSET), the board's POST_TRIGGER and RECORD_LENGTH, and a
        register (a WRITE_REGISTER: hex address, hex values); of one board or of every board. Values a board cannot
        take are refused when the sequence is planned."""
        await self.login("oper1")
        plan = self.station.sequence.plan
        base = {"kind": "scan", "duration_s": 1}
        labels, cfgs = plan({**base, "target": "baseline_level", "values": "30"})
        self.assertEqual(labels, ["baseline_level = 30 on every board"])
        self.assertEqual({(ch.baseline, ch.baseline_level) for b in cfgs[0].boards for ch in b.channels}, {("level", 30.0)})
        labels, cfgs = plan({**base, "target": "dc_offset", "board": "b0", "values": "-20, 10.5"})
        self.assertEqual(labels, ["dc_offset = -20 on b0", "dc_offset = 10.5 on b0"])
        self.assertEqual([{(ch.baseline, ch.dc_offset) for ch in c.board("b0").channels} for c in cfgs],
                         [{("offset", -20.0)}, {("offset", 10.5)}])
        self.assertEqual({ch.baseline for ch in cfgs[0].board("b1").channels}, {"level"})      # only b0
        labels, cfgs = plan({**base, "target": "post_trigger", "board": "b1", "values": [20, 80]})
        self.assertEqual([c.board("b1").post_trigger for c in cfgs], [20, 80])
        labels, cfgs = plan({**base, "target": "record_length", "values": "1000", "runs_per_value": 2})
        self.assertEqual(labels, ["record_length = 1000 on every board (1 of 2)", "record_length = 1000 on every board (2 of 2)"])
        self.assertEqual({b.record_length for c in cfgs for b in c.boards}, {1000})
        labels, cfgs = plan({**base, "target": "register", "board": "b0", "path": "0x1070", "values": "0x10, 2A"})
        self.assertEqual(labels, ["register 0x1070 = 0x10 on b0", "register 0x1070 = 2A on b0"])
        self.assertEqual([c.board("b0").registers for c in cfgs], [[[0x1070, 0x10, 0xFFFFFFFF]], [[0x1070, 0x2A, 0xFFFFFFFF]]])
        self.assertEqual(cfgs[0].board("b1").registers, [])
        for bad in ({"target": "register", "path": "1071", "values": "1"}, {"target": "register", "path": "10000", "values": "1"},
                    {"target": "register", "path": "x", "values": "1"}, {"target": "register", "path": "1070", "values": "0xZZ"},
                    {"target": "register", "path": "1070", "values": "123456789"},
                    {"target": "dc_offset", "values": "70"}, {"target": "baseline_level", "values": "120"},
                    {"target": "record_length", "values": "5"}, {"target": "post_trigger", "values": "101"},
                    {"target": "threshold", "values": "-5"}, {"target": "threshold", "values": "20000"},
                    {"target": "threshold", "board": "zz", "values": "10"}, {"target": "gain", "values": "1"},
                    {"target": "threshold", "values": "nan"}):
            r = await self.client.post("/api/sequence/plan", json={**base, **bad}, headers=CHANGE)
            self.assertEqual(r.status, 400, bad)


class StopTests(WebTestCase):
    duration = 60               # a bound only: the test stops it after a second

    async def test_stop(self):
        await self.login("oper1")
        run_dir = await self.start_run()
        await self.wait(self.running, 15, "the run to go")
        await asyncio.sleep(1)
        r = await self.client.post("/api/run/stop", headers=CHANGE)
        self.assertEqual(r.status, 200, await r.text())
        await self.wait(self.ended, 30, "the end after Stop")
        last = (await self.run_state())["last"]
        self.assertEqual((last["phase"], last["stop_reason"]), ("finished", "Stop (SIGTERM)"))
        with open(os.path.join(run_dir, "run.json"), encoding="utf-8") as f:
            summary = json.load(f)
        self.assertEqual((summary["stopped_by"], [b["ended"] for b in summary["boards"]]), ("oper1", ["drained", "drained"]))


class KillTests(WebTestCase):
    duration = 60               # a bound only: Kill ends it long before

    async def test_kill(self):
        """Kill: offered only some time after Stop; it ends a DAQ program that does not end by itself (here one that
        hangs: stopped with SIGSTOP), and the run is failed. A watchdog lets the stopped program go on after 20 s, so
        it ends by its Stop or its run time even when the test itself dies before its Kill."""
        old = runs_module.KILL_AFTER_S
        runs_module.KILL_AFTER_S = 0.5
        watchdog = None
        try:
            await self.login("oper1")
            run_dir = await self.start_run()
            await self.wait(self.running, 15, "the run to go")
            daq = runs_module.RunManager._read_int(os.path.join(run_dir, "daq.pid"))
            self.assertTrue(runs_module.pid_runs(daq, runs_module.DAQ_MARKER), daq)
            watchdog = subprocess.Popen(["sh", "-c", f"sleep 20; grep -qsa 'v17webdaq[.]daq' /proc/{daq}/cmdline && "
                                                     f"kill -CONT {daq}"], stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            os.kill(daq, signal.SIGSTOP)                                 # the DAQ program hangs: Stop cannot end it
            r = await self.client.post("/api/run/kill", headers=CHANGE)
            self.assertEqual(r.status, 409)                              # only after Stop
            await self.client.post("/api/run/stop", headers=CHANGE)
            await asyncio.sleep(1)
            self.assertTrue((await self.run_state())["active"])
            r = await self.client.post("/api/run/kill", headers=CHANGE)
            self.assertEqual(r.status, 200, await r.text())
            await self.wait(self.ended, 20, "the end after Kill")
            last = (await self.run_state())["last"]
            self.assertEqual((last["phase"], last["killed_by"]), ("failed", "oper1"))
            with open(os.path.join(run_dir, "run.json"), encoding="utf-8") as f:
                summary = json.load(f)
            self.assertEqual(summary["errors"][0], "the DAQ program was ended by signal 9 (Kill)")
            self.assertFalse(runs_module.pid_runs(daq, runs_module.DAQ_MARKER))
        finally:
            runs_module.KILL_AFTER_S = old
            if watchdog is not None:                                     # the watchdog and its sleep
                try:
                    os.killpg(watchdog.pid, signal.SIGKILL)
                except OSError:
                    pass
                watchdog.wait()


class RestartTests(WebTestCase):
    duration = 6

    async def test_restart_during_a_run(self):
        """The server stops during a run: the run goes on, and the next server follows it to its end."""
        await self.login("oper1")
        run_dir = await self.start_run("before the restart")
        await self.wait(self.running, 15, "the run to go")
        await self.client.close()
        self.client = await self.start_server()
        self.assertTrue(self.station.runs.active is not None and self.station.runs.active.reattached)
        await self.wait(self.ended, 40, "the end of the run under the new server")
        with open(os.path.join(run_dir, "run.json"), encoding="utf-8") as f:
            summary = json.load(f)
        self.assertEqual((summary["phase"], summary["note"]), ("finished", "before the restart"))


class BoardCheckTests(WebTestCase):
    async def checked(self):
        b = (await (await self.client.get("/api/state")).json())["boards"]
        return not b["running"] and b["checked_at"]

    async def test_check_boards(self):
        await self.login("oper1")
        r = await self.client.post("/api/boards/check", headers=CHANGE)
        self.assertEqual(r.status, 200, await r.text())
        await self.wait(self.checked, 30, "the board check")
        b = (await (await self.client.get("/api/state")).json())["boards"]
        self.assertTrue(b["simulator"])
        got = {x["name"]: x for x in b["results"]}
        self.assertTrue(all(x["ok"] for x in got.values()), got)
        facts = {n: x["facts"] for n, x in got.items()}
        self.assertEqual((facts["b0"]["model"], facts["b0"]["channels"], facts["b0"]["family"]), ("V1725", 16, "725"))
        self.assertEqual((facts["b1"]["model"], facts["b1"]["adc_bits"], facts["b1"]["firmware"]),
                         ("V1730", 14, "waveform recording"))
        self.assertEqual([(got[n]["uri"], got[n]["stale"]) for n in ("b0", "b1")],
                         [("USB 0 0x32100000", False), ("USB 0 0x32120000", False)])
        tree = await (await self.client.get("/api/boards/tree", params={"name": "b1"})).json()
        rows = {row["address"]: row for row in tree["rows"]}
        self.assertEqual((rows["0x8104"]["name"], isinstance(rows["0x8104"]["value"], int)), ("Acquisition Status", True))
        self.assertEqual(rows["0x8104"]["hex"], f"0x{rows['0x8104']['value']:08X}")
        self.assertEqual(rows["0x1F98"]["name"], "DC Offset (ch15)")       # every channel's registers
        self.assertEqual(rows["0xF030"]["value"], 0xC0)                    # the configuration ROM: a V1730
        self.assertEqual(tree["facts"]["model"], "V1730")
        self.assertEqual((await self.client.get("/api/boards/tree", params={"name": "zz"})).status, 404)
        self.assertEqual((await self.client.get("/api/boards/tree", params={"name": "../users"})).status, 400)
        self.station.cfg.board("b1").vme_base = 0x32130000               # moved since the check: its answer is old
        b = (await (await self.client.get("/api/state")).json())["boards"]
        self.assertEqual([x["stale"] for x in b["results"]], [False, True])
        self.station.cfg.board("b1").vme_base = 0x32120000
        # not during a run
        await self.start_run()
        r = await self.client.post("/api/boards/check", headers=CHANGE)
        self.assertEqual(r.status, 409)
        await self.wait(self.ended, 30, "the end of the run")

    async def test_send_to_boards(self):
        """Send to boards: every board switched on is reset and gets the configuration being edited, now; a board
        that refuses a call says which; not during a run, and a run does not start while it goes."""
        await self.login("oper1")
        r = await self.client.post("/api/boards/apply", headers=CHANGE)
        self.assertEqual(r.status, 200, await r.text())
        res = await r.json()
        self.assertTrue(res["simulator"])
        got = {b["name"]: b for b in res["results"]}
        self.assertEqual(sorted(got), ["b0", "b1"])
        self.assertTrue(all(b["ok"] and b["sent"] > 5 and not b["warnings"] for b in got.values()), got)
        self.assertEqual([(got[n]["record_length"], got[n]["post_trigger"]) for n in ("b0", "b1")], [(200, 75), (300, 50)])
        self.assertEqual(sorted(got["b1"]["thresholds"]), ["0", "1", "2", "3"])     # BASELINE_LEVEL: from the baselines
        self.assertEqual(self.station.activity_log[-1]["action"], "sent the configuration to the boards")
        # what the page has now (not the file): b1 off -> only b0; a refused call fails that board
        self.station.cfg.board("b1").enabled = False
        self.station.settings.simulator_options = self.options + " --fail call:b0:SetChannelEnableMask"
        res = await (await self.client.post("/api/boards/apply", headers=CHANGE)).json()
        self.assertEqual([(b["name"], b["ok"]) for b in res["results"]], [("b0", False)])
        self.assertRegex(res["results"][0]["error"], r"refused SetChannelEnableMask\(0x000F\)")
        self.station.cfg.board("b0").enabled = False
        r = await self.client.post("/api/boards/apply", headers=CHANGE)
        self.assertEqual(r.status, 400)                                  # the configuration has errors
        self.assertIn("every board is switched off", await r.text())
        self.station.cfg.board("b0").enabled = self.station.cfg.board("b1").enabled = True
        self.station.settings.simulator_options = self.options
        # a run does not start while the boards are busy; Send to boards is refused during a run
        self.station.boards.param_busy = True
        r = await self.client.post("/api/run/start", json={}, headers=CHANGE)
        self.assertEqual(r.status, 409)
        self.assertIn("busy", await r.text())
        self.station.boards.param_busy = False
        await self.start_run()
        r = await self.client.post("/api/boards/apply", headers=CHANGE)
        self.assertEqual(r.status, 409)
        await self.wait(self.ended, 30, "the end of the run")

    async def test_manual_controller(self):
        """The manual controller of the Boards tool: read or write one register of an idle board (its address in hex,
        a multiple of 4, at most FFFC; the value in hex, 32 bits), or send it a command; anything else is refused
        before the DAQ program is started; a board that refuses, or cannot be opened, says so."""
        await self.login("oper1")

        async def reg(**body):
            r = await self.client.post("/api/boards/param", json=body, headers=CHANGE)
            return r.status, await r.json()
        status, res = await reg(board="b1", action="read", path="8104")
        self.assertEqual((status, res["ok"], res["address"], res["simulator"]), (200, True, 0x8104, True), res)
        self.assertEqual(res["hex"], f"0x{res['value']:08X}")
        status, res = await reg(board="b1", action="write", path="0x1070", value="2A")
        self.assertEqual((status, res["ok"], res["value"], res["hex"]), (200, True, 0x2A, "0x0000002A"), res)
        for command in ("SendSWtrigger", "ClearData", "Calibrate", "ClockSync", "Reset"):
            status, res = await reg(board="b0", action="cmd", path=command)
            self.assertEqual((status, res["ok"], res.get("command")), (200, True, command), res)
        self.assertEqual(self.station.activity_log[-1]["detail"], "b0: command Reset: ok")
        self.assertEqual([e["detail"] for e in self.station.activity_log if e["action"] == "manual controller"][0],
                         "b1: register 0x1070 = 2A: ok")                  # a read is not logged
        logged = len(self.station.activity_log)
        with mock.patch("asyncio.create_subprocess_exec", side_effect=AssertionError("started")) as started:
            for bad in ({"action": "read", "path": "/etc/passwd"}, {"action": "read", "path": "8105"},
                        {"action": "read", "path": "10000"}, {"action": "read", "path": "zz"}, {"action": "read", "path": ""},
                        {"action": "write", "path": "8170"}, {"action": "write", "path": "8170", "value": "zz"},
                        {"action": "write", "path": "8170", "value": "123456789"}, {"action": "cmd", "path": "a;b"},
                        {"action": "cmd", "path": "SelfDestruct"}, {"action": "get", "path": "8104"}):
                status, res = await reg(board="b1", **bad)
                self.assertEqual(status, 400, (bad, res))
            status, res = await reg(board="zz", action="read", path="8104")
            self.assertEqual(status, 409)                                # no such board in the configuration
        self.assertFalse(started.called)
        self.assertEqual(len(self.station.activity_log), logged)
        self.assertFalse(self.station.boards.param_busy)
        self.station.settings.simulator_options = self.options + " --fail call:b1:SendSWtrigger --fail open:b0"
        status, res = await reg(board="b1", action="cmd", path="SendSWtrigger")
        self.assertEqual((status, res["ok"]), (200, False))
        self.assertIn("simulated refusal", res["error"])
        status, res = await reg(board="b0", action="read", path="8104")
        self.assertEqual((status, res["ok"]), (200, False))
        self.assertIn("cannot open the board at USB 0 0x32100000", res["error"])

    async def test_caen_libraries_are_only_looked_for(self):
        """The Settings page says which CAEN libraries the DAQ program would find (CAENDigitizer, CAENComm, CAENVMELib:
        in the folder given, else the system's folders); the server never loads them. (No test checks real boards
        without the simulator: this computer has the libraries, and may have the boards.)"""
        await self.login("admin1")
        libs = os.path.join(self.root, "libs")
        os.makedirs(libs)
        os.chmod(libs, 0o755)
        r = await self.client.put("/api/settings", json={"changes": {"caen_lib_dir": libs}}, headers=CHANGE)
        self.assertEqual(r.status, 200, await r.text())
        s = await r.json()
        self.assertEqual(s["caen_libs"], {"libCAENDigitizer.so": False, "libCAENComm.so": False, "libCAENVME.so": False})
        with open(os.path.join(libs, "libCAENDigitizer.so"), "w") as f:
            f.write("not a library")
        s = await (await self.client.get("/api/settings")).json()
        self.assertEqual(s["caen_libs"]["libCAENDigitizer.so"], os.path.join(libs, "libCAENDigitizer.so"))
        self.assertEqual(self.station.settings.lib_env()["LD_LIBRARY_PATH"].split(":")[0], libs)
        self.assertTrue(s["values"]["use_simulator"])


class ConfigTests(WebTestCase):
    async def test_note_save_open_new(self):
        await self.login("oper1")
        r = await self.client.put("/api/note", json={"note": NOTE}, headers=CHANGE)
        self.assertEqual((await r.json())["note"], NOTE)
        path = os.path.join(self.root, "saved.json")
        r = await self.client.post("/api/config/save", json={"path": path}, headers=CHANGE)
        self.assertEqual(r.status, 200, await r.text())
        cfg, note = C.load_config(path)
        self.assertEqual((note, len(cfg.boards)), (NOTE, 2))
        r = await self.client.post("/api/config/save", json={"path": os.path.join(self.root, "x.conf")}, headers=CHANGE)
        self.assertEqual(r.status, 400)                                  # a configuration is a .json file
        r = await self.client.post("/api/config/new", headers=CHANGE)
        new = await r.json()
        self.assertTrue(new["dirty"])
        self.assertEqual([(b["name"], len(b["channels"]), b["vme_base"]) for b in new["config"]["boards"]],
                         [("b426", 16, 0x04260000), ("b488", 16, 0x32100000), ("b421", 16, 0x32120000)])   # the lab's setup
        self.assertEqual(([p["role"] for p in new["plans"]], [b["address"] for b in new["boards"]]),
                         (["master", "middle", "last"], ["USB 0 0x04260000", "USB 0 0x32100000", "USB 0 0x32120000"]))
        self.assertEqual((new["config"]["trigger"]["setup"], [b["self_trigger"] for b in new["boards"]]),
                         ("software", [False, False, False]))            # pedestals: software triggers to each board
        r = await self.client.post("/api/config/open", json={"path": path}, headers=CHANGE)
        payload = await r.json()
        self.assertEqual((payload["note"], payload["dirty"], payload["path"]), (NOTE, False, path))
        self.assertEqual(len(payload["plans"]), 2)
        self.assertEqual([p["role"] for p in payload["plans"]], ["master", "last"])
        self.assertEqual(payload["plans"][0]["trigger"]["start"], "command")
        self.assertEqual(payload["plans"][1]["trigger"]["start"], "sin")   # b1 runs while its S-IN is high
        # edits survive a server restart (they are kept in the state folder)
        cfg = payload["config"]
        cfg["boards"][0]["record_length"] = 2000
        await self.client.put("/api/config", json={"config": cfg}, headers=CHANGE)
        await self.client.close()
        self.client = await self.start_server()
        self.assertEqual(self.station.cfg.boards[0].record_length, 2000)

    async def test_wavedump_import_and_export(self):
        """WaveDump's configuration files: one read into a board of the configuration (its settings replace the
        board's, the ones it lacks stay; what it has that a 725/730 does not use is noted), as a new board, or from a
        file on the server; a board written as one (a download), which reads back as the same board."""
        await self.login("oper1")

        async def take(body):
            r = await self.client.post("/api/config/wavedump/import", json=body, headers=CHANGE)
            return r.status, await r.json()
        status, res = await take({"board": "b1", "text": WAVEDUMP_TEXT})
        self.assertEqual(status, 200, res)
        self.assertTrue(res["dirty"])
        notes = " | ".join(res["notes"])
        self.assertIn("GNUPLOT_PATH not used", notes)
        self.assertIn("DRS4_FREQUENCY not used", notes)
        b1 = self.station.cfg.board("b1")
        self.assertEqual((b1.model, b1.vme_base, b1.record_length, b1.post_trigger, b1.external_trigger, b1.fpio_level,
                          b1.output_format, b1.output_header, b1.registers),
                         ("V1730", 0x32120000, 520, 60, "DISABLED", "TTL", "BINARY", True, [[0x1070, 0x10, 0xFF]]))
        chans = b1.channels
        self.assertEqual([(c.enabled, c.polarity, c.trigger) for c in chans[:4]],
                         [(True, "NEGATIVE", "ACQUISITION_ONLY"), (False, "NEGATIVE", "DISABLED"),
                          (True, "NEGATIVE", "DISABLED"), (True, "NEGATIVE", "DISABLED")])
        self.assertEqual([(c.baseline, c.baseline_level, c.threshold) for c in chans[:3]], [("level", 80.0, 150)] * 3)
        self.assertEqual((chans[3].baseline, chans[3].dc_offset, chans[3].threshold), ("offset", -20.0, 5000))
        self.assertEqual(self.station.cfg.board("b0").record_length, 200)     # another board: as it was
        self.assertEqual(self.station.activity_log[-1]["detail"], "pasted text into b1")
        # as a new board: named, or the next free bN
        status, res = await take({"name": "spare", "text": WAVEDUMP_TEXT})
        self.assertEqual(status, 200, res)
        status, res = await take({"text": "RECORD_LENGTH 1000\n"})
        self.assertEqual([b["name"] for b in res["config"]["boards"]], ["b0", "b1", "spare", "b2"])
        self.assertEqual(self.station.cfg.board("spare").record_length, 520)
        # from a file on the server
        path = os.path.join(self.root, "pedestal_slot3.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("[COMMON]\nOPEN USB 0 32100000\nRECORD_LENGTH  200\nPOST_TRIGGER  80\n")
        status, res = await take({"board": "b0", "path": path})
        self.assertEqual(status, 200, res)
        self.assertEqual(self.station.cfg.board("b0").post_trigger, 80)
        self.assertEqual(self.station.activity_log[-1]["detail"], f"{path} into b0")
        # refused
        big = os.path.join(self.root, "big.txt")
        with open(big, "w", encoding="utf-8") as f:
            f.write("RECORD_LENGTH 100\n" + "#" * (1 << 20))
        before = C.to_dict(self.station.cfg)
        for body, code, why in (({"board": "b0", "text": "hello world\n"}, 400, "sets nothing"),
                                ({"board": "b0", "text": "# only a comment\n[COMMON]\n"}, 400, "sets nothing"),
                                ({"board": "b0", "text": "RECORD_LENGTH 100\n" + "#" * (1 << 20)}, 400, "1 MB"),
                                ({"board": "b0", "path": big}, 400, "1 MB"),
                                ({"board": "zz", "text": WAVEDUMP_TEXT}, 400, "no board zz"),
                                ({"board": "b0", "path": os.path.join(self.root, "missing.txt")}, 404, "not a file"),
                                ({"board": "b0", "path": self.root}, 404, "not a file"),
                                ({"name": "b0", "text": WAVEDUMP_TEXT}, 400, "cannot be the new board's name"),
                                ({"name": "../x", "text": WAVEDUMP_TEXT}, 400, "cannot be the new board's name"),
                                ({"board": 5, "text": WAVEDUMP_TEXT}, 400, "board must be text"),
                                ({"board": "b0"}, 400, "give the text"), ({"board": "b0", "text": 5}, 400, "give the text")):
            status, res = await take(body)
            self.assertEqual(status, code, (str(body)[:80], res))
            self.assertIn(why, res["error"])
        self.assertEqual(C.to_dict(self.station.cfg), before)            # nothing changed
        # a board as WaveDump's file, and back
        r = await self.client.get("/api/config/wavedump/export", params={"board": "b1"})
        text = await r.text()
        self.assertEqual((r.status, r.content_type), (200, "text/plain"), text)
        self.assertIn('filename="b1_wavedump.txt"', r.headers["Content-Disposition"])
        self.assertIn("[COMMON]\n", text)
        self.assertIn("OPEN USB 0 0x32120000\n", text)
        self.assertIn("WRITE_REGISTER  1070 10 FF\n", text)
        self.assertIn("[3]\nENABLE_INPUT  YES\nPULSE_POLARITY  NEGATIVE\nDC_OFFSET  -20\nTRIGGER_THRESHOLD  5000\n", text)
        status, res = await take({"name": "copy", "text": text})
        self.assertEqual((status, res["notes"]), (200, []), res)

        def as_wavedump(b):                 # every setting a WaveDump file holds
            return (b.link, b.link_num, b.node, b.vme_base, b.record_length, b.post_trigger, b.external_trigger,
                    b.fpio_level, b.output_format, b.output_header, b.test_pattern, b.max_events_blt,
                    b.startup_calibration, b.registers,
                    [(c.enabled, c.polarity, c.baseline, c.baseline_level if c.baseline == "level" else c.dc_offset,
                      c.threshold, c.trigger) for c in b.channels])
        self.assertEqual(as_wavedump(self.station.cfg.board("copy")), as_wavedump(self.station.cfg.board("b1")))
        for name in ("zz", "../users", ""):
            r = await self.client.get("/api/config/wavedump/export", params={"board": name})
            self.assertEqual(r.status, 404, name)


class BrowseTests(WebTestCase):
    async def test_simulator_options_setting(self):
        """The simulator's options (Settings): only what the simulator takes (its failures for tests included), and a
        run, a board check and Send to boards get them as they are."""
        await self.login("oper1")
        for bad in ("--generator staircase", "--fail nostop:b1", "--rate -1", "--share 2", "--rate x", "'"):
            r = await self.client.put("/api/settings", json={"changes": {"simulator_options": bad}}, headers=CHANGE)
            self.assertEqual(r.status, 400, bad)
        r = await self.client.put("/api/settings", json={"changes": {"simulator_pulses": "staircase"}}, headers=CHANGE)
        self.assertEqual(r.status, 400)                                  # not a setting of V17webDAQ
        options = "--rate 50 --seed 7 --fail hot:b1 --fail dead:b0:3"
        r = await self.client.put("/api/settings", json={"changes": {"simulator_options": options}}, headers=CHANGE)
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual(self.station.settings.sim_options(), options)
        s = await (await self.client.get("/api/settings")).json()
        self.assertEqual((s["values"]["simulator_options"], s["choices"]), (options, {}))
        self.assertNotIn("simulator_pulses", s["kinds"])

    async def test_default_folder_of_the_choosers(self):
        """Every file chooser opens at ~/V17webDAQ_data when it is there and a data folder; else where it did before."""
        await self.login("oper1")
        data = os.path.realpath(os.path.join(self.root, "data"))
        old = C.DEFAULT_DATA_DIR
        C.DEFAULT_DATA_DIR = os.path.join(self.root, "not_there")
        try:
            s = await (await self.client.get("/api/settings")).json()
            self.assertEqual(s["default_folder"], "")
            C.DEFAULT_DATA_DIR = data                                    # as if ~/V17webDAQ_data were this one
            s = await (await self.client.get("/api/settings")).json()
            self.assertEqual(s["default_folder"], data)
            b = await (await self.client.get("/api/browse")).json()
            self.assertEqual(b["folder"], data)
            f = await (await self.client.get("/api/files/list")).json()
            self.assertEqual(f["folder"], data)
            C.DEFAULT_DATA_DIR = os.path.join(self.root, "runs_or_else")
            os.makedirs(C.DEFAULT_DATA_DIR)                              # there, but not a data folder
            s = await (await self.client.get("/api/settings")).json()
            self.assertEqual(s["default_folder"], "")
            b = await (await self.client.get("/api/browse")).json()
            self.assertEqual(b["folder"], os.path.realpath(self.root))  # the configuration's folder, as before
        finally:
            C.DEFAULT_DATA_DIR = old

    async def test_default_configuration_file(self):
        """The configuration file of the settings is not there yet (the default, ~/V17webDAQ_data/v17webdaq.json, on a
        new computer): the server starts with the lab's setup, and Save writes it there."""
        home = os.path.expanduser("~")
        self.assertEqual(ServerSettings().config_file, "~/V17webDAQ_data/v17webdaq.json")
        self.assertEqual(ServerSettings().data_dirs, ["~/V17webDAQ_data"])
        self.assertEqual(ServerSettings().data_folders(), [os.path.join(home, "V17webDAQ_data")])
        self.assertEqual(ServerSettings().runs_folder(), os.path.join(home, "V17webDAQ_data"))       # the save folder
        self.assertEqual(ServerSettings(runs_dir="").runs_folder(), os.path.join(home, "V17webDAQ_data"))
        self.assertEqual(ServerSettings(runs_dir="x").runs_folder(), os.path.join(home, "x"))
        self.assertEqual(C.RunSettings().data_dir, "~/V17webDAQ_data")
        missing = os.path.join(self.root, "nas", "v17webdaq.json")
        os.makedirs(os.path.dirname(missing))
        save_settings(ServerSettings(config_file=missing, use_simulator=True, runs_dir=os.path.join(self.root, "runs")))
        if os.path.exists(self.station._draft_file()):
            os.remove(self.station._draft_file())
        st = Station()
        try:
            self.assertEqual((st.cfg_path, st.cfg_dirty), (missing, True))
            self.assertEqual([b.name for b in st.cfg.boards], ["b426", "b488", "b421"])
            st.save_config(None, "admin1")
        finally:
            st.folders.close()
        cfg, _ = C.load_config(missing)
        self.assertEqual((len(cfg.boards[0].channels), cfg.boards[0].vme_base, cfg.trigger.software_rate_hz),
                         (16, 0x04260000, 10.0))

    async def test_choosers(self):
        await self.login("oper1")
        r = await self.client.get("/api/browse", params={"dir": self.root})
        data = await r.json()
        self.assertIn("test.json", [e["name"] for e in data["entries"]])
        self.assertIn("computer", [p["label"] for p in data["places"]])
        await self.login("view1")
        self.assertEqual((await self.client.get("/api/browse", params={"dir": "/"})).status, 403)
        r = await self.client.get("/api/files/list", params={"dir": os.path.join(self.root, "data")})
        self.assertEqual(r.status, 200)
        self.assertEqual((await self.client.get("/api/files/list", params={"dir": "/"})).status, 403)


class CommandLineTests(unittest.TestCase):
    def test_user_commands(self):
        state = os.path.abspath(os.path.join(TMP, "web", "cli_state"))
        shutil.rmtree(state, ignore_errors=True)
        env = dict(os.environ, XDG_STATE_HOME=state, PYTHONPATH=str(PROJECT / "src"))
        p = subprocess.run([sys.executable, "-m", "v17webdaq.web", "user", "add", "carol", "--role", "operator",
                            "--password-stdin"], input="a long password\n", capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        p = subprocess.run([sys.executable, "-m", "v17webdaq.web", "user", "list"], capture_output=True, text=True, env=env)
        self.assertIn("carol", p.stdout)
        p = subprocess.run([sys.executable, "-m", "v17webdaq.web", "--version"], capture_output=True, text=True, env=env)
        self.assertIn("V17webDAQ web v", p.stdout)


def plan_reasons(cfg: C.DaqConfig) -> set:
    """Every reason of "What this board gets" as the page translates it (its template with {holes} when it has
    numbers, else the text itself) and every run step of the boards of cfg, in every trigger setup, clock, start,
    software target and external cabling."""
    out = set()
    for setup in C.SETUPS:
        for clock in C.CLOCKS:
            for start in C.STARTS:
                for target in C.SOFTWARE_TARGETS:
                    for cabling in C.EXTERNAL_CABLINGS:
                        cfg.trigger.setup, cfg.run.clock, cfg.run.start = setup, clock, start
                        cfg.trigger.software_target, cfg.trigger.external_cabling = target, cabling
                        for k in range(len(cfg.active())):
                            out |= {s.why_template or s.why for s in C.plan(cfg, k) if s.why}
                            out |= set(C.run_steps(cfg, k))
    return out


def reason_configs() -> tuple[C.DaqConfig, C.DaqConfig]:
    """Two versions of the lab's setup with every kind of setting (both polarities, BASELINE_LEVEL and DC_OFFSET, the
    channel triggers' modes, a test pattern, a register, an S version, a run delay) that differ in every number
    (levels, thresholds, offsets, lengths, the channels that trigger, the delays): a reason with numbers but without a
    template would show up as two texts that have no translation."""
    out = []
    for shift, level, thr, off, length, delay in ((0, 50.0, 100, 10.0, 200, None), (8, 30.0, 250, -5.0, 520, 7)):
        cfg = C.lab_setup()
        a, b, c = cfg.boards
        for k, mode in ((0, "ACQUISITION_ONLY"), (1, "ACQUISITION_ONLY"), (4, "ACQUISITION_AND_TRGOUT"), (6, "TRGOUT_ONLY")):
            a.channels[k + shift].trigger = mode
        for board in cfg.boards:
            board.record_length, board.run_delay = length, delay
            for ch in board.channels:
                ch.baseline_level, ch.threshold, ch.dc_offset = level, thr, off
        b.channels[2].baseline, b.channels[3].polarity = "offset", "NEGATIVE"
        c.test_pattern, c.startup_calibration, c.model = True, False, "V1730S"
        c.registers = [[0x1070 + 4 * shift, 16 + shift, 0xFFFFFFFF], [0x8000, 0x10, 0x10]]
        cfg.trigger.software_rate_hz = 10.0
        out.append(cfg)
    return out[0], out[1]


class PageTests(WebTestCase):
    async def test_page_files(self):
        r = await self.client.get("/")
        html = await r.text()
        self.assertEqual(r.status, 200)
        self.assertIn("V17webDAQ", html)
        self.assertNotIn("{{version}}", html)
        self.assertIn("default-src 'self'", r.headers["Content-Security-Policy"])
        for src in re.findall(r'(?:src|href)="(/static/[^"?]+)', html):
            self.assertEqual((await self.client.get(src)).status, 200, src)
        js = glob.glob(str(STATIC / "js" / "**" / "*.js"), recursive=True)
        imports = set()
        for path in js:
            for m in re.findall(r'from "(\.{1,2}/[^"]+)"', open(path, encoding="utf-8").read()):
                imports.add(os.path.normpath(os.path.join(os.path.dirname(path), m)))
        self.assertEqual(sorted(p for p in imports if not os.path.isfile(p)), [])      # every module exists

    def test_translated_texts(self):
        """Every text of the page that goes through t() or is marked T() has a Chinese and a Japanese translation
        with the same {values}, and so has every word the server sends for the page to show (states, statuses,
        roles, how a board ended, the sync check's reasons, the reasons of "What this board gets": their templates
        where they have numbers, and the run's steps)."""
        js = "".join(p.read_text(encoding="utf-8") for p in (STATIC / "js").rglob("*.js"))
        langs = {}
        for name in ("zh", "ja"):                                       # Chinese and Japanese
            with open(STATIC / "i18n" / f"{name}.json", encoding="utf-8") as f:
                langs[name] = json.load(f)
        used = {text.replace("\\'", "'").replace('\\"', '"')
                for _, text in re.findall(r"""\b[tT]\(\s*(["'])((?:\\.|(?!\1).)*)\1""", js)}
        from v17webdaq.web.accounts import ROLES
        used |= set(ROLES) | {"data", "runs", "home", "configuration", "CAEN libraries", "computer"}     # chooser places
        used |= {"ok", "failed", "mismatch", "cancelled", "exists", "skipped"}                          # conversions
        server = "".join(p.read_text(encoding="utf-8") for p in STATIC.parent.glob("*.py"))
        actions = set(re.findall(r"""\.activity\(\s*[^,()]+,\s*"([^"]*)\"""", server))                # the activity log
        self.assertGreater(len(actions), 30)
        used |= actions | {f"run ended: {phase}" for phase in ("finished", "failed")}
        used |= {"drained", "time-out", "error"}                                                        # how a board ended
        used |= {"not read out", "no event", "not in this event", "no such board"}                       # combined view
        from v17webdaq.core.models import MODELS
        used |= {m.text for m in MODELS.values()}                                                        # the models
        used |= {"one board", "each board triggers by itself"}                                           # sync check
        for cfg in reason_configs():                                     # "What this board gets", the run's steps
            used |= plan_reasons(cfg)
            cfg.boards = cfg.boards[:1]                                  # one board alone
            used |= plan_reasons(cfg)
        holes = re.compile(r"\{(\w+)\}")
        for name, texts in langs.items():
            missing = sorted(text for text in used if text not in texts)
            self.assertEqual(missing, [], name)
            unused = sorted(k for k in texts if k not in used)
            self.assertLess(len(unused), 40, (name, unused))             # old texts do not pile up
            wrong = [k for k, v in texts.items() if sorted(holes.findall(k)) != sorted(holes.findall(v))]
            self.assertEqual(wrong, [], name)                            # every {value} in its place


if __name__ == "__main__":
    unittest.main()
