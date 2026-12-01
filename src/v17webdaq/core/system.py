"""Small facts about the computer: memory, a DAQ program already running, free disk space, writable folders, and why
the V1718's USB device cannot be opened."""

from __future__ import annotations

import grp
import os
import pwd
import shutil
import stat
from pathlib import Path

# v1718_access.sh beside run_web.sh, in the source folder and in every build (src/v17webdaq/core/system.py)
ACCESS_SCRIPT = Path(__file__).resolve().parents[3] / "v1718_access.sh"


def memory() -> dict[str, float]:
    """Memory in use as 1 - MemAvailable/MemTotal."""
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            key, value = line.split(":", 1)
            info[key] = int(value.split()[0])          # kB
    total, avail = info["MemTotal"], info["MemAvailable"]
    return {"used_percent": 100.0 * (total - avail) / total,
            "available_gib": avail / 1048576,
            "swap_used_mib": (info.get("SwapTotal", 0) - info.get("SwapFree", 0)) / 1024}


def is_daq_run(argv: list[str], marker: str = "v17webdaq.daq run") -> bool:
    """argv is a DAQ run on the real boards: PYTHON -m v17webdaq.daq run ... (marker: the module and the command),
    without --simulate. Not a line that only contains the text (grep, an editor, the wrapper, a shell), and not a
    simulated run, which touches no board (on a shared computer other people's test runs must not block a run)."""
    want = ["-m"] + marker.split()
    if len(argv) < 1 + len(want) or argv[1:1 + len(want)] != want:
        return False
    if not os.path.basename(argv[0]).startswith("python"):
        return False
    return not any(a == "--simulate" or a.startswith("--simulate=") for a in argv[1 + len(want):])


def running_daq(marker: str = "v17webdaq.daq run") -> list[tuple[int, str]]:
    """(pid, command line) of every DAQ run on the real boards (is_daq_run), except this process and its parent."""
    found = []
    skip = {os.getpid(), os.getppid()}
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) in skip:
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
        except OSError:
            continue
        if is_daq_run(argv, marker):
            found.append((int(entry), " ".join(argv)))
    return found


def disk_free(path: str) -> int | None:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def folder_writable(path: str) -> bool:
    """True if path is a folder this user can write in, or one that can be made: its first existing parent
    is a writable folder."""
    path = os.path.abspath(path)
    while not os.path.exists(path):
        parent = os.path.dirname(path)
        if parent == path:
            return False
        path = parent
    return os.path.isdir(path) and os.access(path, os.W_OK | os.X_OK)


def _name(lookup, number: int) -> str:
    try:
        return lookup(number)[0]
    except KeyError:
        return str(number)


def v1718_problem(link_num: int, dev: str = "/dev", sysfs: str = "/sys") -> str:
    """Why this program cannot open the CAEN USB device of USB link N (/dev/usb/v1718_N: a V1718, a V3718 or a desktop
    digitizer's own USB), or "" when it can. CAEN's libraries call all of these DEVICE_NOT_FOUND or CommError."""
    name = f"v1718_{int(link_num)}"
    path = os.path.join(dev, "usb", name)
    check = f"{ACCESS_SCRIPT} --check" if ACCESS_SCRIPT.is_file() else "v1718_access.sh --check"
    if not os.path.isdir(os.path.join(sysfs, "module", "CAENUSBdrvB")):
        return ("the CAEN USB driver CAENUSBdrvB is not loaded: sudo modprobe CAENUSBdrvB (after a kernel update the "
                f"driver may be missing for the new kernel; {check} tells)")
    if not os.path.exists(path):
        try:
            there = sorted(n for n in os.listdir(os.path.join(sysfs, "class", "usbmisc")) if n.startswith("v1718_"))
        except OSError:
            there = []
        if name in there:
            return (f"the device is there, but not {path}, the path CAEN's libraries open (a udev rule makes it): "
                    f"sudo {ACCESS_SCRIPT if ACCESS_SCRIPT.is_file() else 'v1718_access.sh'}")
        if there:
            return f"there is no {path}, only {', '.join(there)}: is the board's link number right?"
        return f"there is no {path}: no V1718 on the USB bus (is the crate on and the USB cable in? lsusb shows 0547:1002)"
    if os.access(path, os.R_OK | os.W_OK):
        return ""
    st = os.stat(path)
    me = _name(pwd.getpwuid, os.getuid())
    owner, group = _name(pwd.getpwuid, st.st_uid), _name(grp.getgrgid, st.st_gid)
    what = f"{path} is {owner}:{group} {stat.S_IMODE(st.st_mode):04o}"
    try:
        member = me in grp.getgrgid(st.st_gid).gr_mem
    except KeyError:
        member = False
    if st.st_gid != 0 and member and st.st_gid not in os.getgroups() and st.st_gid != os.getegid():
        return (f"{what}: {me} is in the group {group}, but this program started before that, so it does not have the "
                "group: restart it (the service: sudo systemctl restart v17webdaq)")
    if st.st_gid == 0 or group == owner:
        return f"{what}: only {owner} may open it (a udev rule may give it away: {check})"
    return (f"{what} and {me} is not in the group {group}: sudo usermod -aG {group} {me}, then restart the service "
            f"(sudo systemctl restart v17webdaq); {check} says more")
