"""The configuration of a V17webDAQ run, kept as a JSON file: the boards (the first is the master), how their clocks
run and how they start, how they are triggered, each board's WaveDump settings, and the run.

Every board has WaveDump's settings (UM2091, chap. 4), with the same names and meanings: OPEN, RECORD_LENGTH,
POST_TRIGGER, PULSE_POLARITY, EXTERNAL_TRIGGER, FPIO_LEVEL, TEST_PATTERN, MAX_NUM_EVENTS_BLT, SKIP_STARTUP_CALIBRATION,
OUTPUT_FILE_FORMAT, OUTPUT_FILE_HEADER, WRITE_REGISTER and, per channel, ENABLE_INPUT, BASELINE_LEVEL or DC_OFFSET,
TRIGGER_THRESHOLD, CHANNEL_TRIGGER (core/wdconfig.py reads and writes WaveDump's own files).

plan(cfg, k) turns it into the exact CAENDigitizer calls for board k, in the order WaveDump 3.12 makes them
(DoProgramDigitizer: Reset, record length, post trigger, I/O level, events per block transfer, acquisition mode,
external trigger, channel mask, then per channel DC offset, threshold and trigger polarity, the self-trigger of each
couple of channels, the generic register writes last), plus what a run of several boards needs (the software
trigger mode, the 48-bit time tag, the run signal on TRG-OUT, the run start delay). run_steps(cfg, k) lists what
the DAQ program does with the board at the start of a run beyond that (ADC calibration, the clock sync of a chain,
the baselines of BASELINE_LEVEL, the start).

The clocks (run.clock):
    independent  every board on its own internal 50 MHz oscillator (SW2 = INT, the ref50 PLL file): the
                 boards' timestamps run slightly apart (some ppm)
    chain        CLK-OUT of each board -> CLK-IN of the next (CAEN A317 cables): the first board on its internal
                 clock (SW2 = INT, PLL file ref50_pll_out62_5), every other on CLK-IN (SW2 = EXT, PLL file
                 ref62_5_pll_out62_5). The DAQ checks each board's clock source and PLL lock (register 0x8104),
                 sends the Software Clock Sync (0x813C) from the first board to the last, then calibrates the ADCs
                 (UM5118: a sync needs a new calibration)
The start (run.start): software (each board by its own command, the master last), first_trigger (the others
start on the first pulse on their TRG-IN, which the master sends on TRG-OUT just before its own start; 0x8100
mode 10: this pulse is no trigger), sin_chain (TRG-OUT of each board carries its RUN signal, 0x811C, into S-IN of
the next, which runs while S-IN is high) or sin_fanout (one gate into every S-IN; the run is that gate). The run
start delay 0x8170 (32 ns steps on a 725, 16 ns on a 730) makes the boards further up the chain wait for the
ones further down.
The trigger setups (trigger.setup):
    wavedump   each board as its own WaveDump settings say (CHANNEL_TRIGGER, EXTERNAL_TRIGGER)
    master     the first board triggers on its own channels and sends the trigger on TRG-OUT; every other board
               takes it on TRG-IN and passes it on (TRG-OUT -> TRG-IN from board to board)
    external   a trigger pulse into the first board's TRG-IN, passed on TRG-OUT -> TRG-IN (cabling "chain"), or
               a fan-out into every TRG-IN (cabling "fanout")
    software   software triggers from the DAQ: to each board, or to the first, which passes them on
    logic_or   every board sends its channel triggers on TRG-OUT into a logic unit (OR), whose output comes back
               into every TRG-IN
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
from dataclasses import asdict, dataclass, field, fields

from v17webdaq.core import models

FORMAT = "v17webdaq-config"
VERSION = 1
SETUPS = ("wavedump", "master", "external", "software", "logic_or")
CLOCKS = ("independent", "chain")
STARTS = ("software", "first_trigger", "sin_chain", "sin_fanout")
SOFTWARE_TARGETS = ("each", "first")
EXTERNAL_CABLINGS = ("chain", "fanout")
LINKS = ("USB", "PCI", "USB_A4818", "USB_V4718", "ETH_V4718")
TRIGGER_MODES = ("DISABLED", "ACQUISITION_ONLY", "ACQUISITION_AND_TRGOUT", "TRGOUT_ONLY")
EXTERNAL_MODES = ("DISABLED", "ACQUISITION_ONLY", "ACQUISITION_AND_TRGOUT")
POLARITIES = ("POSITIVE", "NEGATIVE")
IO_LEVELS = ("NIM", "TTL")
OUTPUT_FORMATS = ("ASCII", "BINARY")
BASELINE_MODES = ("level", "offset")
MAX_BOARDS = 16
MAX_CHANNELS = 16
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")
PART_RE = re.compile(r"_[0-9]{3}$")     # how the further files of a board end: RUN_b0_001.raw, RUN_b0_002.raw, ...

# CAENDigitizer's numbers (CAENDigitizerType.h)
CONNECTION = {"USB": 0, "PCI": 1, "USB_A4818": 5, "ETH_V4718": 6, "USB_V4718": 7}     # CAEN_DGTZ_ConnectionType
TRGMODE = {"DISABLED": 0, "ACQUISITION_ONLY": 1, "TRGOUT_ONLY": 2, "ACQUISITION_AND_TRGOUT": 3}   # CAEN_DGTZ_TriggerMode_t
TRGMODE_NAME = {0: "DISABLED", 1: "ACQ_ONLY", 2: "EXTOUT_ONLY", 3: "ACQ_AND_EXTOUT"}
ACQMODE = {"SW_CONTROLLED": 0, "S_IN_CONTROLLED": 1, "FIRST_TRG_CONTROLLED": 2}            # CAEN_DGTZ_AcqMode_t
ACQMODE_NAME = {v: k for k, v in ACQMODE.items()}
IOLEVEL = {"NIM": 0, "TTL": 1}
EDGE = {"POSITIVE": 0, "NEGATIVE": 1}          # CAEN_DGTZ_TriggerOnRisingEdge, ...OnFallingEdge
# registers of the 725/730 waveform recording firmware (UM5118 rev. 4)
REG_BOARD_CONFIG_SET = 0x8004       # Board Configuration, bit set: bit 3 = test pattern
REG_FRONT_PANEL = 0x811C            # Front Panel I/O Control
REG_RUN_DELAY = 0x8170              # Run/Start/Stop Delay, bits 7-0
REG_CLOCK_SYNC = 0x813C             # Software Clock Sync (write any value)
ETTT_DATA, ETTT_MASK = 0x00400000, 0x00600000   # 0x811C bits 22-21 = 10: the 48-bit extended trigger time tag
RUN_OUT_DATA, RUN_OUT_MASK = 0x00010000, 0x001F0000  # 0x811C bits 17-16 = 01, 19-18 = 00, 20 = 0: TRG-OUT = RUN
DAC_MAX = 65535


class ConfigError(ValueError):
    """Not a configuration of V17webDAQ (the message says why)."""


@dataclass
class Channel:
    enabled: bool = True                # ENABLE_INPUT
    baseline: str = "level"             # "level": BASELINE_LEVEL (threshold from the baseline), "offset": DC_OFFSET
    baseline_level: float = 50.0        # BASELINE_LEVEL: the baseline in % of the full scale, from the pulse's side
    dc_offset: float = 0.0              # DC_OFFSET: -50 (completely negative signal) to 50 (completely positive)
    threshold: int = 100                # TRIGGER_THRESHOLD: counts from the baseline (level) or an ADC level (offset)
    trigger: str = "DISABLED"           # CHANNEL_TRIGGER
    polarity: str = "POSITIVE"          # PULSE_POLARITY


@dataclass
class Board:
    name: str = "b0"
    link: str = "USB"                   # OPEN: USB (V1718/V3718, or a desktop board's own USB), PCI (optical link),
    link_num: int = 0                   # USB_A4818, USB_V4718, ETH_V4718; the link number (the first V1718: 0)
    node: int = 0                       # the CONET node in an optical daisy chain
    vme_base: int = 0                   # the VME base address (rotary switches + 0000); 0 for a board on its own link
    pid: int = 0                        # the PID of an A4818 or V4718 (USB_A4818, USB_V4718)
    host: str = ""                      # the address of a V4718 (ETH_V4718)
    model: str = "V1725"
    n_channels: int = 0                 # its inputs; 0: the model's usual number (16 on VME boards, 8 on DT and NIM)
    enabled: bool = True
    record_length: int = 1000           # RECORD_LENGTH, samples
    post_trigger: int = 50              # POST_TRIGGER, % of the record after the trigger
    external_trigger: str = "ACQUISITION_ONLY"      # EXTERNAL_TRIGGER
    fpio_level: str = "NIM"             # FPIO_LEVEL: TRG-IN, TRG-OUT, S-IN
    test_pattern: bool = False          # TEST_PATTERN: a triangular wave instead of the ADC data
    max_events_blt: int = 1023          # MAX_NUM_EVENTS_BLT
    startup_calibration: bool = True    # calibrate the ADCs at the run start (WaveDump: SKIP_STARTUP_CALIBRATION NO)
    use_interrupt: int = 0              # USE_INTERRUPT: kept for WaveDump's files; V17webDAQ polls
    output_format: str = "ASCII"        # OUTPUT_FILE_FORMAT of the WaveDump files after the run
    output_header: bool = False         # OUTPUT_FILE_HEADER
    run_delay: int | None = None        # 0x8170 in its steps; None: from the board's place (synchronized starts)
    registers: list = field(default_factory=list)   # WRITE_REGISTER: [address, data, mask], written last
    channels: list = field(default_factory=list)    # Channel, one per input


@dataclass
class Trigger:
    setup: str = "wavedump"
    software_rate_hz: float = 0.0       # software triggers during the run (WaveDump's continuous trigger, T); 0 none
    software_target: str = "each"       # setup software (and the rate): each board, or the first, which passes them on
    external_cabling: str = "chain"     # setup external: TRG-OUT -> TRG-IN from board to board, or a fan-out


DEFAULT_DATA_DIR = "~/V17webDAQ_data"                         # where runs write their data (the service account's home)
DEFAULT_CONFIG_FILE = "~/V17webDAQ_data/v17webdaq.json"      # the configuration the server opens first


@dataclass
class RunSettings:
    duration_s: int = 60                # 0: until Stop
    max_events: int = 0                 # 0: no limit; else stop when the first board has this many events
    clock: str = "independent"
    start: str = "software"
    data_dir: str = DEFAULT_DATA_DIR
    write_raw: bool = True
    wavedump_files: bool = True         # each board's WaveDump files (wave0.txt, ...) after the run
    file_mb: int = 2048                 # a new .raw file when one reaches this size
    hk_s: float = 5.0                   # board housekeeping (ADC temperatures, status) every this many seconds
    sync_window_ns: int = 1000          # events of two boards within this time are the same trigger
    pll_timeout_s: float = 1.0          # how long a board's PLL may take to show its lock (0x8104 bit 7) at the start
    temp_warn_c: float = 65.0           # a warning when an ADC reaches this (°C; the boards switch off at 70); 0 none
    extended_ttt: bool = True           # the 48-bit trigger time tag (else 31 bits: 17 s, then it starts again)


@dataclass
class DaqConfig:
    run: RunSettings = field(default_factory=RunSettings)
    trigger: Trigger = field(default_factory=Trigger)
    boards: list = field(default_factory=list)

    def copy(self) -> "DaqConfig":
        return copy.deepcopy(self)

    def active(self) -> list[tuple[int, Board]]:
        """(index in boards, board) of the boards the run uses, in their order (the first is the master)."""
        return [(i, b) for i, b in enumerate(self.boards) if b.enabled]

    def board(self, name: str) -> Board | None:
        return next((b for b in self.boards if b.name == name), None)


@dataclass
class Problem:
    level: str      # "error" (the run would fail or be wrong) or "warning"
    where: str
    message: str


@dataclass
class Step:
    """One call to a board, as CAENDigitizer makes it: call is the function's name without CAEN_DGTZ_ (Reset,
    SetRecordLength, ...) or WriteRegister (args address, value; with mask only those bits change)."""
    call: str
    args: list = field(default_factory=list)
    why: str = ""                       # why the board gets it, in English with its numbers
    mask: int | None = None
    optional: bool = False              # a refusal is a warning, not the end of the board's configuration
    why_template: str = ""              # the same with {holes} for its numbers (the page translates it), else ""
    why_values: dict = field(default_factory=dict)

    def text(self) -> str:
        return step_text(self)


# ---- WaveDump's numbers ----
def dac_for_level(level: float, polarity: str) -> int:
    """WaveDump's DC offset for BASELINE_LEVEL (the start of its feedback; WDconfig.c without a DAC calibration in
    the flash): a positive pulse gets the baseline level % above the bottom of the ADC range, a negative one level %
    below its top. A higher DAC value puts the baseline lower (UM5118, DC Offset)."""
    value = (100.0 - level) if polarity == "POSITIVE" else level
    return int(min(DAC_MAX, max(0, abs(value) * 655.35)))


def dac_for_offset(dc_offset: float) -> int:
    """WaveDump's DC offset for DC_OFFSET -50..50 (% of the full scale)."""
    return int(min(DAC_MAX, max(0, (dc_offset + 50.0) * DAC_MAX / 100.0)))


def channel_dac(ch: Channel) -> int:
    return dac_for_level(ch.baseline_level, ch.polarity) if ch.baseline == "level" else dac_for_offset(ch.dc_offset)


def target_baseline(ch: Channel, adc_max: int) -> float:
    """Where BASELINE_LEVEL puts the baseline, in ADC counts."""
    f = ch.baseline_level / 100.0
    return adc_max * (f if ch.polarity == "POSITIVE" else 1.0 - f)


def expected_baseline(ch: Channel, adc_max: int) -> float:
    """Where the baseline is expected (level: the target; offset: from the DAC, about linear; DAC 32768 is about
    mid-scale and the DAC range is some 5% larger than the ADC's)."""
    if ch.baseline == "level":
        return target_baseline(ch, adc_max)
    dac = dac_for_offset(ch.dc_offset)
    return min(adc_max, max(0.0, adc_max * (1.025 - 1.05 * dac / DAC_MAX)))


def absolute_threshold(ch: Channel, baseline: float, adc_max: int) -> int:
    """The threshold register value: BASELINE_LEVEL counts from the baseline in the pulse's direction (WaveDump's
    Set_relative_Threshold); DC_OFFSET gives the ADC level itself."""
    if ch.baseline != "level":
        return int(min(adc_max, max(0, ch.threshold)))
    value = baseline + ch.threshold if ch.polarity == "POSITIVE" else baseline - ch.threshold
    return int(min(adc_max, max(0, round(value))))


# ---- defaults ----
def channels_for(model_name: str, old: list | None = None, n: int = 0) -> list[Channel]:
    """n channels (0: the model's usual number), the old ones kept."""
    old = old or []
    base = old[-1] if old else Channel()
    return [copy.deepcopy(old[c]) if c < len(old) else copy.deepcopy(base)
            for c in range(n or models.usual_channels(model_name))]


def default_config() -> DaqConfig:
    """One board on the first V1718 (VME base address 0x32100000), for a first look."""
    b = Board("b0", vme_base=0x32100000)
    b.channels = channels_for(b.model)
    return DaqConfig(boards=[b])


def lab_setup() -> DaqConfig:
    """The lab's crate (SJTU_TOFmeter/DAQ_CAEN/README.md, 2026-11): three V1725B on one V1718 (USB link 0), each
    with the pedestal settings of the runbook's pedestal_slot3.txt (200 samples, 80 % after the trigger, positive,
    baseline at 50 %, threshold 100, channel triggers off): board 426 at 0x04260000, 488 at 0x32100000, 421 at
    0x32120000. Software triggers, 10 per second, to each board: a pedestal run."""
    boards = []
    for serial, base in ((426, 0x04260000), (488, 0x32100000), (421, 0x32120000)):
        b = Board(f"b{serial}", "USB", 0, 0, base, model="V1725", record_length=200, post_trigger=80,
                  external_trigger="DISABLED", fpio_level="NIM")
        b.channels = [Channel(enabled=True, baseline="level", baseline_level=50.0, threshold=100, trigger="DISABLED",
                              polarity="POSITIVE") for _ in range(16)]
        boards.append(b)
    cfg = DaqConfig(boards=boards)
    cfg.trigger.setup = "software"
    cfg.trigger.software_rate_hz = 10.0
    cfg.trigger.software_target = "each"
    return cfg


# ---- from and to JSON ----
def _bool(v, where):
    if isinstance(v, bool):
        return v
    if v in (0, 1):
        return bool(v)
    raise ConfigError(f"{where} must be true or false")


def _num(v, where, kind=int, allow_none=False):
    if v is None and allow_none:
        return None
    if isinstance(v, bool):
        raise ConfigError(f"{where} must be a number")
    try:
        if isinstance(v, float) and not math.isfinite(v):
            raise ValueError(v)
        if kind is int and isinstance(v, str):
            x = int(v.strip(), 0)            # 0x04260000 or 69599232
        else:
            x = kind(v)
        if isinstance(x, float) and not math.isfinite(x):
            raise ValueError(v)
    except (TypeError, ValueError, OverflowError):
        raise ConfigError(f"{where} must be a number") from None
    if kind is int and isinstance(v, float) and v != int(v):
        raise ConfigError(f"{where} must be a whole number")
    if kind is int and abs(x) >= 1 << 63:
        raise ConfigError(f"{where} must be a number of a sensible size")
    return x


def _fill(cls, data, where):
    """An instance of the dataclass cls from a dict: known keys only, each of the default's type."""
    if not isinstance(data, dict):
        raise ConfigError(f"{where} must be an object")
    obj = cls()
    for f in fields(cls):
        if f.name not in data or f.name in ("channels", "registers", "boards"):
            continue
        v, default, w = data[f.name], getattr(obj, f.name), f"{where}.{f.name}"
        if isinstance(default, bool):
            setattr(obj, f.name, _bool(v, w))
        elif isinstance(default, int) or f.name == "run_delay":
            setattr(obj, f.name, _num(v, w, int, allow_none=f.name == "run_delay"))
        elif isinstance(default, float):
            setattr(obj, f.name, _num(v, w, float))
        else:
            if not isinstance(v, str):
                raise ConfigError(f"{w} must be text")
            setattr(obj, f.name, v.strip())
    return obj


def _register(x, where) -> list[int]:
    if not isinstance(x, (list, tuple)) or len(x) not in (2, 3):
        raise ConfigError(f"{where} must be [address, data, mask]")
    vals = [_num(v, where, int) for v in x]
    if len(vals) == 2:
        vals.append(0xFFFFFFFF)
    return vals


def from_dict(data: dict) -> DaqConfig:
    if not isinstance(data, dict):
        raise ConfigError("a configuration is a JSON object")
    cfg = DaqConfig(run=_fill(RunSettings, data.get("run", {}), "run"),
                    trigger=_fill(Trigger, data.get("trigger", {}), "trigger"))
    boards = data.get("boards", [])
    if not isinstance(boards, list):
        raise ConfigError("boards must be a list")
    if len(boards) > MAX_BOARDS:
        raise ConfigError(f"the configuration has {len(boards)} boards, more than the {MAX_BOARDS} a run can have")
    for k, b in enumerate(boards):
        board = _fill(Board, b, f"boards[{k}]")
        # the name goes into file names: a name like "../x" must never be stored
        if not NAME_RE.match(board.name):
            raise ConfigError(f"boards[{k}].name: {board.name[:40]!r} is not a board name: use letters, digits, _ . - "
                              "(at most 32), starting with a letter or digit")
        if not 0 <= board.n_channels <= MAX_CHANNELS:
            raise ConfigError(f"boards[{k}].n_channels must be from 0 to {MAX_CHANNELS}")
        chans = b.get("channels", [])
        if not isinstance(chans, list):
            raise ConfigError(f"boards[{k}].channels must be a list")
        board.channels = channels_for(board.model, [_fill(Channel, c, f"boards[{k}].channels[{j}]")
                                                    for j, c in enumerate(chans)], board.n_channels)
        regs = b.get("registers", [])
        if not isinstance(regs, list):
            raise ConfigError(f"boards[{k}].registers must be a list of [address, data, mask]")
        board.registers = [_register(x, f"boards[{k}].registers[{j}]") for j, x in enumerate(regs)]
        cfg.boards.append(board)
    return cfg


def to_dict(cfg: DaqConfig) -> dict:
    return {"run": asdict(cfg.run), "trigger": asdict(cfg.trigger), "boards": [asdict(b) for b in cfg.boards]}


def load_config(path: str) -> tuple[DaqConfig, str]:
    """(configuration, note) from a JSON file."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except ValueError as err:
        raise ConfigError(f"{os.path.basename(path)} is not JSON: {err}") from None
    if isinstance(data, dict) and data.get("format") not in (None, FORMAT):
        raise ConfigError(f"{os.path.basename(path)} is not a V17webDAQ configuration")
    cfg = from_dict(data.get("config", data) if isinstance(data, dict) else data)
    note = data.get("note", "") if isinstance(data, dict) else ""
    return cfg, note if isinstance(note, str) else ""


def config_document(cfg: DaqConfig, note: str = "", **facts) -> dict:
    """What a configuration file holds: the configuration, its note, and facts (who, when, which run...)."""
    doc = {"format": FORMAT, "version": VERSION, "note": clean_note(note)}
    doc.update({k: v for k, v in facts.items() if v is not None})
    doc["config"] = to_dict(cfg)
    return doc


def save_config(cfg: DaqConfig, path: str, note: str = "", **facts) -> None:
    text = json.dumps(config_document(cfg, note, **facts), indent=1, ensure_ascii=False) + "\n"
    tmp = f"{path}.part"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def clean_note(note: str) -> str:
    note = (note or "").replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in note.split("\n")).strip()[:4000]


# ---- the boards of a run ----
def role(k: int, n: int) -> str:
    """The place of the k-th board (of n in the run): the first is the master."""
    if n <= 1:
        return "single"
    return "master" if k == 0 else "last" if k == n - 1 else "middle"


def facts_of(board: Board, facts: models.Model | None = None) -> models.Model:
    return facts or models.model(board.model) or models.MODELS["725"]


def sample_ns(board: Board, facts: models.Model | None = None) -> float:
    return facts_of(board, facts).sample_ns


def pre_trigger(board: Board) -> int:
    """About how many samples come before the trigger (the record minus POST_TRIGGER %; the board adds a fixed
    latency of a few samples, UM5118 Post Trigger)."""
    return max(0, board.record_length - int(round(board.record_length * board.post_trigger / 100.0)))


def branch_name(name: str) -> str:
    """A board's name in the branch names of RUN_built.root: anything but letters, digits and _ made _."""
    return re.sub(r"[^A-Za-z0-9_]", "_", name)


def event_bytes(board: Board) -> int:
    """Bytes of one event: 4 header words, 2 bytes per sample of each enabled channel."""
    n = sum(1 for c in board.channels if c.enabled)
    return 16 + 2 * n * board.record_length


def chained_trigger(cfg: DaqConfig) -> bool:
    """The trigger goes from the first board along TRG-OUT -> TRG-IN to every other board."""
    t, n = cfg.trigger, len(cfg.active())
    if n < 2:
        return False
    return t.setup == "master" or (t.setup == "external" and t.external_cabling == "chain") or \
        (t.setup == "software" and t.software_target == "first")


def common_trigger(cfg: DaqConfig) -> bool:
    """Every board records every trigger (one trigger for all): then their events can be matched."""
    t = cfg.trigger
    return t.setup in ("master", "external", "logic_or") or (t.setup == "software" and t.software_target == "first"
                                                             and len(cfg.active()) > 1)


def uses_trg_out_for_triggers(cfg: DaqConfig, k: int) -> bool:
    """Board k's TRG-OUT carries triggers in the run's setup."""
    n = len(cfg.active())
    if cfg.trigger.setup == "logic_or":
        return True
    if chained_trigger(cfg):
        return k < n - 1
    if cfg.trigger.setup == "wavedump":
        b = cfg.active()[k][1]
        return b.external_trigger == "ACQUISITION_AND_TRGOUT" or any(
            c.enabled and c.trigger in ("ACQUISITION_AND_TRGOUT", "TRGOUT_ONLY") for c in b.channels)
    return False


def trigger_settings(cfg: DaqConfig, k: int) -> tuple[str, str, list[str]]:
    """(EXTERNAL_TRIGGER, the software trigger's mode, CHANNEL_TRIGGER of every channel) of the k-th board of the
    run, as its trigger setup makes them (in WaveDump's words)."""
    active = [b for _, b in cfg.active()]
    b, n = active[k], len(active)
    t = cfg.trigger
    last = k == n - 1
    own = [c.trigger for c in b.channels]
    off = ["DISABLED"] * len(b.channels)
    pass_on = "ACQUISITION_ONLY" if last else "ACQUISITION_AND_TRGOUT"
    if t.setup == "master":
        if k == 0:
            chans = ["ACQUISITION_AND_TRGOUT" if m == "ACQUISITION_ONLY" and n > 1 else m for m in own]
            return "DISABLED", "ACQUISITION_AND_TRGOUT" if n > 1 else "ACQUISITION_ONLY", chans
        return pass_on, "ACQUISITION_ONLY", off
    if t.setup == "external":
        if t.external_cabling == "chain":
            sw = "ACQUISITION_AND_TRGOUT" if k == 0 and n > 1 else "ACQUISITION_ONLY"
            return pass_on, sw, off
        return "ACQUISITION_ONLY", "ACQUISITION_ONLY", off
    if t.setup == "software":
        if t.software_target == "first" and n > 1:
            if k == 0:
                return "DISABLED", "ACQUISITION_AND_TRGOUT", off
            return pass_on, "ACQUISITION_ONLY", off
        return "DISABLED", "ACQUISITION_ONLY", off
    if t.setup == "logic_or":
        return "ACQUISITION_ONLY", "ACQUISITION_ONLY", ["TRGOUT_ONLY" if m != "DISABLED" else m for m in own]
    return b.external_trigger, "ACQUISITION_ONLY", own      # wavedump: as the board's own settings say


def force_targets(cfg: DaqConfig) -> list[int]:
    """The boards a Force trigger (one software trigger, from the Run page) goes to: the first board when it passes
    triggers on to the others, every board when each triggers by itself; none when the trigger comes from outside
    (an external fan-out, a logic unit), where a software trigger would reach one board only."""
    t, n = cfg.trigger, len(cfg.active())
    if not n:
        return []
    if chained_trigger(cfg):
        return [0]
    if t.setup in ("wavedump",) or (t.setup == "software" and (t.software_target == "each" or n == 1)):
        return list(range(n))
    if t.setup in ("master", "external") and n == 1:
        return [0]
    return []


def software_targets(cfg: DaqConfig) -> list[int]:
    """The boards the DAQ sends its periodic software triggers to (software_rate_hz)."""
    t = cfg.trigger
    if t.software_rate_hz <= 0:
        return []
    if t.setup == "software":
        n = len(cfg.active())
        return [0] if t.software_target == "first" and n > 1 else list(range(n))
    return force_targets(cfg)


def start_kind(cfg: DaqConfig, k: int) -> str:
    """How the k-th board of the run starts: "command" (the DAQ starts it), "trigger" (its first TRG-IN pulse),
    "sin" (its S-IN level)."""
    s, n = cfg.run.start, len(cfg.active())
    if n < 2 and s in ("first_trigger", "sin_chain"):
        return "command"
    if s == "first_trigger":
        if cfg.trigger.setup == "external" and cfg.trigger.external_cabling == "fanout":
            return "trigger"
        return "command" if k == 0 else "trigger"
    if s == "sin_chain":
        return "command" if k == 0 else "sin"
    if s == "sin_fanout":
        return "sin"
    return "command"


def acquisition_mode(cfg: DaqConfig, k: int) -> str:
    return {"command": "SW_CONTROLLED", "trigger": "FIRST_TRG_CONTROLLED", "sin": "S_IN_CONTROLLED"}[start_kind(cfg, k)]


def start_pulse(cfg: DaqConfig) -> bool:
    """The DAQ sends one software trigger to the master right after its start: the start of the others (first
    trigger), which travels TRG-OUT -> TRG-IN along the boards."""
    return cfg.run.start == "first_trigger" and len(cfg.active()) > 1 and chained_trigger(cfg)


def synchronized_start(cfg: DaqConfig) -> bool:
    return cfg.run.start != "software" and len(cfg.active()) > 1


def run_delay(cfg: DaqConfig, k: int) -> int:
    """The run start delay of the k-th board (0x8170 steps): the board's own, else one step per board after it in a
    chained start (the master waits longest; the last board 0), 0 for software starts and an S-IN fan-out."""
    b = cfg.active()[k][1]
    if b.run_delay is not None:
        return int(b.run_delay)
    n = len(cfg.active())
    if n > 1 and (cfg.run.start == "sin_chain" or (cfg.run.start == "first_trigger" and chained_trigger(cfg))):
        return n - 1 - k
    return 0


def start_order(cfg: DaqConfig) -> list[int]:
    """The boards in the order they are armed or started: the last first, the master last (a trigger the master
    passes on must find the others running)."""
    return list(reversed(range(len(cfg.active()))))


# ---- the calls for one board ----
def _hex(x: int) -> str:
    return f"0x{x:08X}" if x > 0xFFFF else f"0x{x:04X}"


def step_text(s: Step) -> str:
    a = s.args
    if s.call == "WriteRegister":
        return f"WriteRegister({_hex(a[0])}, {_hex(a[1])}" + (f", mask {_hex(s.mask)})" if s.mask is not None else ")")
    if s.call in ("SetExtTriggerInputMode", "SetSWTriggerMode"):
        return f"{s.call}({TRGMODE_NAME.get(a[0], a[0])})"
    if s.call == "SetChannelSelfTrigger":
        return f"{s.call}({TRGMODE_NAME.get(a[0], a[0])}, {_hex(a[1])})"
    if s.call == "SetIOLevel":
        return f"{s.call}({'TTL' if a[0] else 'NIM'})"
    if s.call == "SetAcquisitionMode":
        return f"{s.call}({ACQMODE_NAME.get(a[0], a[0])})"
    if s.call == "SetChannelEnableMask":
        return f"{s.call}({_hex(a[0])})"
    if s.call == "SetTriggerPolarity":
        return f"{s.call}(ch {a[0]}, {'falling' if a[1] else 'rising'} edge)"
    if s.call in ("SetChannelDCOffset", "SetChannelTriggerThreshold"):
        return f"{s.call}(ch {a[0]}, {a[1]})"
    return f"{s.call}({', '.join(str(x) for x in a)})"


def pair_triggers(modes: list[str], enabled: list[bool]) -> list[tuple[int, int]]:
    """WaveDump's self-trigger of each couple of channels on a 725/730 (WaveDump.c): (CAEN trigger mode, channel mask)
    per couple with an enabled channel. A couple takes the mode of its even channel, or of its odd channel when the
    even one's is DISABLED; a channel whose mode is DISABLED takes no part."""
    mask = sum(1 << c for c, e in enumerate(enabled) if e)
    out = []
    for i in range(0, len(modes) - 1, 2):
        if not mask & (0x3 << i):
            continue
        mode = modes[i]
        if modes[i] != "DISABLED":
            pair = (0x1 << i) if modes[i + 1] == "DISABLED" else (0x3 << i)
        else:
            mode, pair = modes[i + 1], 0x2 << i
        out.append((TRGMODE[mode], pair & mask))
    return out


def plan(cfg: DaqConfig, k: int, facts: models.Model | None = None) -> list[Step]:
    """The CAENDigitizer calls for the k-th board of the run (the k-th enabled board), in the order they are made."""
    active = [b for _, b in cfg.active()]
    b, n = active[k], len(active)
    m = facts_of(b, facts)
    out: list[Step] = []

    def put(call, *args, why="", mask=None, optional=False, values=None):
        text = why.format(**values) if values else why
        out.append(Step(call, list(args), text, mask, optional, why if values else "", dict(values or {})))

    ext, sw, chmodes = trigger_settings(cfg, k)
    put("Reset", why="every register to its default")
    if b.test_pattern:
        put("WriteRegister", REG_BOARD_CONFIG_SET, 1 << 3, why="TEST_PATTERN: a triangular wave instead of the ADCs")
    put("SetRecordLength", b.record_length, why="RECORD_LENGTH (samples)")
    put("SetPostTriggerSize", b.post_trigger, why="POST_TRIGGER (% of the record after the trigger)")
    put("SetIOLevel", IOLEVEL[b.fpio_level], why="FPIO_LEVEL: TRG-IN, TRG-OUT, S-IN")
    put("SetMaxNumEventsBLT", b.max_events_blt, why="MAX_NUM_EVENTS_BLT: events per block transfer")
    put("SetAcquisitionMode", ACQMODE["SW_CONTROLLED"], why="started by the DAQ (the start of the run sets its own)")
    put("SetExtTriggerInputMode", TRGMODE[ext], why=_why_ext(cfg, k, ext))
    put("SetSWTriggerMode", TRGMODE[sw], why="software triggers" + (" also go out on TRG-OUT" if "TRGOUT" in sw else ""))
    enabled = [c.enabled for c in b.channels]
    put("SetChannelEnableMask", sum(1 << c for c, e in enumerate(enabled) if e), why="ENABLE_INPUT: channels read out")
    for c, ch in enumerate(b.channels):
        if not ch.enabled:
            continue
        if ch.baseline == "level":
            put("SetChannelDCOffset", c, channel_dac(ch),
                why=("BASELINE_LEVEL {level} % (positive): the start value; the run moves it until the baseline is there"
                     if ch.polarity == "POSITIVE" else
                     "BASELINE_LEVEL {level} % (negative): the start value; the run moves it until the baseline is there"),
                values={"level": f"{ch.baseline_level:g}"})
            base = target_baseline(ch, m.adc_max)
            put("SetChannelTriggerThreshold", c, absolute_threshold(ch, base, m.adc_max),
                why="TRIGGER_THRESHOLD {threshold} from the baseline: set again from the measured baseline at the run start",
                values={"threshold": str(ch.threshold)})
        else:
            put("SetChannelDCOffset", c, channel_dac(ch), why="DC_OFFSET {offset} %", values={"offset": f"{ch.dc_offset:g}"})
            put("SetChannelTriggerThreshold", c, absolute_threshold(ch, 0, m.adc_max),
                why="TRIGGER_THRESHOLD {threshold} (an ADC level, as with DC_OFFSET)", values={"threshold": str(ch.threshold)})
        put("SetTriggerPolarity", c, EDGE[ch.polarity], why="PULSE_POLARITY {polarity}", values={"polarity": ch.polarity})
    for mode, pair in pair_triggers(chmodes, enabled):
        a = ((pair & -pair).bit_length() - 1) & ~1          # the couple's even channel (pair may hold the odd one only)
        put("SetChannelSelfTrigger", mode, pair,
            why="CHANNEL_TRIGGER of channels {a}-{b} ({mode})" if pair else "",
            values={"a": str(a), "b": str(a + 1), "mode": TRGMODE_NAME[mode]} if pair else None)
    if cfg.run.extended_ttt:
        put("WriteRegister", REG_FRONT_PANEL, ETTT_DATA, mask=ETTT_MASK, optional=True,
            why="the 48-bit trigger time tag (0x811C bits 22-21 = 10)")
    if cfg.run.start == "sin_chain" and n > 1 and k < n - 1:
        put("WriteRegister", REG_FRONT_PANEL, RUN_OUT_DATA, mask=RUN_OUT_MASK,
            why="TRG-OUT sends this board's RUN to S-IN of the next board (0x811C bits 20-16)")
    delay = run_delay(cfg, k)
    if synchronized_start(cfg) or b.run_delay is not None:
        put("WriteRegister", REG_RUN_DELAY, delay, mask=0xFF,
            why="run start delay: {delay} x {step} ns = {ns} ns",
            values={"delay": str(delay), "step": f"{m.run_delay_step_ns:g}", "ns": f"{delay * m.run_delay_step_ns:g}"})
    for addr, data, mask in b.registers:
        put("WriteRegister", addr, data, mask=mask if mask != 0xFFFFFFFF else None, why="WRITE_REGISTER of the configuration")
    return out


def _why_ext(cfg: DaqConfig, k: int, ext: str) -> str:
    if ext == "DISABLED":
        return "EXTERNAL_TRIGGER DISABLED: TRG-IN is not used"
    if cfg.trigger.setup == "master":
        return "the master's trigger on TRG-IN" + (", passed on to the next board" if "TRGOUT" in ext else "")
    if cfg.trigger.setup == "logic_or":
        return "the common trigger of the logic unit on TRG-IN"
    if cfg.trigger.setup == "software":
        return "the first board's software trigger on TRG-IN" + (", passed on" if "TRGOUT" in ext else "")
    return f"EXTERNAL_TRIGGER {ext}"


def run_steps(cfg: DaqConfig, k: int, facts: models.Model | None = None) -> list[str]:
    """What the DAQ program does with the k-th board at the start of a run, after plan(): in words."""
    active = [b for _, b in cfg.active()]
    b, n = active[k], len(active)
    out = []
    chain = cfg.run.clock == "chain" and n > 1
    if chain:
        out.append("check the clock: " + ("internal (the master: SW2 = INT)" if k == 0 else
                                          "from CLK-IN (SW2 = EXT)") + ", PLL locked (0x8104)")
        out.append("Software Clock Sync (WriteRegister 0x813C), from the first board to the last")
    if models.is_s_version(b.model):
        out.append("no ADC calibration (an S version needs none)")
    elif chain or b.startup_calibration:
        out.append("Calibrate (the ADCs)" + (" (needed after the clock sync)" if chain and not b.startup_calibration else ""))
    if any(c.enabled and c.baseline == "level" for c in b.channels):
        out.append("BASELINE_LEVEL: software triggers, the baseline measured, the DC offset moved until it is at its "
                   "level, then the threshold set from it (as WaveDump)")
    mode = acquisition_mode(cfg, k)
    kind = start_kind(cfg, k)
    if mode != "SW_CONTROLLED":
        out.append(f"SetAcquisitionMode({mode})")
    if k == 0 and start_pulse(cfg):                     # (engine.start_with_pulse: the pulse, then the master's start)
        out.append("SendSWtrigger before its own start: the start pulse for the other boards (no board records it)")
    if kind == "command":
        out.append("SWStartAcquisition: the run starts" + (" (the last of the boards)" if n > 1 and k == 0 else ""))
    elif kind == "trigger":
        out.append("SWStartAcquisition arms it: it starts on its first TRG-IN pulse (that pulse is no trigger)")
    else:
        out.append("SWStartAcquisition arms it: it runs while its S-IN is high")
    return out


def live_setting(board: Board, channel: int, what: str, value: float, facts: models.Model | None = None) -> tuple[str, list]:
    """(CAENDigitizer call, args) that changes a channel's DC offset (DAC, 0-65535) or threshold (the register's ADC
    level) during a run."""
    m = facts_of(board, facts)
    if not 0 <= channel < len(board.channels):
        raise ConfigError(f"{board.name} has no channel {channel}")
    if value != int(value):
        raise ConfigError("a whole number")
    if what == "dc_offset":
        if not 0 <= value <= DAC_MAX:
            raise ConfigError(f"a DC offset is a DAC value from 0 to {DAC_MAX}")
        return "SetChannelDCOffset", [channel, int(value)]
    if what == "threshold":
        if not 0 <= value <= m.adc_max:
            raise ConfigError(f"a threshold is an ADC level from 0 to {m.adc_max}")
        return "SetChannelTriggerThreshold", [channel, int(value)]
    raise ConfigError(f"{what}: only dc_offset and threshold change during a run")


# ---- the check ----
def check_config(cfg: DaqConfig, check_paths: bool = True, facts: dict | None = None) -> list[Problem]:
    """What would make the run fail (errors) or look like a mistake (warnings). facts: name -> what each board said
    when it was last checked (model, channels, ...)."""
    out: list[Problem] = []
    err = lambda where, msg: out.append(Problem("error", where, msg))          # noqa: E731
    warn = lambda where, msg: out.append(Problem("warning", where, msg))       # noqa: E731
    r, t = cfg.run, cfg.trigger
    active = cfg.active()
    n = len(active)
    if not cfg.boards:
        err("boards", "there is no board")
    elif not active:
        err("boards", "every board is switched off")
    if r.clock not in CLOCKS:
        err("run.clock", f"must be one of {', '.join(CLOCKS)}")
    if r.start not in STARTS:
        err("run.start", f"must be one of {', '.join(STARTS)}")
    if r.duration_s < 0:
        err("run.duration_s", "must be 0 (until Stop) or more")
    if r.max_events < 0:
        err("run.max_events", "must be 0 (no limit) or more")
    if r.duration_s == 0 and r.max_events == 0:
        warn("run.duration_s", "the run goes on until someone presses Stop")
    if not 16 <= r.file_mb <= 1 << 20:
        err("run.file_mb", "must be from 16 to 1048576 MB")
    if not 1 <= r.hk_s <= 3600:
        err("run.hk_s", "must be from 1 to 3600 s")
    if not 8 <= r.sync_window_ns <= 10 ** 9:
        err("run.sync_window_ns", "must be from 8 ns to 1 s")
    if not 0.1 <= r.pll_timeout_s <= 30:
        err("run.pll_timeout_s", "must be from 0.1 s to 30 s")
    if not 0 <= r.temp_warn_c <= 127:
        err("run.temp_warn_c", "must be from 0 (no warning) to 127 °C")
    if r.write_raw and check_paths:
        d = os.path.expanduser(r.data_dir)
        if not r.data_dir:
            err("run.data_dir", "no data folder given")
        elif not os.path.isdir(d):
            err("run.data_dir", f"{d} does not exist (make it first)")
        elif not os.access(d, os.W_OK | os.X_OK):
            err("run.data_dir", f"the server cannot write in {d}")
    if r.data_dir and not os.path.isabs(os.path.expanduser(r.data_dir)):
        warn("run.data_dir", f"{r.data_dir} is not a whole path: give the whole path, e.g. ~/V17webDAQ_data")
    if not r.write_raw:
        warn("run.write_raw", "the data are not kept: only the live view")
        if r.wavedump_files:
            warn("run.wavedump_files", "WaveDump files are made from the data files after the run: without data "
                 "files there are none")
    if t.setup not in SETUPS:
        err("trigger.setup", f"must be one of {', '.join(SETUPS)}")
    if t.software_target not in SOFTWARE_TARGETS:
        err("trigger.software_target", "must be each or first")
    if t.external_cabling not in EXTERNAL_CABLINGS:
        err("trigger.external_cabling", "must be chain or fanout")
    if not 0 <= t.software_rate_hz <= 1000:
        err("trigger.software_rate_hz", "must be from 0 (none) to 1000 Hz")
    if t.setup == "software" and t.software_rate_hz <= 0:
        err("trigger.software_rate_hz", "the setup software needs a rate of software triggers (more than 0 Hz)")
    elif t.setup == "software" and t.software_target == "each" and n > 1:
        warn("trigger.software_target", "each board gets its own software triggers: the boards record different "
             "moments (fine for pedestals); for the same moment choose 'first' and the TRG-OUT -> TRG-IN cables")
    if t.software_rate_hz > 0 and not software_targets(cfg):
        warn("trigger.software_rate_hz", "in this trigger setup no board takes software triggers (they would reach one "
             "board only): the rate is not used")
    # a board switched off between boards of the run: the chains' cables go through it, but it is not programmed
    on = [i for i, b in enumerate(cfg.boards) if b.enabled]
    chains = [x for x, used in (("TRG-OUT → TRG-IN", chained_trigger(cfg)), ("TRG-OUT → S-IN", r.start == "sin_chain"),
                                 ("CLK-OUT → CLK-IN", r.clock == "chain")) if used]
    if len(on) > 1 and chains:
        for i in range(on[0] + 1, on[-1]):
            if not cfg.boards[i].enabled:
                warn(f"boards[{i}].enabled", f"{cfg.boards[i].name} is switched off but sits between boards that are on. "
                     f"The {' and '.join(chains)} cables go through it, and switched off it is not programmed (its "
                     "TRG-OUT sends what it was last set to): take it out of the chain or switch it on")
    # the clocks and the start
    if n > 1 and r.clock == "chain" and r.start == "software":
        warn("run.start", "with the clock chain the boards share one clock, but started one after another by software "
             "their time tags count from different moments (milliseconds apart): the event building lines them up by "
             "their first common events; for one common zero choose first_trigger, sin_chain or sin_fanout")
    if n > 1 and r.start == "first_trigger" and not (chained_trigger(cfg) or
                                                     (t.setup == "external" and t.external_cabling == "fanout")):
        err("run.start", "first_trigger needs a pulse on every TRG-IN: the trigger chain from the first board (setups "
                         "master, external with chain cabling, software to the first board) or an external fan-out")
    if n > 1 and r.start == "sin_chain":
        if chained_trigger(cfg) or t.setup == "logic_or":
            err("run.start", "with sin_chain every TRG-OUT carries its board's run signal to the next S-IN, so TRG-OUT "
                             "cannot carry triggers: use an external fan-out into every TRG-IN, software triggers to "
                             "each board, or another start")
        elif t.setup == "wavedump" and any(uses_trg_out_for_triggers(cfg, k) for k in range(n - 1)):
            warn("run.start", "with sin_chain TRG-OUT carries the run signal: the settings that send triggers on "
                              "TRG-OUT (ACQUISITION_AND_TRGOUT, TRGOUT_ONLY) send nothing out")
    if r.start == "sin_fanout":
        warn("run.start", "sin_fanout: the run is the gate on S-IN (start when it goes high, stop when it goes low); "
                          "the DAQ arms the boards and waits for it")
    if r.clock == "chain" and n < 2:
        warn("run.clock", "one board: no clock chain is needed")
    if n > 1 and common_trigger(cfg):
        levels = {b.fpio_level for _, b in active}
        if len(levels) > 1:
            err("boards", "the boards pass triggers to each other but have different FPIO_LEVEL (NIM and TTL): give them "
                          "the same")
    names, lower, branches, links = set(), {}, {}, {}
    windows = []
    for i, b in enumerate(cfg.boards):
        w = f"board {b.name or i + 1}"
        name = b.name or ""
        if not NAME_RE.match(name):
            err(f"boards[{i}].name", "a name of letters, digits, _ . - (at most 32), starting with a letter or digit")
        elif name.lower() == "built":
            err(f"boards[{i}].name", f"{name} is the name of the file with every board per trigger (RUN_built.root)")
        elif name.lower().endswith("_wavedump"):
            err(f"boards[{i}].name", f"{name} ends like the folders of the WaveDump files (RUN_BOARD_wavedump)")
        elif PART_RE.search(name):
            err(f"boards[{i}].name", f"{name} ends in _ and 3 digits like the further files of a board (RUN_b0_001.raw)")
        elif name in names:
            err(f"boards[{i}].name", f"{name} is used twice")
        elif name.lower() in lower:
            err(f"boards[{i}].name", f"{name} and {lower[name.lower()]} differ only in upper and lower case: their files "
                                     "would be one on disks that do not tell them apart")
        elif branch_name(name) in branches:
            err(f"boards[{i}].name", f"{name} and {branches[branch_name(name)]} are both {branch_name(name)} in the file "
                                     "with every board per trigger")
        names.add(name)
        lower.setdefault(name.lower(), name)
        branches.setdefault(branch_name(name), name)
        if not b.enabled:
            continue
        if b.link not in LINKS:
            err(f"boards[{i}].link", f"must be one of {', '.join(LINKS)}")
        if not 0 <= b.link_num <= 255:
            err(f"boards[{i}].link_num", "must be from 0 to 255")
        if not 0 <= b.node <= 7:
            err(f"boards[{i}].node", "a CONET node is from 0 to 7")
        if not 0 <= b.vme_base <= 0xFFFFFFFF:
            err(f"boards[{i}].vme_base", "a VME base address has 32 bits")
        elif b.vme_base & 0xFFFF:
            err(f"boards[{i}].vme_base", f"0x{b.vme_base:08X}: a VME base address ends in 0000 (the rotary switches give "
                                         "its 4 upper hex digits)")
        if b.link == "ETH_V4718" and not b.host:
            err(f"boards[{i}].host", "the V4718's host name or IP address")
        where = (b.link, b.host if b.link == "ETH_V4718" else (b.pid if b.link in ("USB_A4818", "USB_V4718") else b.link_num),
                 b.node, b.vme_base)
        if where in links:
            err(f"boards[{i}].vme_base", f"{name} and {links[where]} have the same link and VME base address")
        links.setdefault(where, name)
        m = models.model(b.model)
        if m is None:
            err(f"boards[{i}].model", f"{b.model} is not a board V17webDAQ knows ({', '.join(models.CHOICES)}; also their "
                                      "B, C, D and S versions)")
            continue
        if models.is_vme(b.model) and b.link == "USB" and not b.vme_base:
            err(f"boards[{i}].vme_base", f"a {b.model} is reached over the VME bus of the bridge (V1718): give its VME base "
                                         "address")
        if not models.is_vme(b.model) and b.vme_base:
            warn(f"boards[{i}].vme_base", f"a {b.model} has no VME bus: the base address is 0")
        fact = (facts or {}).get(b.name)
        if fact and fact.get("model") and models.family(fact["model"]) != m.family:
            err(f"boards[{i}].model", f"the board at {address_text(b)} said it is a {fact['model']}, not a {b.model}")
        if fact and fact.get("channels") and fact["channels"] != len(b.channels):
            err(f"boards[{i}].n_channels", f"the board at {address_text(b)} said it has {fact['channels']} channels, not "
                                           f"{len(b.channels)} (Use what the boards said)")
        k = next((j for j, (_, x) in enumerate(active) if x is b), None)
        for f_, choices in (("external_trigger", EXTERNAL_MODES), ("fpio_level", IO_LEVELS),
                            ("output_format", OUTPUT_FORMATS)):
            if getattr(b, f_) not in choices:
                err(f"boards[{i}].{f_}", f"must be one of {', '.join(choices)}")
        if not 10 <= b.record_length <= m.memory_samples:
            err(f"boards[{i}].record_length", f"must be from 10 to {m.memory_samples:,} samples")
        elif b.record_length % m.record_step:
            warn(f"boards[{i}].record_length", f"not a multiple of {m.record_step}: the board makes it "
                                               f"{-(-b.record_length // m.record_step) * m.record_step} samples")
        if not 0 <= b.post_trigger <= 100:
            err(f"boards[{i}].post_trigger", "must be from 0 to 100 %")
        if not 1 <= b.max_events_blt <= 1023:
            err(f"boards[{i}].max_events_blt", "must be from 1 to 1023")
        if b.use_interrupt:
            warn(f"boards[{i}].use_interrupt", "USE_INTERRUPT is not used: V17webDAQ polls the boards")
        if b.run_delay is not None and not 0 <= b.run_delay <= 255:
            err(f"boards[{i}].run_delay", "must be from 0 to 255 steps")
        if not 0 <= b.n_channels <= MAX_CHANNELS:
            err(f"boards[{i}].n_channels", f"must be from 1 to {MAX_CHANNELS} (0: the model's usual number)")
        if len(b.channels) != (b.n_channels or models.usual_channels(b.model)):
            err(f"boards[{i}].channels", f"{w} has {b.n_channels or models.usual_channels(b.model)} channels, not "
                                         f"{len(b.channels)}")
        en = [c for c in b.channels if c.enabled]
        if not en:
            err(f"boards[{i}].channels", f"{w}: no channel is read out (ENABLE_INPUT)")
        for c, ch in enumerate(b.channels):
            cw = f"boards[{i}].channels[{c}]"
            if ch.baseline not in BASELINE_MODES:
                err(f"{cw}.baseline", "must be level (BASELINE_LEVEL) or offset (DC_OFFSET)")
            if not 0 <= ch.baseline_level <= 100:
                err(f"{cw}.baseline_level", "must be from 0 to 100 %")
            elif ch.baseline == "level" and not 5 <= ch.baseline_level <= 95 and ch.enabled:
                warn(f"{cw}.baseline_level", "WaveDump advises a margin of 10 % at both ends (the baseline may not reach "
                                             "this level)")
            if not -50 <= ch.dc_offset <= 50:
                err(f"{cw}.dc_offset", "must be from -50 to 50 %")
            if ch.trigger not in TRIGGER_MODES:
                err(f"{cw}.trigger", f"must be one of {', '.join(TRIGGER_MODES)}")
            if ch.polarity not in POLARITIES:
                err(f"{cw}.polarity", "must be POSITIVE or NEGATIVE")
            if not 0 <= ch.threshold <= m.adc_max:
                err(f"{cw}.threshold", f"must be from 0 to {m.adc_max}")
            elif ch.baseline == "level" and ch.enabled and ch.threshold >= m.adc_max // 2:
                warn(f"{cw}.threshold", f"{ch.threshold} counts from the baseline is more than half the ADC range: with "
                                        "BASELINE_LEVEL the threshold counts from the baseline (with DC_OFFSET it is an "
                                        "ADC level)")
        if k is not None:
            _, _, modes = trigger_settings(cfg, k)
            trig = [c for c, (ch, mo) in enumerate(zip(b.channels, modes)) if ch.enabled and mo != "DISABLED"]
            pols = {b.channels[c].polarity for c in trig}
            if len(pols) > 1:
                warn(f"boards[{i}].channels", f"{w}: its triggering channels have both polarities, but a 725/730 has one "
                                              "self-trigger polarity for the whole board (the last channel's is used)")
            for c in trig:
                ch = b.channels[c]
                if ch.baseline == "offset":
                    base = expected_baseline(ch, m.adc_max)
                    if (ch.polarity == "POSITIVE" and ch.threshold <= base) or \
                            (ch.polarity == "NEGATIVE" and ch.threshold >= base):
                        warn(f"boards[{i}].channels[{c}].threshold",
                             f"with DC_OFFSET {ch.dc_offset:g} % the baseline is near {base:.0f}: an ADC threshold of "
                             f"{ch.threshold} is on the wrong side and triggers all the time")
            own = t.setup in ("wavedump", "logic_or") or (t.setup == "master" and k == 0)
            if own and t.setup != "wavedump" and not trig:
                err(f"boards[{i}].channels", f"{w}: no channel takes part in the board's trigger (CHANNEL_TRIGGER is "
                                             "DISABLED on every channel read out)")
            if t.setup == "wavedump":
                ext, _, _ = trigger_settings(cfg, k)
                if not trig and ext == "DISABLED" and k not in software_targets(cfg):
                    warn(f"boards[{i}].channels", f"{w}: nothing triggers it (no CHANNEL_TRIGGER, EXTERNAL_TRIGGER "
                                                  "DISABLED, no software triggers): it records no event")
        for j, (addr, data, mask) in enumerate(b.registers):
            if not 0 <= addr <= 0xFFFF or addr % 4:
                err(f"boards[{i}].registers[{j}]", f"0x{addr:X} is not a register address (16 bits, a multiple of 4)")
            if not 0 <= data <= 0xFFFFFFFF or not 0 <= mask <= 0xFFFFFFFF:
                err(f"boards[{i}].registers[{j}]", "data and mask have 32 bits")
            if addr in (0xEF24, 0xEF28, 0xEF34, 0x8100):
                warn(f"boards[{i}].registers[{j}]", f"WRITE_REGISTER 0x{addr:X}: a reset, clear or the acquisition control "
                                                    "itself; the DAQ program sets these")
        windows.append((b.name, b.record_length * m.sample_ns, pre_trigger(b) * m.sample_ns))
    if len(windows) > 1 and common_trigger(cfg):
        lengths = {round(x[1]) for x in windows}
        pres = {round(x[2]) for x in windows}
        if len(lengths) > 1 or len(pres) > 1:
            warn("boards", "the boards take the same trigger but record different time windows: "
                 + ", ".join(f"{nm} {ln / 1000:g} µs ({p / 1000:g} before)" for nm, ln, p in windows))
    return out


def address_text(b: Board) -> str:
    """The board's link and address as WaveDump's OPEN line has them."""
    if b.link == "USB":
        return f"USB {b.link_num} 0x{b.vme_base:08X}"
    if b.link == "PCI":
        return f"PCI {b.link_num} {b.node} 0x{b.vme_base:08X}"
    if b.link == "ETH_V4718":
        return f"ETH_V4718 {b.host} {b.node} 0x{b.vme_base:08X}"
    return f"{b.link} {b.pid} {b.node} 0x{b.vme_base:08X}"
