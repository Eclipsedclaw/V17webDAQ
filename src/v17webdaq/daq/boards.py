"""One board for the DAQ program: the real thing through CAENDigitizer (daq/caendgtz.py), or a simulated one
(sim.py). Both offer the same calls, so the DAQ does not know which it drives:

    identify() -> dict                     call(name, *ints)     (a CAENDigitizer function: config.plan()'s steps)
    read_register(addr) -> int            write_register(addr, value)
    get(name, *ints) -> int                (GetRecordLength, GetPostTriggerSize, GetChannelDCOffset, ...)
    temperature(channel) -> °C             calibrate()
    open_readout()                         read_data() -> bytes (b"" when the board has no event)
    close()

The bits of the status registers are those of the 725/730 waveform recording firmware (CAEN UM5118 rev. 4).
"""

from __future__ import annotations

import time

from v17webdaq.core import config as C
from v17webdaq.core import models
from v17webdaq.core import system

REG_ACQ_STATUS = 0x8104
REG_FAILURE = 0x8178
REG_EVENT_STORED = 0x812C
REG_EVENT_SIZE = 0x814C
REG_BOARD_INFO = 0x8140
REG_ROC_FW = 0x8124
REG_AMC_FW = 0x108C                 # channel 0's AMC firmware (0x1n8C)
REG_CH_STATUS = 0x1088              # channel n: 0x1088 + 0x100 n
REG_BOARD_VERSION = 0xF030
REG_FORM_FACTOR = 0xF034
REG_VCXO = 0xF088
REG_GEO = 0xEF08
REG_READOUT_STATUS = 0xEF04
BOARD_VERSIONS = {0xF0: "V1725", 0xF1: "V1725B", 0xF2: "V1725C", 0xF3: "V1725D", 0xF4: "V1725S", 0xF5: "V1725BS",
                  0xF6: "V1725CS", 0xF7: "V1725DS", 0xC0: "V1730", 0xC1: "V1730B", 0xC2: "V1730C", 0xC3: "V1730D",
                  0xC4: "V1730S", 0xC5: "V1730BS", 0xC6: "V1730CS", 0xC7: "V1730DS"}
FORM_FACTORS = {0: "VME64", 1: "VME64X", 2: "Desktop", 3: "NIM"}
VCXO = {0: "AD9510 1 GHz", 1: "AD9510 500 MHz (not programmable)", 2: "AD9510 500 MHz (programmable)"}
# the registers the Boards tool shows, with their names (UM5118)
REGISTERS = [(0x8000, "Board Configuration"), (0x800C, "Buffer Organization"), (0x8020, "Custom Size"),
             (0x8100, "Acquisition Control"), (0x8104, "Acquisition Status"), (0x810C, "Global Trigger Mask"),
             (0x8110, "Front Panel TRG-OUT Enable Mask"), (0x8114, "Post Trigger"), (0x811C, "Front Panel I/O Control"),
             (0x8120, "Channel Enable Mask"), (0x8124, "ROC FPGA Firmware Revision"), (0x812C, "Event Stored"),
             (0x8140, "Board Info"), (0x814C, "Event Size"), (0x816C, "Memory Buffer Almost Full Level"),
             (0x8170, "Run/Start/Stop Delay"), (0x8178, "Board Failure Status"), (0x81A0, "Front Panel LVDS I/O New Features"),
             (0xEF00, "Readout Control"), (0xEF04, "Readout Status"), (0xEF08, "Board ID"),
             (0xEF1C, "Max Number of Events per BLT"), (0xF030, "Configuration ROM Board Version"),
             (0xF034, "Configuration ROM Board Form Factor"), (0xF088, "Configuration ROM VCXO Type")]
CHANNEL_REGISTERS = [(0x1028, "Input Dynamic Range"), (0x1070, "Pulse Width"), (0x1080, "Trigger Threshold"),
                     (0x1084, "Couple Self-Trigger Logic"), (0x1088, "Channel Status"), (0x108C, "AMC Firmware Revision"),
                     (0x1098, "DC Offset"), (0x10A8, "ADC Temperature")]
COMMANDS = ("SendSWtrigger", "Calibrate", "ClockSync", "ClearData", "Reset")


class BoardError(RuntimeError):
    """A board that cannot be reached, or refuses a call."""


# 0x8104, Acquisition Status (UM5118 rev. 4): bit 5 the clock source (1 = CLK-IN), bit 7 the PLL lock, bit 8 the board
# is ready (PLL and ADCs lined up). Bit 7 is latched: 0 = "PLL has had an unlock condition since the last register read
# access", and a read of 0xEF04 sets it to 1 again. A clock sync (0x813C) can lose the lock for a moment in a daisy
# chain (UM5118). WaveDump 3.10 (CheckBoardFailureStatus, as its binary on dbar does it) reads 0x8104, waits 200 ms,
# reads it again and tests bit 7 only. Taken from UM5118 and that binary; not yet seen on the boards themselves: how
# long a relock takes, and whether the 0x8104 read alone clears the latch.
CLOCK_EXTERNAL, PLL_LOCKED, BOARD_READY = 1 << 5, 1 << 7, 1 << 8
PLL_TIMEOUT_S, PLL_PERIOD_S = 1.0, 0.05


def wait_pll(board, timeout_s: float = PLL_TIMEOUT_S, period_s: float = PLL_PERIOD_S) -> tuple[bool, list[int]]:
    """Wait until the board's PLL shows its lock over a whole period: each try reads 0x8104 and 0xEF04 (clearing an
    unlock flag that is over), waits period_s and reads 0x8104 again for bit 7: WaveDump's read, wait, read, tried
    again every period_s until timeout_s. Returns (locked, the 0x8104 values of the last try). Every PLL check of a run
    uses it: before the run, after the boards' Reset and after the clock sync."""
    end = time.monotonic() + max(0.0, float(timeout_s))
    while True:
        first = board.read_register(REG_ACQ_STATUS)
        board.read_register(REG_READOUT_STATUS)
        time.sleep(period_s)
        last = board.read_register(REG_ACQ_STATUS)
        if last & PLL_LOCKED:
            return True, [first, last]
        if time.monotonic() >= end:
            return False, [first, last]


def pll_problem(values: list[int], timeout_s: float, fed_by: str = "", feeds_chain: bool = False, when: str = "") -> str:
    """Why a board's PLL shows no lock, for its place: fed_by names the board whose CLK-OUT feeds its CLK-IN (a board
    further down a clock chain); else it runs on its own oscillator (feeds_chain: the master of a chain)."""
    reads = ", ".join(f"0x{v:08X}" for v in values) or "none"
    source = "CLK-IN" if values and values[-1] & CLOCK_EXTERNAL else "internal"
    head = (f"{when}its PLL is not locked: 0x8104 bit 7 still 0 after {timeout_s:g} s (the last reads of 0x8104: "
            f"{reads}; clock source {source})")
    if fed_by:
        return (head + f". It takes its clock from {fed_by}: check the cable from {fed_by}'s CLK-OUT to its CLK-IN, SW2 = EXT "
                "on this board and its PLL file ref62_5_pll_out62_5 (V1730: ref62.5_pll_out62.5), and that the PLL file "
                f"of {fed_by} sends a clock on CLK-OUT (pll_out62_5); its CLK IN LED must be on (the runbook, steps 0, 4 and 5)")
    return (head + ". It runs on its own clock: check SW2 = INT and a ref50 PLL file ("
            + ("ref50_pll_out62_5, as it feeds the clock chain" if feeds_chain else "ref50_pll_out0, or ref50_pll_out62_5 "
               "for the master of a clock chain")
            + "); its PLL LOCK LED must be on and CLK IN off (the runbook, steps 0, 4 and 5)")


def acq_status(v: int) -> dict:
    """The Acquisition Status register 0x8104."""
    return {"running": bool(v >> 2 & 1), "event_ready": bool(v >> 3 & 1), "full": bool(v >> 4 & 1),
            "clock_external": bool(v >> 5 & 1), "pll_ok": bool(v >> 7 & 1), "board_ready": bool(v >> 8 & 1),
            "s_in": bool(v >> 15 & 1), "trg_in": bool(v >> 16 & 1), "shutdown": bool(v >> 19 & 1),
            "over_temperature": (v >> 20) & 0xF}


def failure_status(v: int) -> dict:
    """The Board Failure Status register 0x8178."""
    return {"pll_lock_loss": bool(v >> 4 & 1), "temperature_failure": bool(v >> 5 & 1), "adc_power_down": bool(v >> 6 & 1)}


def firmware_numbers(text: str) -> tuple[int, int]:
    """(major, minor) of a firmware release as CAENDigitizer gives it ("00.09 - Build 2614" -> (0, 9))."""
    head = str(text).strip().split(" ")[0]
    try:
        major, minor = head.split(".")[:2]
        return int(major), int(minor)
    except (ValueError, IndexError):
        return -1, -1


def identify(board) -> dict:
    """What a board says it is: CAEN_DGTZ_GetInfo and the configuration ROM, its clock and its errors."""
    out = dict(board.board_info())
    for key, addr in (("board_version", REG_BOARD_VERSION), ("form_code", REG_FORM_FACTOR), ("vcxo_code", REG_VCXO),
                      ("board_info", REG_BOARD_INFO), ("geo", REG_GEO)):
        try:
            out[key] = board.read_register(addr)
        except BoardError:
            pass
    if "board_version" in out:
        out["version_name"] = BOARD_VERSIONS.get(out["board_version"] & 0xFF, "")
    if "vcxo_code" in out:
        out["vcxo"] = VCXO.get(out["vcxo_code"], "")
    if "board_info" in out:
        out["memory"] = {0x01: "640 kS/ch", 0x08: "5.12 MS/ch"}.get((out["board_info"] >> 8) & 0xFF, "")
    major, _ = firmware_numbers(out.get("amc_fw", ""))
    out["firmware"] = "waveform recording" if 0 <= major < 128 else ("DPP" if major >= 128 else "unknown")
    out.update(status(board))
    return out


def status(board) -> dict:
    """The clock and error state: 0x8104 read twice (its PLL flag tells of an unlock since the last read), 0x8178."""
    out = {}
    try:
        board.read_register(REG_ACQ_STATUS)
        v = board.read_register(REG_ACQ_STATUS)
        out["acq_status"] = v
        out.update(acq_status(v))
    except BoardError:
        pass
    try:
        f = board.read_register(REG_FAILURE)
        out["failure"] = f
        out.update(failure_status(f))
    except BoardError:
        pass
    return out


def housekeeping(board, channels: list[int], state: dict) -> dict:
    """The board's ADC temperatures (°C, of the channels read out), its status registers and the events in its memory.
    A reading the board cannot give is left out; a channel whose temperature fails the first time is not asked again
    (state keeps it)."""
    out: dict = {}
    off = state.setdefault("temp_off", set())
    temps = {}
    for c in channels:
        if c in off:
            continue
        try:
            temps[c] = board.temperature(c)
        except BoardError:
            if c not in state.setdefault("temp_seen", set()):
                off.add(c)
            continue
        state.setdefault("temp_seen", set()).add(c)
    for c, t in temps.items():
        out[f"temp_ch{c}"] = t
    if temps:
        out["temp_max"] = max(temps.values())
    for key, addr in (("acq_status", REG_ACQ_STATUS), ("failure", REG_FAILURE), ("events_stored", REG_EVENT_STORED)):
        try:
            out[key] = board.read_register(addr)
        except BoardError:
            pass
    if "acq_status" in out:
        s = acq_status(out["acq_status"])
        out.update(running=int(s["running"]), full=int(s["full"]), pll_ok=int(s["pll_ok"]),
                   clock_external=int(s["clock_external"]), board_ready=int(s["board_ready"]),
                   shutdown=int(s["shutdown"]), over_temperature=s["over_temperature"])
    return out


def send_step(board, s: C.Step, on_set=None, on_warning=None) -> None:
    """Give the board one step of config.plan(). WriteRegister with a mask changes only those bits (read, change,
    write). A refused optional step is a warning; any other refusal raises BoardError."""
    try:
        if s.call == "WriteRegister":
            addr, data = s.args[0], s.args[1]
            if s.mask is not None:
                old = board.read_register(addr)
                data = (old & ~s.mask) | (data & s.mask)
            board.write_register(addr, data)
        else:
            board.call(s.call, *s.args)
    except BoardError as err:
        if not s.optional:
            raise BoardError(f"the board refused {s.text()}: {err}") from None
        if on_warning:
            on_warning(f"the board refused {s.text()} ({err}); it goes on without it")
        return
    if on_set:
        on_set(s)


def wait_dac(board, channel: int, timeout_s: float = 1.0) -> None:
    """Wait until the channel's DAC has taken its DC offset (0x1n88 bit 2: busy)."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        try:
            if not board.read_register(REG_CH_STATUS + 0x100 * channel) >> 2 & 1:
                return
        except BoardError:
            return
        time.sleep(0.002)


class RealBoard:
    """A 725/730 board through CAENDigitizer."""

    def __init__(self, b: C.Board, lib_folder: str = ""):
        from v17webdaq.daq import caendgtz
        self._caen = caendgtz
        try:
            lib = caendgtz.load(lib_folder)
        except OSError as err:
            raise BoardError(str(err)) from None
        self.where = C.address_text(b)
        arg = b.host if b.link == "ETH_V4718" else (b.pid if b.link in ("USB_A4818", "USB_V4718") else b.link_num)
        try:
            self.dev = caendgtz.Digitizer(lib, C.CONNECTION[b.link], arg, b.node, b.vme_base)
        except caendgtz.CaenError as err:
            # CAEN calls a V1718 this account may not open, or one that is not there, the same: say which it is
            why = system.v1718_problem(b.link_num) if b.link == "USB" else ""
            raise BoardError(f"cannot open the board at {self.where}: {err}" + (f"; {why}" if why else "")) from None
        self._info = None

    def _do(self, what: str, fn, *args):
        try:
            return fn(*args)
        except self._caen.CaenError as err:
            raise BoardError(f"{what}: {err}") from None

    def board_info(self) -> dict:
        if self._info is None:
            bi = self._do("GetInfo", self.dev.info)
            self._info = {"model": bi.ModelName.decode(errors="replace").strip(), "model_code": int(bi.Model),
                          "channels": int(bi.Channels), "form_factor": FORM_FACTORS.get(int(bi.FormFactor), str(bi.FormFactor)),
                          "family_code": int(bi.FamilyCode),
                          "family": models.FAMILY_CODES.get(int(bi.FamilyCode), f"code {bi.FamilyCode}"),
                          "roc_fw": bi.ROC_FirmwareRel.decode(errors="replace").strip(),
                          "amc_fw": bi.AMC_FirmwareRel.decode(errors="replace").strip(),
                          "serial": int(bi.SerialNumber), "pcb_revision": int(bi.PCB_Revision),
                          "adc_bits": int(bi.ADC_NBits), "license": bi.License.decode(errors="replace").strip(),
                          "library": self.dev.lib.release()}
        return dict(self._info)

    def identify(self) -> dict:
        return identify(self)

    def call(self, name: str, *args) -> None:
        if name not in self._caen.PLAN_CALLS:
            raise BoardError(f"{name} is not a call V17webDAQ makes")
        self._do(f"CAEN_DGTZ_{name}", self.dev.call, name, *args)

    def get(self, name: str, *args) -> int:
        return self._do(f"CAEN_DGTZ_{name}", self.dev.get, name, *args)

    def read_register(self, addr: int) -> int:
        return self._do(f"read register 0x{addr:04X}", self.dev.read_register, addr)

    def write_register(self, addr: int, value: int) -> None:
        self._do(f"write register 0x{addr:04X}", self.dev.write_register, addr, value)

    def temperature(self, channel: int) -> int:
        return self._do(f"temperature of channel {channel}", self.dev.temperature, channel)

    def calibrate(self) -> None:
        self._do("CAEN_DGTZ_Calibrate", self.dev.call, "Calibrate")

    def open_readout(self) -> None:
        self._do("CAEN_DGTZ_MallocReadoutBuffer", self.dev.malloc_buffer)

    def read_data(self) -> bytes:
        return self._do("CAEN_DGTZ_ReadData", self.dev.read_data)

    def close(self) -> None:
        try:
            self.dev.close()
        except Exception:           # closing after a lost link must not hide the real error
            pass


def open_board(b: C.Board, crate=None, lib_folder: str = ""):
    """A board: simulated when a simulator crate is given (sim.Crate), else the real one."""
    if crate is not None:
        return crate.open(b)
    return RealBoard(b, lib_folder)
