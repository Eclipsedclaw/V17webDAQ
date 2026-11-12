"""CAEN's CAENDigitizer library (libCAENDigitizer.so, with CAENComm and CAENVMELib under it: the libraries WaveDump
uses), called through ctypes: only the functions V17webDAQ needs, with the signatures of CAENDigitizer.h (2.18).

The library is found by its name (libCAENDigitizer.so) in the folders of LD_LIBRARY_PATH and the system's (CAEN's
installers put it in /usr/lib), or in the folder given to load(). Every call returns CAENDigitizer's error code;
call() raises CaenError with the code and its name for any code but 0.
"""

from __future__ import annotations

import ctypes
import os
from ctypes import POINTER, byref, c_char, c_char_p, c_int, c_int32, c_uint16, c_uint32, c_void_p

ERRORS = {0: "Success", -1: "CommError", -2: "GenericError", -3: "InvalidParam", -4: "InvalidLinkType",
          -5: "InvalidHandle", -6: "MaxDevicesError", -7: "BadBoardType", -8: "BadInterruptLev", -9: "BadEventNumber",
          -10: "ReadDeviceRegisterFail", -11: "WriteDeviceRegisterFail", -13: "InvalidChannelNumber",
          -14: "ChannelBusy", -15: "FPIOModeInvalid", -16: "WrongAcqMode", -17: "FunctionNotAllowed", -18: "Timeout",
          -19: "InvalidBuffer", -20: "EventNotFound", -21: "InvalidEvent", -22: "OutOfMemory",
          -23: "CalibrationError", -24: "DigitizerNotFound", -25: "DigitizerAlreadyOpen", -26: "DigitizerNotReady",
          -27: "InterruptNotConfigured", -28: "DigitizerMemoryCorrupted", -29: "DPPFirmwareNotSupported",
          -30: "InvalidLicense", -31: "InvalidDigitizerStatus", -32: "UnsupportedTrace", -33: "InvalidProbe",
          -34: "UnsupportedBaseAddress", -99: "NotYetImplemented"}
SLAVE_TERMINATED_READOUT_MBLT = 0       # CAEN_DGTZ_ReadMode_t
ETH_V4718 = 6                           # CAEN_DGTZ_ConnectionType: the one whose argument is a host name


class CaenError(RuntimeError):
    def __init__(self, what: str, code: int):
        self.code = code
        self.name = ERRORS.get(code, f"error {code}")
        super().__init__(f"{what}: {self.name} ({code})")


class BoardInfo(ctypes.Structure):
    """CAEN_DGTZ_BoardInfo_t."""
    _fields_ = [("ModelName", c_char * 12), ("Model", c_uint32), ("Channels", c_uint32), ("FormFactor", c_uint32),
                ("FamilyCode", c_uint32), ("ROC_FirmwareRel", c_char * 20), ("AMC_FirmwareRel", c_char * 40),
                ("SerialNumber", c_uint32), ("MezzanineSerNum", (c_char * 8) * 4), ("PCB_Revision", c_uint32),
                ("ADC_NBits", c_uint32), ("SAMCorrectionDataLoaded", c_uint32), ("CommHandle", c_int),
                ("VMEHandle", c_int), ("License", c_char * 17)]


# name: argument types (all return CAEN_DGTZ_ErrorCode, an int)
SIGNATURES = {
    "OpenDigitizer2": (c_int, c_void_p, c_int, c_uint32, POINTER(c_int)),
    "CloseDigitizer": (c_int,),
    "GetInfo": (c_int, POINTER(BoardInfo)),
    "Reset": (c_int,),
    "ClearData": (c_int,),
    "WriteRegister": (c_int, c_uint32, c_uint32),
    "ReadRegister": (c_int, c_uint32, POINTER(c_uint32)),
    "SendSWtrigger": (c_int,),
    "SWStartAcquisition": (c_int,),
    "SWStopAcquisition": (c_int,),
    "SetRecordLength": (c_int, c_uint32),           # variadic in C; the 725/730 take the size alone
    "GetRecordLength": (c_int, POINTER(c_uint32)),
    "SetPostTriggerSize": (c_int, c_uint32),
    "GetPostTriggerSize": (c_int, POINTER(c_uint32)),
    "SetIOLevel": (c_int, c_int),
    "SetMaxNumEventsBLT": (c_int, c_uint32),
    "SetAcquisitionMode": (c_int, c_int),
    "SetExtTriggerInputMode": (c_int, c_int),
    "SetSWTriggerMode": (c_int, c_int),
    "SetChannelEnableMask": (c_int, c_uint32),
    "GetChannelEnableMask": (c_int, POINTER(c_uint32)),
    "SetChannelDCOffset": (c_int, c_uint32, c_uint32),
    "GetChannelDCOffset": (c_int, c_uint32, POINTER(c_uint32)),
    "SetChannelTriggerThreshold": (c_int, c_uint32, c_uint32),
    "GetChannelTriggerThreshold": (c_int, c_uint32, POINTER(c_uint32)),
    "SetChannelSelfTrigger": (c_int, c_int, c_uint32),
    "SetTriggerPolarity": (c_int, c_uint32, c_int),
    "MallocReadoutBuffer": (c_int, POINTER(c_void_p), POINTER(c_uint32)),
    "FreeReadoutBuffer": (POINTER(c_void_p),),
    "ReadData": (c_int, c_int, c_void_p, POINTER(c_uint32)),
    "Calibrate": (c_int,),
    "ReadTemperature": (c_int, c_int32, POINTER(c_uint32)),
    "SWRelease": (c_char_p,),
}
# the calls that config.plan() makes, with their integer arguments (the rest are made by name below)
PLAN_CALLS = ("Reset", "SetRecordLength", "SetPostTriggerSize", "SetIOLevel", "SetMaxNumEventsBLT",
              "SetAcquisitionMode", "SetExtTriggerInputMode", "SetSWTriggerMode", "SetChannelEnableMask",
              "SetChannelDCOffset", "SetChannelTriggerThreshold", "SetChannelSelfTrigger", "SetTriggerPolarity",
              "WriteRegister", "SendSWtrigger", "Calibrate", "ClearData", "SWStartAcquisition", "SWStopAcquisition")


class Library:
    """libCAENDigitizer.so with the functions of SIGNATURES."""

    def __init__(self, folder: str = ""):
        name = "libCAENDigitizer.so"
        path = os.path.join(folder, name) if folder else name
        try:
            self.lib = ctypes.CDLL(path, mode=ctypes.RTLD_GLOBAL)
        except OSError as err:
            raise OSError(f"CAENDigitizer cannot be loaded ({err}): install CAENVMELib, CAENComm and CAENDigitizer from "
                          "CAEN's site (as for WaveDump), or give their folder on the Settings page") from None
        self.fn = {}
        for fname, argtypes in SIGNATURES.items():
            try:
                f = getattr(self.lib, f"CAEN_DGTZ_{fname}")
            except AttributeError:
                continue                    # an older library: the call reports it when it is needed
            f.argtypes = list(argtypes)
            f.restype = c_int
            self.fn[fname] = f

    def call(self, fname: str, *args) -> int:
        f = self.fn.get(fname)
        if f is None:
            raise CaenError(f"CAEN_DGTZ_{fname} (not in this CAENDigitizer)", -99)
        code = f(*args)
        if code != 0:
            raise CaenError(f"CAEN_DGTZ_{fname}", code)
        return code

    def release(self) -> str:
        buf = ctypes.create_string_buffer(64)
        try:
            self.call("SWRelease", buf)
        except CaenError:
            return ""
        return buf.value.decode(errors="replace")


_LIBS: dict[str, Library] = {}


def load(folder: str = "") -> Library:
    """The library (loaded once per folder)."""
    lib = _LIBS.get(folder)
    if lib is None:
        lib = _LIBS[folder] = Library(folder)
    return lib


class Digitizer:
    """One open board: its handle and the calls on it."""

    def __init__(self, lib: Library, link_type: int, arg, node: int, vme_base: int):
        self.lib = lib
        self.handle = c_int(-1)
        if link_type == ETH_V4718:
            host = ctypes.create_string_buffer(str(arg).encode())
            ptr = ctypes.cast(host, c_void_p)
            self._keep = host
        else:
            num = c_uint32(int(arg))
            ptr = ctypes.cast(byref(num), c_void_p)
            self._keep = num
        lib.call("OpenDigitizer2", int(link_type), ptr, int(node), c_uint32(int(vme_base) & 0xFFFFFFFF),
                 byref(self.handle))
        self.buffer = c_void_p()
        self.buffer_size = c_uint32(0)

    def call(self, fname: str, *args) -> None:
        """A call with integer arguments after the handle (the calls of config.plan())."""
        self.lib.call(fname, self.handle, *[int(a) for a in args])

    def info(self) -> BoardInfo:
        bi = BoardInfo()
        self.lib.call("GetInfo", self.handle, byref(bi))
        return bi

    def read_register(self, address: int) -> int:
        v = c_uint32(0)
        self.lib.call("ReadRegister", self.handle, c_uint32(address), byref(v))
        return int(v.value)

    def write_register(self, address: int, value: int) -> None:
        self.lib.call("WriteRegister", self.handle, c_uint32(address), c_uint32(value & 0xFFFFFFFF))

    def get(self, fname: str, *args) -> int:
        """A Get... call whose last argument is a uint32 the library fills."""
        v = c_uint32(0)
        self.lib.call(fname, self.handle, *[c_uint32(int(a)) for a in args], byref(v))
        return int(v.value)

    def temperature(self, channel: int) -> int:
        v = c_uint32(0)
        self.lib.call("ReadTemperature", self.handle, c_int32(channel), byref(v))
        return int(ctypes.c_int32(v.value).value)

    def malloc_buffer(self) -> int:
        if not self.buffer:
            self.lib.call("MallocReadoutBuffer", self.handle, byref(self.buffer), byref(self.buffer_size))
        return int(self.buffer_size.value)

    def read_data(self) -> bytes:
        """One block transfer (at most MAX_NUM_EVENTS_BLT whole events); b"" when the board has none."""
        size = c_uint32(0)
        self.lib.call("ReadData", self.handle, SLAVE_TERMINATED_READOUT_MBLT, self.buffer, byref(size))
        return ctypes.string_at(self.buffer, size.value) if size.value else b""

    def close(self) -> None:
        if self.buffer:
            try:
                self.lib.call("FreeReadoutBuffer", byref(self.buffer))
            except CaenError:
                pass
            self.buffer = c_void_p()
        if self.handle.value >= 0:
            try:
                self.lib.call("CloseDigitizer", self.handle)
            finally:
                self.handle = c_int(-1)
