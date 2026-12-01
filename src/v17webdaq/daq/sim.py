"""A simulated crate of 725/730 boards with the waveform recording firmware, to run V17webDAQ without hardware (the
simulator of the Settings page, and the tests).

Each simulated board takes the CAENDigitizer calls and registers V17webDAQ uses and keeps them as a real board's
registers would (UM5118 rev. 4); it sends its data in the event format of the real boards (core/rawdata.py), whole
events per block transfer. The boards of a crate share what the cables of the run's setup share (the layout):
  - the clock: a CLK-OUT -> CLK-IN chain (one time for all) or every board on its own oscillator (each runs a few
    ppm off, and starts its time tag at its own start);
  - the trigger cables: TRG-OUT of each board into TRG-IN of the next ("chain"), every TRG-OUT into a logic unit
    whose OR goes into every TRG-IN ("or"), and an external pulser into the first TRG-IN or into every TRG-IN;
  - the start: TRG-OUT as RUN into S-IN of the next board, or one gate into every S-IN (--sin A[:B]).
A pulse takes --hop-ns (the board's run delay step: 32 ns on a 725, 16 ns on a 730) from a TRG-OUT to the next input.
Physics: hits come at random (--rate per second); each hit puts a pulse of about --amplitude counts on each channel
with probability --share, on every board, in the direction of the board's trigger polarity. The external pulser
fires on every hit. A channel's self-trigger fires when its pulse crosses its threshold register; a couple of
channels makes a trigger request by its logic; the board triggers on the OR of the requests whose mode takes them
(ACQ), and sends the ones with EXTOUT on TRG-OUT. A software trigger records the baseline and noise only.
The PLL flag of 0x8104 (bit 7) is latched as UM5118 says: 0 after an unlock until a read (of 0x8104 or 0xEF04)
finds the PLL locked again.
The DC offset moves the baseline (a higher DAC value puts it lower; the DAC range is 5 % wider than the ADC's,
and every channel is off by up to 1 %), so BASELINE_LEVEL has to find it.

Options (a string, as on the Settings page): --rate HZ (20), --share P (0.6), --amplitude COUNTS (1500), --noise SIGMA
(2), --seed N, --ppm PPM (20: how far the oscillators of independent boards run apart, at most), --hop-ns NS,
--sin A[:B] (the S-IN gate of sin_fanout: high from A s after the first board is armed, low from B s), --relock-ms MS
(50: how long a clock sync unlocks the PLL of the board and of the boards after it in the chain), and failures
for the tests: --fail open:NAME, read:NAME:N (the N-th ReadData fails), pll:NAME (the PLL never locks), pll:NAME:sync
(it loses its lock at the clock sync and does not get it back: a CLK-IN cable pulled),
clock:NAME:int|ext (the clock source the board reports), call:NAME:FUNCTION (the board refuses that call),
full:NAME (its memory holds 2 events, so it loses triggers), dead:NAME:CH (a channel reads 0), hot:NAME (70 °C).
"""

from __future__ import annotations

import argparse
import heapq
import shlex
import threading
import time
import zlib

import numpy as np

from v17webdaq.core import config as C
from v17webdaq.core import models, rawdata
from v17webdaq.daq.boards import BoardError

TTT_S = rawdata.TIMESTAMP_NS * 1e-9
SW, SIN_MODE, FIRST = 0, 1, 2               # CAEN_DGTZ_AcqMode_t
ACQ, EXTOUT = 1, 2                          # the bits of CAEN_DGTZ_TriggerMode_t (3 = both)
VERSION_CODES = {"V1725": 0xF0, "V1725B": 0xF1, "V1725C": 0xF2, "V1725D": 0xF3, "V1725S": 0xF4, "V1725BS": 0xF5,
                 "V1730": 0xC0, "V1730B": 0xC1, "V1730C": 0xC2, "V1730D": 0xC3, "V1730S": 0xC4, "V1730BS": 0xC5}
FORM_CODES = {"V": 0, "VX": 1, "DT": 2, "N": 3}


def parse_options(text: str) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="simulator", add_help=False, exit_on_error=False)
    ap.add_argument("--rate", type=float, default=20.0)
    ap.add_argument("--share", type=float, default=0.6)
    ap.add_argument("--amplitude", type=float, default=1500.0)
    ap.add_argument("--noise", type=float, default=2.0)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--ppm", type=float, default=20.0)
    ap.add_argument("--hop-ns", type=float, default=None)
    ap.add_argument("--relock-ms", type=float, default=50.0)
    ap.add_argument("--sin", default="")
    ap.add_argument("--fail", action="append", default=[])
    try:
        args, rest = ap.parse_known_args(shlex.split(text or ""))
    except (argparse.ArgumentError, ValueError) as err:
        raise ValueError(f"simulator options: {err}") from None
    if rest:
        raise ValueError(f"simulator options: not known: {' '.join(rest)}")
    if not 0 <= args.relock_ms <= 10000:
        raise ValueError("simulator options: --relock-ms 0-10000")
    if not 0 <= args.rate <= 1e5 or not 0 <= args.share <= 1 or args.noise < 0 or args.amplitude < 0:
        raise ValueError("simulator options: --rate 0-100000, --share 0-1, --noise and --amplitude 0 or more")
    for f in args.fail:
        kind = f.split(":", 1)[0]
        if kind not in ("open", "read", "pll", "clock", "call", "full", "dead", "hot"):
            raise ValueError(f"simulator options: --fail {f}: not a failure the simulator knows")
    return args


def layout_of(cfg: C.DaqConfig) -> dict:
    """The cables of the run's configuration, for Crate."""
    t, r = cfg.trigger, cfg.run
    n = len(cfg.active())
    chain = C.chained_trigger(cfg) or (r.start == "first_trigger" and n > 1)
    return {"clock": r.clock if n > 1 else "independent", "trg_chain": chain and r.start != "sin_chain",
            "or_unit": t.setup == "logic_or", "ext": ("first" if t.external_cabling == "chain" and n > 1 else "all")
            if t.setup == "external" else "none", "sin": {"sin_chain": "chain", "sin_fanout": "fanout"}.get(r.start, "none")}


class SimBoard:
    """One simulated board."""

    def __init__(self, crate: "Crate", k: int, b: C.Board):
        self.crate, self.k, self.cfg = crate, k, b
        self.name = b.name
        self.model_name = b.model.upper()
        self.facts = models.model(b.model) or models.MODELS["725"]
        self.n_ch = len(b.channels) or models.usual_channels(b.model)
        self.closed = False
        seed = zlib.crc32(b.name.encode()) ^ crate.args.seed
        self.rng = np.random.default_rng(seed)
        self.dac_error = self.rng.uniform(-0.01, 0.01, self.n_ch)       # every channel's baseline is a little off
        self.ppm = 0.0 if crate.layout["clock"] == "chain" else float(self.rng.uniform(-1, 1) * crate.args.ppm)
        self.fails = {}
        for f in crate.args.fail:
            parts = f.split(":")
            if len(parts) >= 2 and parts[1] == b.name:
                self.fails.setdefault(parts[0], []).append(parts[2:] if len(parts) > 2 else [])
        self.reads = 0
        self.unlock_until, self.unlock_latched, self.syncs = 0.0, False, 0     # the PLL (not changed by a Reset)
        self.reset()

    # ---- the board's state ----
    def reset(self) -> None:
        n = self.n_ch
        self.record_length = 1000
        self.post_trigger = 50
        self.io_level = 0
        self.max_blt = 1023
        self.acq_mode = SW
        self.ext_mode = ACQ
        self.sw_mode = ACQ | EXTOUT                 # the default of 0x810C/0x8110 bit 31: both
        self.ch_mask = 0
        self.dac = [0] * n
        self.thr = [0] * n
        self.couple_mode = [0] * (n // 2)
        self.couple_mask = [0] * (n // 2)
        self.config = 0x10                          # 0x8000: bit 4 must be 1
        self.front = 0                              # 0x811C
        self.run_delay = 0
        self.regs: dict[int, int] = {}
        self.armed = False                          # bit 2 of 0x8100
        self.running = False
        self.t0 = None                              # crate time of the run's start (the time tag's zero)
        self.counter = 0
        self.events: list[bytes] = []
        self.lost = 0
        self.last_trigger_t = -1.0
        self.calibrated = True
        self.synced = self.crate.layout["clock"] != "chain"
        self.temp = 38.0 + 2 * self.k
        self.start_pending = None                   # a start signal on its way (crate time)

    @property
    def ettt(self) -> bool:
        return (self.front >> 21) & 0x3 == 0b10

    @property
    def run_out(self) -> bool:
        """TRG-OUT carries this board's RUN (0x811C bits 17-16 = 01, 19-18 = 00, 20 = 0)."""
        return (self.front >> 16) & 0x1F == 0b00001

    @property
    def negative(self) -> bool:
        return bool(self.config >> 6 & 1)

    def capacity(self) -> int:
        if "full" in self.fails:
            return 2
        buffers = 1
        while buffers < 1024 and (self.facts.memory_samples + 10) // (buffers * 2) >= self.record_length + 10:
            buffers *= 2
        return buffers

    def baseline(self, c: int) -> float:
        f = 1.025 - 1.05 * self.dac[c] / C.DAC_MAX + self.dac_error[c]
        return min(self.facts.adc_max, max(0.0, f * self.facts.adc_max))

    def clock_external(self) -> bool:
        for p in self.fails.get("clock", []):
            if p:
                return p[0] == "ext"
        return self.crate.layout["clock"] == "chain" and self.k > 0

    def pll_ok(self) -> bool:
        """Locked now: never with pll:NAME, not from the clock sync on with pll:NAME:sync, and not for --relock-ms
        after a clock sync."""
        for p in self.fails.get("pll", []):
            if not p or (p[0] == "sync" and self.syncs):
                return False
        return time.monotonic() >= self.unlock_until

    def pll_flag_read(self) -> None:
        """A read of 0x8104 or 0xEF04: the latched unlock flag clears once the PLL is locked again."""
        self.unlock_latched = not self.pll_ok()

    # ---- the calls ----
    def _fail_call(self, name: str) -> None:
        for p in self.fails.get("call", []):
            if p and p[0] == name:
                raise BoardError(f"CAEN_DGTZ_{name}: GenericError (-2) (simulated refusal)")

    def _check_open(self):
        if self.closed:
            raise BoardError("InvalidHandle (-5): the board is closed")

    def call(self, name: str, *a) -> None:
        self._check_open()
        self._fail_call(name)
        with self.crate.lock:
            self.crate.advance()
            if name == "Reset":
                self.reset()
            elif name == "SetRecordLength":
                rl = int(a[0])
                if not 2 <= rl <= self.facts.memory_samples:
                    raise BoardError("CAEN_DGTZ_SetRecordLength: InvalidParam (-3)")
                self.record_length = -(-rl // self.facts.record_step) * self.facts.record_step
            elif name == "SetPostTriggerSize":
                if not 0 <= int(a[0]) <= 100:
                    raise BoardError("CAEN_DGTZ_SetPostTriggerSize: InvalidParam (-3)")
                self.post_trigger = int(a[0])
            elif name == "SetIOLevel":
                self.io_level = int(a[0])
                self.front = (self.front & ~1) | (self.io_level & 1)
            elif name == "SetMaxNumEventsBLT":
                self.max_blt = max(1, min(1023, int(a[0])))
            elif name == "SetAcquisitionMode":
                if int(a[0]) not in (SW, SIN_MODE, FIRST):
                    raise BoardError("CAEN_DGTZ_SetAcquisitionMode: InvalidParam (-3)")
                self.acq_mode = int(a[0])
            elif name == "SetExtTriggerInputMode":
                self.ext_mode = int(a[0]) & 3
            elif name == "SetSWTriggerMode":
                self.sw_mode = int(a[0]) & 3
            elif name == "SetChannelEnableMask":
                if self.running:
                    raise BoardError("CAEN_DGTZ_SetChannelEnableMask: the acquisition is running")
                self.ch_mask = int(a[0]) & ((1 << self.n_ch) - 1)
            elif name == "SetChannelDCOffset":
                c, v = int(a[0]), int(a[1])
                if not 0 <= c < self.n_ch or not 0 <= v <= C.DAC_MAX:
                    raise BoardError("CAEN_DGTZ_SetChannelDCOffset: InvalidParam (-3)")
                self.dac[c] = v
            elif name == "SetChannelTriggerThreshold":
                c, v = int(a[0]), int(a[1])
                if not 0 <= c < self.n_ch or not 0 <= v <= self.facts.adc_max:
                    raise BoardError("CAEN_DGTZ_SetChannelTriggerThreshold: InvalidParam (-3)")
                self.thr[c] = v
            elif name == "SetTriggerPolarity":
                self.config = (self.config | 0x40) if int(a[1]) else (self.config & ~0x40)
            elif name == "SetChannelSelfTrigger":
                mode, mask = int(a[0]) & 3, int(a[1])
                for i in range(0, self.n_ch - 1, 2):
                    pair = (mask >> i) & 3
                    if pair:
                        self.couple_mode[i // 2] = mode
                        self.couple_mask[i // 2] = pair
            elif name == "WriteRegister":
                self.write_register(int(a[0]), int(a[1]))
            elif name == "SendSWtrigger":
                self.crate.software_trigger(self)
            elif name == "Calibrate":
                if not models.is_s_version(self.model_name):
                    self.calibrated = True
            elif name == "ClearData":
                self.events.clear()
            elif name == "SWStartAcquisition":
                self.crate.start(self)
            elif name == "SWStopAcquisition":
                self.crate.stop(self)
            else:
                raise BoardError(f"CAEN_DGTZ_{name}: NotYetImplemented (-99) in the simulator")

    def get(self, name: str, *a) -> int:
        self._check_open()
        if name == "GetRecordLength":
            return self.record_length
        if name == "GetPostTriggerSize":
            return self.post_trigger
        if name == "GetChannelDCOffset":
            return self.dac[int(a[0])]
        if name == "GetChannelTriggerThreshold":
            return self.thr[int(a[0])]
        if name == "GetChannelEnableMask":
            return self.ch_mask
        raise BoardError(f"CAEN_DGTZ_{name}: NotYetImplemented (-99) in the simulator")

    def board_info(self) -> dict:
        self._check_open()
        form = models.form(self.model_name) or "V"
        fam = self.facts.family
        return {"model": self.model_name, "model_code": 41 if fam == "725" else 32, "channels": self.n_ch,
                "form_factor": {"V": "VME64", "VX": "VME64X", "DT": "Desktop", "N": "NIM"}[form],
                "family_code": self.facts.family_code, "family": fam, "roc_fw": "04.29 - Build 2526",
                "amc_fw": "00.09 - Build 2614", "serial": 400 + self.k if "serial" not in self.fails else 0,
                "pcb_revision": 4, "adc_bits": 14, "license": "SIMULATED", "library": "simulator"}

    def identify(self) -> dict:
        from v17webdaq.daq.boards import identify
        return identify(self)

    def acq_status(self) -> int:
        v = (int(self.running) << 2) | (int(bool(self.events)) << 3) | (int(len(self.events) >= self.capacity()) << 4)
        v |= int(self.clock_external()) << 5
        locked = self.pll_ok()
        v |= int(locked and not self.unlock_latched) << 7         # latched: an unlock since the last read shows
        v |= int(locked) << 8
        v |= int(self.crate.sin_level(self)) << 15
        if self.temp >= 70:
            v |= (1 << 19) | (1 << 20)
        return v

    def read_register(self, addr: int) -> int:
        self._check_open()
        with self.crate.lock:
            self.crate.advance()
            n = self.n_ch
            if addr == 0x8104:
                v = self.acq_status()
                self.pll_flag_read()
                return v
            if addr == 0x8178:
                return (0 if self.pll_ok() else 1 << 4) | ((1 << 5) if self.temp >= 70 else 0)
            if addr == 0x812C:
                return len(self.events)
            if addr == 0x814C:
                return len(self.events[0]) // 4 if self.events else 0
            if addr == 0x8140:
                return (0x0E if self.facts.family == "725" else 0x0B) | (0x01 << 8) | (n << 16)
            if addr == 0x8124:
                return 0x00000429
            if addr == 0x8000:
                return self.config
            if addr == 0x811C:
                return self.front
            if addr == 0x8170:
                return self.run_delay
            if addr == 0x8100:
                return self.acq_mode | (int(self.armed or self.running) << 2)
            if addr == 0x8120:
                return self.ch_mask
            if addr == 0x8114:
                return self.record_length * self.post_trigger // 100 // self.facts.post_trigger_unit
            if addr == 0x8020:
                return self.record_length // 10
            if addr == 0xEF1C:
                return self.max_blt
            if addr == 0xF030:
                name = self.model_name.replace("VX", "V")
                return VERSION_CODES.get(name, 0xF1 if self.facts.family == "725" else 0xC1)
            if addr == 0xF034:
                return FORM_CODES.get(models.form(self.model_name) or "V", 0)
            if addr == 0xF088:
                return 1
            if addr == 0xEF08:
                return 3 + 2 * self.k
            if addr == 0xEF04:
                self.pll_flag_read()
                return int(bool(self.events))
            if 0x1000 <= addr < 0x1000 + 0x100 * n:
                c, r = (addr - 0x1000) >> 8, addr & 0xFF
                if r == 0x80:
                    return self.thr[c]
                if r == 0x98:
                    return self.dac[c]
                if r == 0x88:
                    return (int(self.calibrated) << 3) | (int(len(self.events) == 0) << 1)
                if r == 0xA8:
                    return int(round(self.temp + 0.3 * c)) & 0xFF
                if r == 0x8C:
                    return 0x00000009
                if r == 0x84:
                    return self.couple_mode[c // 2] if c // 2 < len(self.couple_mode) else 0
            return self.regs.get(addr, 0)

    def write_register(self, addr: int, value: int) -> None:
        self._check_open()
        value &= 0xFFFFFFFF
        if addr == 0x8004:
            self.config |= value
        elif addr == 0x8008:
            self.config &= ~value
        elif addr == 0x8000:
            self.config = value
        elif addr == 0x811C:
            self.front = value
        elif addr == 0x8170:
            self.run_delay = value & 0xFF
        elif addr == 0x813C:
            self.crate.clock_sync(self)
        elif addr == 0x809C:
            self.calibrated = True
        elif addr == 0xEF24:
            self.reset()
        elif addr == 0xEF28:
            self.events.clear()
        elif addr == 0x8100:
            self.acq_mode = value & 3
            if value >> 2 & 1:
                self.crate.start(self)
            else:
                self.crate.stop(self)
        else:
            self.regs[addr] = value

    def temperature(self, channel: int) -> int:
        self._check_open()
        if not 0 <= channel < self.n_ch:
            raise BoardError("CAEN_DGTZ_ReadTemperature: InvalidChannelNumber (-13)")
        return int(round(self.temp + 0.3 * channel))

    def calibrate(self) -> None:
        self.call("Calibrate")

    def open_readout(self) -> None:
        self._check_open()

    def read_data(self) -> bytes:
        self._check_open()
        self.reads += 1
        for p in self.fails.get("read", []):
            if p and self.reads >= int(p[0]):
                raise BoardError("CAEN_DGTZ_ReadData: CommError (-1) (simulated)")
        with self.crate.lock:
            self.crate.advance()
            take, self.events = self.events[:self.max_blt], self.events[self.max_blt:]
        return b"".join(take)

    def close(self) -> None:
        self.closed = True

    # ---- data ----
    def pre_samples(self) -> int:
        return max(0, self.record_length - self.record_length * self.post_trigger // 100)

    def make_event(self, t: float, hit) -> None:
        """Record a trigger at crate time t (hit: the hit it belongs to, or None for a pedestal)."""
        rl = self.record_length
        if len(self.events) >= self.capacity():
            self.lost += 1
            return
        if self.last_trigger_t >= 0 and t - self.last_trigger_t < rl * self.facts.sample_ns * 1e-9:
            return                                      # inside the window of the event before: no overlap
        self.last_trigger_t = t
        chans = [c for c in range(self.n_ch) if self.ch_mask >> c & 1]
        if self.config >> 3 & 1:                        # test pattern: a triangle 0 <-> 0x3FFF
            i = (np.arange(rl) + self.counter * rl) % (2 * 16383)
            tri = np.where(i < 16383, i, 2 * 16383 - i).astype(np.uint16)
            waves = np.tile(tri, (len(chans), 1))
        else:
            waves = np.empty((len(chans), rl), dtype=np.float64)
            pre = self.pre_samples()
            sgn = -1.0 if self.negative else 1.0
            for j, c in enumerate(chans):
                w = self.baseline(c) + self.rng.normal(0, self.crate.args.noise, rl)
                if hit is not None and c in hit["amp"].get(self.k, {}):
                    shift = int(round((t - hit["t"]) / (self.facts.sample_ns * 1e-9)))
                    x = np.arange(rl) - (pre - shift)
                    shape = np.where(x >= 0, np.exp(-np.maximum(x, 0) * self.facts.sample_ns / 60.0)
                                     * (1 - np.exp(-np.maximum(x, 0) * self.facts.sample_ns / 6.0)), 0.0)
                    peak = shape.max() or 1.0
                    w += sgn * hit["amp"][self.k][c] * shape / peak
                waves[j] = w
            for p in self.fails.get("dead", []):
                if p and int(p[0]) in chans:
                    waves[chans.index(int(p[0]))] = 0
            waves = np.clip(np.round(waves), 0, self.facts.adc_max).astype(np.uint16)
        ticks = int((t - self.t0) * (1 + self.ppm * 1e-6) / TTT_S) & ~1     # read every 16 ns: its lowest bit is 0
        ev = rawdata.encode_event(self.counter, max(0, ticks), chans, waves, board_id=(3 + 2 * self.k) & 0x1F,
                                  board_fail=not self.pll_ok(), ettt=self.ettt)
        self.counter = (self.counter + 1) & 0xFFFFFF
        self.events.append(ev)

    def self_requests(self, hit) -> tuple[bool, bool]:
        """(the board triggers on this hit, it sends it on TRG-OUT): its channels' pulses against their thresholds,
        each couple's logic and mode."""
        amps = hit["amp"].get(self.k, {})
        acq = out = False
        for i in range(len(self.couple_mode)):
            mode, pair = self.couple_mode[i], self.couple_mask[i]
            if not mode or not pair:
                continue
            fired = False
            for j in (0, 1):
                c = 2 * i + j
                if not pair >> j & 1 or c not in amps or not self.ch_mask >> c & 1:
                    continue
                base = self.baseline(c)
                peak = base - amps[c] if self.negative else base + amps[c]
                if (self.negative and peak <= self.thr[c]) or (not self.negative and peak >= self.thr[c]):
                    fired = True
            if fired:
                acq |= bool(mode & ACQ)
                out |= bool(mode & EXTOUT)
        return acq, out


class Crate:
    """The simulated boards of a run and the cables between them."""

    def __init__(self, options: str, boards: list[C.Board], layout: dict | None = None):
        self.args = parse_options(options)
        self.layout = dict({"clock": "independent", "trg_chain": False, "or_unit": False, "ext": "none", "sin": "none"},
                           **(layout or {}))
        self.lock = threading.RLock()
        self.boards: list[SimBoard] = []
        self.by_address: dict = {}
        self.cfgs = boards
        self.t_origin = time.monotonic()
        self.t_last = 0.0
        self.rng = np.random.default_rng(self.args.seed)
        self.queue: list[tuple[float, int, str, int, object]] = []      # (time, order, what, board, data)
        self.order = 0
        self.armed_at = None
        self.or_last = -1.0
        for k, b in enumerate(boards):
            sb = SimBoard(self, k, b)
            self.boards.append(sb)
            self.by_address[(b.link, b.link_num, b.node, b.vme_base, b.pid, b.host)] = sb

    def now(self) -> float:
        return time.monotonic() - self.t_origin

    def open(self, b: C.Board) -> SimBoard:
        sb = self.by_address.get((b.link, b.link_num, b.node, b.vme_base, b.pid, b.host))
        if sb is None or "open" in sb.fails:
            raise BoardError(f"cannot open the board at {C.address_text(b)}: CAEN_DGTZ_OpenDigitizer2: "
                             "DigitizerNotFound (-24) (simulated)")
        if sb.closed:                       # opened again (Check boards, then the run): a fresh connection
            sb.closed = False
        return sb

    def hop(self, sb: SimBoard) -> float:
        return (self.args.hop_ns if self.args.hop_ns is not None else sb.facts.run_delay_step_ns) * 1e-9

    def _push(self, t: float, what: str, k: int, data=None) -> None:
        self.order += 1
        heapq.heappush(self.queue, (t, self.order, what, k, data))

    # ---- what the cables carry ----
    def start(self, sb: SimBoard) -> None:
        """SWStartAcquisition: a software-controlled board starts (after its run delay); the others are armed."""
        now = self.now()
        sb.armed = True
        sb.counter, sb.lost, sb.last_trigger_t = 0, 0, -1.0
        sb.events.clear()
        if self.armed_at is None:
            self.armed_at = now
        if sb.acq_mode == SW:
            self._push(now + sb.run_delay * sb.facts.run_delay_step_ns * 1e-9, "begin", sb.k)
        elif sb.acq_mode == SIN_MODE and self.layout["sin"] == "fanout":
            self._schedule_gate()

    def stop(self, sb: SimBoard) -> None:
        now = self.now()
        self.advance(now)
        sb.armed = False
        if sb.running:
            self._end(sb, now)

    def _begin(self, sb: SimBoard, t: float) -> None:
        if sb.running or not sb.armed:
            return
        sb.running, sb.t0 = True, t
        if sb.run_out and self.layout["sin"] == "chain" and sb.k + 1 < len(self.boards):
            nxt = self.boards[sb.k + 1]
            self._push(t + self.hop(sb), "sin_high", nxt.k)

    def _end(self, sb: SimBoard, t: float) -> None:
        sb.running = False
        if sb.run_out and self.layout["sin"] == "chain" and sb.k + 1 < len(self.boards):
            self._push(t + self.hop(sb), "sin_low", sb.k + 1)

    def _schedule_gate(self) -> None:
        if getattr(self, "_gate", False) or not self.args.sin:
            return
        self._gate = True
        a, _, b = self.args.sin.partition(":")
        t0 = self.armed_at or self.now()
        for sb in self.boards:
            self._push(t0 + float(a), "sin_high", sb.k)
            if b:
                self._push(t0 + float(b), "sin_low", sb.k)

    def sin_level(self, sb: SimBoard) -> bool:
        return bool(getattr(sb, "sin", False))

    def clock_sync(self, sb: SimBoard) -> None:
        """0x813C: the board's clocks line up with CLK-IN; in a chain only once the board before has done it."""
        if sb.k == 0 or self.boards[sb.k - 1].synced:
            sb.synced = True
        # the sync re-aligns the PLL's outputs: this board and the ones it feeds lose their lock for a moment (UM5118)
        sb.syncs += 1
        until = time.monotonic() + self.args.relock_ms / 1000.0
        for other in self.boards[sb.k:] if self.layout["clock"] == "chain" else [sb]:
            other.unlock_until = max(other.unlock_until, until)
            other.unlock_latched = True

    def software_trigger(self, sb: SimBoard) -> None:
        now = self.now()
        self.advance(now)
        if sb.running and sb.sw_mode & ACQ:
            sb.make_event(now, None)
        if sb.sw_mode & EXTOUT:
            self._trg_out(sb, now, None)

    def _trg_out(self, sb: SimBoard, t: float, hit) -> None:
        """A trigger leaves the board's TRG-OUT (unless TRG-OUT carries its RUN)."""
        if sb.run_out:
            return
        if self.layout["trg_chain"] and sb.k + 1 < len(self.boards):
            self._push(t + self.hop(sb), "trg_in", sb.k + 1, hit)
        if self.layout["or_unit"] and t - self.or_last > 100e-9:
            self.or_last = t
            for other in self.boards:
                self._push(t + self.hop(sb), "trg_in", other.k, hit)

    def _trg_in(self, sb: SimBoard, t: float, hit) -> None:
        if sb.armed and not sb.running and sb.acq_mode == FIRST:
            sb.running = False
            self._push(t + sb.run_delay * sb.facts.run_delay_step_ns * 1e-9, "begin_first", sb.k)
            if sb.ext_mode & EXTOUT:                # the start pulse goes on along the chain
                self._trg_out(sb, t, None)
            return
        if sb.running and sb.ext_mode & ACQ:
            sb.make_event(t, hit)
        if sb.ext_mode & EXTOUT:
            self._trg_out(sb, t, hit)

    def _hit(self, t: float, hit) -> None:
        for sb in self.boards:
            if not sb.running:
                continue
            acq, out = sb.self_requests(hit)
            if acq:
                sb.make_event(t, hit)
            if out:
                self._trg_out(sb, t, hit)
        if self.layout["ext"] == "first":
            self._push(t, "trg_in", 0, hit)
        elif self.layout["ext"] == "all":
            for sb in self.boards:
                self._push(t, "trg_in", sb.k, hit)

    def _new_hits(self, t_end: float) -> None:
        dt = t_end - self.t_last
        if dt <= 0:
            return
        if not any(sb.running or sb.armed for sb in self.boards):      # nothing listens: no hits to make
            self.t_last = t_end
            return
        n = int(self.rng.poisson(self.args.rate * dt)) if self.args.rate > 0 else 0
        for t in np.sort(self.rng.uniform(self.t_last, t_end, n)):
            amp = {}
            for sb in self.boards:
                hit_ch = np.nonzero(self.rng.random(sb.n_ch) < self.args.share)[0]
                amp[sb.k] = {int(c): float(self.args.amplitude * self.rng.uniform(0.6, 1.4)) for c in hit_ch}
            self._push(float(t), "hit", -1, {"t": float(t), "amp": amp})
        self.t_last = t_end

    def advance(self, t_end: float | None = None) -> None:
        """Everything that happened until t_end (now), in the order it happened."""
        with self.lock:
            t_end = self.now() if t_end is None else t_end
            self._new_hits(t_end)
            for sb in self.boards:
                if sb.running:
                    sb.temp = min(sb.temp + 0.002, 70.0 if "hot" in sb.fails else 46.0 + 2 * sb.k)
            while self.queue and self.queue[0][0] <= t_end:
                t, _, what, k, data = heapq.heappop(self.queue)
                sb = self.boards[k] if k >= 0 else None
                if what == "hit":
                    self._hit(t, data)
                elif what == "trg_in":
                    self._trg_in(sb, t, data)
                elif what in ("begin", "begin_first"):
                    self._begin(sb, t)
                elif what == "sin_high":
                    sb.sin = True
                    if sb.armed and sb.acq_mode == SIN_MODE and not sb.running:
                        self._push(t + sb.run_delay * sb.facts.run_delay_step_ns * 1e-9, "begin", sb.k)
                elif what == "sin_low":
                    sb.sin = False
                    if sb.running and sb.acq_mode == SIN_MODE:
                        self._end(sb, t)
