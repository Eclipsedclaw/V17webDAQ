"""The CAEN digitizers V17webDAQ knows: the x725 and x730 families (VME V1725/VX1725 and V1730/VX1730, desktop
DT5725/DT5730, NIM N6725/N6730, and their B, C, D and S versions) running the waveform recording firmware, the one
WaveDump uses. A connected board tells its own facts (CAEN_DGTZ_GetInfo: model name, family code, channels, ADC
bits, serial number, firmware), and those count; these are for the Configuration page and the simulator, before a
board has been asked.

Sources: CAEN UM5118 (725-730 waveform recording firmware registers, rev. 4), UM3148 (DT5730/DT5725 user manual,
rev. 8), UM2091 (WaveDump user manual, rev. 21), CAENDigitizerType.h (CAENDigitizer 2.18).
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

FAMILY_CODES = {14: "725", 11: "730"}       # CAEN_DGTZ_BoardFamilyCode_t: XX725 = 14, XX730 = 11
VME_FORMS = ("V", "VX")
FORMS = ("V", "VX", "DT", "N")              # VME, VME64X, desktop, NIM


@dataclass(frozen=True)
class Model:
    family: str                 # "725" or "730"
    family_code: int            # CAENDigitizer's family code
    adc_bits: int               # 14
    sample_ns: float            # one sample: 4 ns (250 MS/s) on a 725, 2 ns (500 MS/s) on a 730
    trigger_clock_ns: float     # the trigger logic clock (couple pulse width, majority window): 16 ns / 8 ns
    post_trigger_unit: int      # post-trigger register 0x8114 counts N samples: 2 on a 725, 4 on a 730
    run_delay_step_ns: float    # one step of the run start delay 0x8170: 32 ns on a 725, 16 ns on a 730
    text: str
    input_vpp: float = 2.0      # the input range (2 Vpp; 0.5 Vpp with register 0x1n28)
    ttt_ns: float = 8.0         # one unit of the trigger time tag (it counts at 125 MHz and is read every 16 ns)
    record_step: int = 10       # the record length is a multiple of 10 samples (Custom Size N_LOC x 10)
    memory_samples: int = 640 * 1024 - 10   # one channel's memory with a single buffer (640 kS versions)

    @property
    def adc_max(self) -> int:
        return (1 << self.adc_bits) - 1

    @property
    def msps(self) -> float:
        return 1000.0 / self.sample_ns

    @property
    def mv_per_adc(self) -> float:
        return self.input_vpp * 1000.0 / (1 << self.adc_bits)


MODELS = {
    "725": Model("725", 14, 14, 4.0, 16.0, 2, 32.0, "14 bit, 250 MS/s"),
    "730": Model("730", 11, 14, 2.0, 8.0, 4, 16.0, "14 bit, 500 MS/s"),
}
CHOICES = ["V1725", "VX1725", "DT5725", "N6725", "V1730", "VX1730", "DT5730", "N6730"]
_NAME_RE = re.compile(r"^(VX|V|DT|N)?([0-9]{4})([A-Z]*)$")
_SERIES = {"1": ("V", "VX"), "5": ("DT",), "6": ("N",)}


def _parts(name: str):
    m = _NAME_RE.match(str(name).strip().upper().replace(" ", ""))
    if not m:
        return None
    form, digits, suffix = m.group(1) or "", m.group(2), m.group(3)
    if digits[1:] not in ("725", "730") or digits[0] not in _SERIES:
        return None
    if form and form not in _SERIES[digits[0]]:
        return None
    return form or _SERIES[digits[0]][0], digits, suffix


def family(name: str) -> str | None:
    """'V1725', 'VX1725B', 'DT5730S', '1725' -> '725' or '730'; None for a board V17webDAQ does not know."""
    p = _parts(name)
    return p[1][1:] if p else None


def model(name: str) -> Model | None:
    fam = family(name)
    return MODELS[fam] if fam else None


def form(name: str) -> str:
    """V, VX, DT or N ("" for an unknown name)."""
    p = _parts(name)
    return p[0] if p else ""


def is_vme(name: str) -> bool:
    return form(name) in VME_FORMS


def is_s_version(name: str) -> bool:
    """The S versions (V1725S, V1725BS, DT5730S, ...) need no ADC calibration."""
    p = _parts(name)
    return bool(p and "S" in p[2])


def usual_channels(name: str) -> int:
    """16 inputs on the VME boards, 8 on the desktop and NIM ones (there are 8-channel VME versions too: a
    connected board says how many it has)."""
    return 16 if is_vme(name) or not form(name) else 8


def from_board(info: dict) -> Model:
    """The facts a connected board gave (boards.identify()), as a Model: its family from the family code or the
    model name; the ADC bits from the board."""
    fam = FAMILY_CODES.get(info.get("family_code")) or family(info.get("model", "")) or "725"
    base = MODELS[fam]
    bits = int(info.get("adc_bits") or base.adc_bits)
    return Model(base.family, base.family_code, bits, base.sample_ns, base.trigger_clock_ns, base.post_trigger_unit,
                 base.run_delay_step_ns, base.text, base.input_vpp, base.ttt_ns, base.record_step, base.memory_samples)


def table() -> list[dict]:
    return [dict(asdict(m), adc_max=m.adc_max, mv_per_adc=m.mv_per_adc, msps=m.msps) for m in MODELS.values()]
