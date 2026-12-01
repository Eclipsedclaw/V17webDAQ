# Install, update and versions

Back to the [README](README.md).

V17webDAQ is installed on the **DAQ computer**: the one the V1718's USB cable is plugged into. Only that computer can reach the boards; everyone else opens the page through ssh. A new computer needs the steps below once. Steps 1–4 are the same as for WaveDump: skip what the computer (or the board) has already.

| Step | What | Run by |
|---|---|---|
| [1](#1-the-computers-packages) | the computer's packages: git, Python 3.11 or newer, the tools to build the driver | sudo |
| [2](#2-the-caen-libraries) | the CAEN libraries: CAENVMELib, CAENComm, CAENDigitizer | sudo |
| [3](#3-the-v1718s-usb-driver) | the V1718's USB driver, CAENUSBdrvB | sudo |
| [4](#4-the-boards) | the boards: firmware, PLL file, switches (once per board) | CAEN Toolbox |
| [5](#5-the-code) | the code: `git clone` | you |
| [6](#6-setupsh-the-packages-and-the-python-environment) | `./setup.sh`: the Python packages and the environment of the source folder | you, **never sudo** |
| [7](#7-buildsh-the-build-and-the-service) | `sudo ./build.sh`: the build in `/opt/V17webDAQ` and the service `v17webdaq` | sudo |
| [8](#8-open-the-page) | open the page | your own computer |
| [9](#9-the-first-run-with-the-boards) | the first run with the boards | the page |

On a computer that runs WaveDump already, steps 5–7 are all:

```bash
git clone https://github.com/Eclipsedclaw/V17webDAQ.git && cd V17webDAQ
./setup.sh                                              # as yourself, no sudo: needs https://pypi.org
sudo ./build.sh --service-user ACCOUNT --admin NAME     # the build and the service
```

**The service takes the data, not a test page.** `./run_web.sh serve` in the source folder starts a page of your own (your own settings and accounts; with the simulator on, simulated boards) for trying things out. The service of step 7 runs all the time, starts at boot, and keeps a run going when the server restarts. Only one program at a time can have the V1718: close WaveDump before a run.

## What the computer needs

- Linux on x86_64 with systemd, glibc 2.28 or newer and Python 3.11 or newer. Tested on Debian 12 with Python 3.11 (the lab's server); the Python packages exist for Python 3.11 to 3.14, and CAEN builds its USB driver for Debian, Ubuntu, RHEL (AlmaLinux, Rocky) and Fedora. On another system, `./run_tests.sh` (step 6) shows whether everything works.
- sudo, for steps 1–3 and 7.
- Internet access to https://pypi.org for step 6, or the `wheels/` folder from another computer (step 6).
- A free account on https://www.caen.it for CAEN's downloads.

## 1. The computer's packages

Debian or Ubuntu:

```bash
sudo apt update
sudo apt install git python3 python3-venv libusb-1.0-0 build-essential dkms linux-headers-$(uname -r)
python3 -V                                  # 3.11 or newer
```

`git` and `python3-venv` are for V17webDAQ, `libusb-1.0-0` for CAENVMELib, the rest for building the V1718's driver (step 3).

- **Ubuntu 22.04** has Python 3.10, too old: also `sudo apt install python3.11 python3.11-venv`, and give that Python to steps 6 and 7 (`PYTHON=/usr/bin/python3.11`).
- **AlmaLinux or Rocky 9**: `sudo dnf install git python3.11 libusbx gcc make kernel-devel-$(uname -r) elfutils-libelf-devel`, and `PYTHON=/usr/bin/python3.11` in steps 6 and 7. `dkms` is in EPEL; without it, install the driver the second way of step 3.

## 2. The CAEN libraries

From CAEN's site, the Linux versions of [CAENVMELib](https://www.caen.it/products/caenvmelib-library/), [CAENComm](https://www.caen.it/products/caencomm-library/) and [CAENDigitizer](https://www.caen.it/products/caendigitizer-library/). Each needs the one before, so install them in this order (into `/usr/lib`):

```bash
tar xzf CAENVMELib-*.tgz    && cd CAENVMELib-*/lib && sudo ./install_x64 && cd ../..
tar xzf CAENComm-*.tgz      && cd CAENComm-*/lib   && sudo ./install_x64 && cd ../..
tar xzf CAENDigitizer-*.tgz && cd CAENDigitizer-*  && sudo ./install_64  && cd ..
sudo ldconfig
ldconfig -p | grep CAEN                     # libCAENVME.so, libCAENComm.so and libCAENDigitizer.so
```

Each package's README names its install script; if a newer version names it differently, follow the README. The lab's server has CAENVMELib 4.1.3, CAENComm 1.7.0 and CAENDigitizer 2.18.0, the versions V17webDAQ was written against. V17webDAQ calls CAENDigitizer itself and does not need WaveDump; WaveDump (on the same libraries) is still a good first test of the boards.

## 3. The V1718's USB driver

The **CAEN USB Driver** (CAENUSBdrvB), from the *Software* part of the [V1718's page](https://www.caen.it/products/v1718/) on CAEN's site; the lab's server has 1.6.1:

```bash
tar xzf CAENUSBdrvB-*.tgz && cd CAENUSBdrvB-*
sudo ./install.sh                           # with DKMS: built again by itself after every kernel update
cd ..
```

Without DKMS: `make && sudo make install` in that folder, and again after every kernel update (until then the V1718 is missing). Both ways also install CAEN's udev rule `10-CAEN-USB.rules` (every account may open the V1718), but CAEN's DKMS script deletes it whenever the driver is removed, and with it the link `/dev/usb/v1718_0` that CAEN's libraries open. That happened on the lab's server. So V17webDAQ does not rely on it: step 7 gives the V1718 to the group `caen` with a rule of its own. Make sure the kernel headers come with every new kernel (`linux-headers-amd64` on Debian, `linux-headers-generic` on Ubuntu, from step 1), or DKMS cannot build the driver for it. With the crate on and the USB cable in:

```bash
lsmod | grep CAENUSBdrvB                    # the driver is loaded
sudo dkms status                            # CAENUSBdrvB/1.6.1, <the running kernel>, x86_64: installed
ls -lL /dev/usb/v1718_0                     # the V1718 on link number 0 (a second one: v1718_1); after step 7: crw-rw---- root caen
```

- **Secure Boot** refuses a driver that is not signed (`Operation not allowed`): switch Secure Boot off in the BIOS, or sign the driver with a key of your own (`mokutil`).
- **No `/dev/usb/v1718_0`**: the crate is off, the cable is out, or the driver is not loaded (`sudo modprobe CAENUSBdrvB`; `sudo dmesg | tail` shows what the driver found).

## 4. The boards

Once per board, on whichever computer the V1718 is plugged into; the lab's three V1725B are done (they ran WaveDump). A board needs:

- its **VME base address**: its rotary switches + `0000`. The lab's: **b426** `0x04260000` (slot 3; its ch13 is dead), **b488** `0x32100000` (slot 5), **b421** `0x32120000` (slot 7), all on the V1718's USB link 0. Not more than 4 V1725B in the VME8002 crate (overcurrent).
- the **waveform recording firmware**, the one WaveDump uses (on the V1725B `x725_rev4.29_0.09.cfa`), not a DPP firmware;
- the **PLL file** of the clock setting, and the switch **SW2** on the board:

| Clocks | The first board (master) | Every other board |
|---|---|---|
| independent | `v1725_vcxo500_ref50_pll_out0.rbf`, SW2 = INT | the same |
| clock chain (CLK-OUT → CLK-IN, A317 cables) | `v1725_vcxo500_ref50_pll_out62_5.rbf`, SW2 = INT | `v1725_vcxo500_ref62_5_pll_out62_5.rbf`, SW2 = EXT |

(V1730: `v1730_…`, the chain's other boards `v1730_vcxo500_ref62.5_pll_out62.5.rbf`; S versions `v1725S_…`, `v1730S_…`.)

Both go on with the CAEN Toolbox (`caen-toolbox`, from CAEN's site; on the lab's server in `/opt/caen-toolbox`, its PLL files in `_internal/_common/pll/`), as in the lab's runbook `SJTU_TOFmeter/DAQ_CAEN/README.md`:

```bash
caen-toolbox dig1 check   -c USB -l 0 -b 0x32100000            # model, serial, firmware, PLL
caen-toolbox dig1 upgrade -c USB -l 0 -b 0x32100000 x725_rev4.29_0.09.cfa
caen-toolbox dig1 pll     -c USB -l 0 -b 0x32100000 -R /opt/caen-toolbox/_internal/_common/pll/v1725_vcxo500_ref50_pll_out0.rbf
```

Then switch the crate off and on. On the front panel PLL LOCK is on; CLK IN is off with independent clocks (lit, the board's SW2 is on EXT).

## 5. The code

As yourself, in your home:

```bash
git clone https://github.com/Eclipsedclaw/V17webDAQ.git      # with an SSH key: git@github.com:Eclipsedclaw/V17webDAQ.git
cd V17webDAQ
```

A clone has only the code. `wheels/` (the Python packages) and `V17_ENV/` (the Python environment) are made by step 6 and never go into git, which is why `build.sh` says *run ./setup.sh first* in a new clone. The folder stays yours: the build of step 7 is a copy in `/opt/V17webDAQ`, and this folder is needed again only for the next update. A copied folder works as well as a clone (`BUILD_INFO` then says *not a git repository*).

## 6. setup.sh: the packages and the Python environment

In the source folder, as yourself (`setup.sh` refuses sudo: the folder's files must stay yours):

```bash
./setup.sh
```

It downloads the exact packages of `requirements.lock` from https://pypi.org into `wheels/` (24 MB; 6 minutes on the lab's server), makes the Python environment `V17_ENV/` from them, and checks that the CAEN library loads. It ends with:

```text
aiohttp 3.14.5 | uproot 5.7.7 | numpy 2.4.6
CAEN libraries: libCAENDigitizer.so loads
Setup done. ...
```

- *libCAENDigitizer.so does not load*: step 2 is missing. The simulator runs without it, the boards do not.
- **The same Python as the build.** The packages are made for one Python version, and `build.sh` builds with `/usr/bin/python3`. If `command -v python3` is not `/usr/bin/python3` (e.g. a conda or ROOT environment is active), run `PYTHON=/usr/bin/python3 ./setup.sh`; on Ubuntu 22.04 `PYTHON=/usr/bin/python3.11 ./setup.sh`. `build.sh` says so when they do not match.
- **No internet on the DAQ computer**: run `./setup.sh` on another computer with the same Python version, copy its `wheels/` into this folder and run `./setup.sh` here: it then downloads nothing.
- Running it again is safe: it only adds what is missing.

Optional, to see that everything works on this computer (simulated boards only, about 3 minutes; the last line is `OK`):

```bash
./run_tests.sh
```

## 7. build.sh: the build and the service

First choose the **service account**: the account that runs the server and every DAQ program. It writes the data (`~ACCOUNT/V17webDAQ_data` by default) and opens the V1718; it is never root. Your own account is the simplest. An account for the DAQ only:

```bash
sudo adduser --disabled-password --gecos "" daq          # AlmaLinux/Rocky: sudo useradd -m daq
```

(its home may be closed to others: then give the runs a data folder everyone can read, step 9.) Then, in the source folder:

```bash
sudo ./build.sh --service-user ACCOUNT --admin NAME
```

(Ubuntu 22.04, AlmaLinux, Rocky: `sudo PYTHON=/usr/bin/python3.11 ./build.sh --service-user ACCOUNT --admin NAME`.) It

- builds `/opt/V17webDAQ`: its own Python environment from `wheels/` (no network), the code, the documents and `BUILD_INFO`;
- adds the command `v17webdaq` (a link in `/usr/local/bin`);
- installs and starts the systemd service **v17webdaq**: the server, as ACCOUNT, on 127.0.0.1 port 8780. It starts at boot and again after a crash, and a run goes on when it restarts;
- gives the V1718 to the group `caen` with `v1718_access.sh`. It makes the group, puts ACCOUNT in it, and installs V17webDAQ's udev rule `/etc/udev/rules.d/70-v17webdaq-v1718.rules`: every V1718 becomes `root:caen` with mode 0660 and gets the link `/dev/usb/v1718_N`. The rule is applied to the V1718 plugged in now, and the service gets the group itself (`SupplementaryGroups=caen`). It reports, but never changes, other rules that would give the V1718 to one account, and checks the driver, also for the next kernel. Never a single owner: everyone else who uses the V1718 (WaveDump, the CAEN Toolbox) joins the group with `sudo usermod -aG caen NAME` and logs in again. `--device-group NAME` takes another group, `--no-device` leaves it all alone;
- makes the first admin account NAME (a page account, not a Linux one): it asks for its password (at least 8 characters).

It ends with how to open the page. Check:

```bash
systemctl status v17webdaq                  # active (running)
cat /opt/V17webDAQ/BUILD_INFO               # the version and commit, and  CAEN: CAENDigitizer 2.18.0 (...)
./run_tests.sh --build /opt/V17webDAQ       # optional: the tests on the build itself (about 3 minutes)
```

Another port: `--port 8790` (once; the service keeps it). Another folder: `sudo ./build.sh NAME` builds `/opt/NAME`. `./build.sh --help` lists every option.

## 8. Open the page

On your own computer, kept open while you use the page:

```bash
ssh -L 8780:localhost:8780 USER@DAQ-COMPUTER
```

Then open **http://localhost:8780** and **Sign in** (top right) as NAME. On the DAQ computer itself, http://localhost:8780 needs no ssh. VS Code Remote-SSH: add port 8780 on the **Ports** tab. Through a gateway: `ssh -J USER@GATEWAY -L 8780:localhost:8780 USER@DAQ-COMPUTER`. The server answers only to its own computer (127.0.0.1), so no firewall port has to open: everyone comes in through ssh.

## 9. The first run with the boards

1. **Users** (admin): an account for everyone, as viewer, operator or admin (or on the DAQ computer: `sudo -u ACCOUNT v17webdaq user add NAME --role operator`).
2. **Settings**: the CAEN libraries found, the **simulator off** (it is off on a new install), and the save and data folders. A data folder on a bigger disk or the NAS must be writable by the service account.
3. **Configuration**: the lab's three V1725B are there from the start. Compare each board's link (USB, link 0), VME base address and model with the crate, switch off a board that is not in it, and see that **Check** finds no errors.
4. Close WaveDump and the CAEN Toolbox: one program at a time can have the V1718.
5. **Run** → **Check boards**: every row green, with model, serial, *waveform recording* and *PLL locked*.
6. **Start run**: the lab's setup is a pedestal run (10 software triggers per second on each board, 60 s). The waveforms come on the **Plot** tab, the rates on **Progress**.
7. The files: `~ACCOUNT/V17webDAQ_data/run00001_b426.raw` … and, after the run, their `.root` files. Open them on the Run page (**Source: File**) or in **Tools → Data file**.

Then your own trigger, clock and start setup: [the DAQ program's README](src/v17webdaq/daq/README.md) explains each one, and its [*On the real boards*](src/v17webdaq/daq/README.md#on-the-real-boards) lists what to check on the first runs.

## Updates

```bash
cd ~/V17webDAQ
git pull
./setup.sh                                  # new packages only when requirements.lock changed
sudo ./build.sh                             # keeps the service's account and port; a run that is going goes on
```

The version is on the page (top left) and in `/opt/V17webDAQ/BUILD_INFO`. After a kernel update DKMS builds the V1718's driver again by itself (step 3); a driver from `make install` has to be installed again.

## Everyday commands

| What | Command |
|---|---|
| the service | `sudo systemctl status v17webdaq` (also `restart`, `stop`, `start`) |
| its log | `sudo journalctl -u v17webdaq -n 100` (`-f` follows it) |
| accounts | `sudo -u ACCOUNT v17webdaq user list` (also `add NAME --role viewer\|operator\|admin`, `password NAME`, `role NAME ROLE`, `remove NAME`) |
| the build | `cat /opt/V17webDAQ/BUILD_INFO`, `v17webdaq --version` |
| why a board cannot be reached | `/opt/V17webDAQ/v1718_access.sh --check` (no sudo; `--user NAME` for another account) |
| someone else uses the V1718 | `sudo usermod -aG caen NAME`, then NAME logs in again |
| a run's records | its folder in the save folder, e.g. `~ACCOUNT/V17webDAQ_data/20261112_150302/`: `config.json`, `daq.log`, `run.json` |

## Remove it

```bash
sudo systemctl disable --now v17webdaq
sudo rm -rf /opt/V17webDAQ /usr/local/bin/v17webdaq /etc/systemd/system/v17webdaq.service
sudo systemctl daemon-reload
sudo rm /etc/udev/rules.d/70-v17webdaq-v1718.rules && sudo udevadm control --reload
```

The group `caen` stays, for whoever else uses the V1718. The data, the settings and the accounts stay in the service account's home: `~/V17webDAQ_data/`, `~/.config/v17webdaq/` and `~/.local/state/v17webdaq/`.

## When something goes wrong

| You see | Why, and what to do |
|---|---|
| `build.sh: no packages in …/wheels (a new clone has none): run ./setup.sh first` | step 6 was not done in this folder: `./setup.sh` as yourself, then `sudo ./build.sh …` again |
| `Run setup.sh as your normal user, without sudo` | `./setup.sh` without sudo |
| `V17webDAQ needs Python 3.11 or newer` | a newer Python (step 1), and `PYTHON=…` for `setup.sh` and `build.sh` |
| `Python's venv module is missing` | `sudo apt install python3-venv` (`python3.11-venv` for python3.11) |
| `wheels/ has no packages for Python 3.x` | `setup.sh` ran with another Python than the build: `PYTHON=/usr/bin/python3 ./setup.sh`, then build again |
| `setup.sh`: download errors or time-outs | the computer cannot reach https://pypi.org: through a proxy (`https_proxy=http://HOST:PORT ./setup.sh`), or with the `wheels/` of another computer (step 6) |
| `CAEN libraries: libCAENDigitizer.so does not load`, or `CAEN: none found` in `BUILD_INFO` | step 2, then `sudo ldconfig`; libraries in another folder: Settings → CAEN library folder (admin) |
| `DEVICE_NOT_FOUND` or `CommError` when a board is opened (V17webDAQ, WaveDump, `caen-toolbox`) | CAEN's libraries say that also when the V1718 is there but this account may not open it; V17webDAQ adds the reason to its message. `./v1718_access.sh --check` (no sudo) checks it all and says what to do: the driver for this kernel, the V1718 on the USB bus, `/dev/v1718_0` and its link `/dev/usb/v1718_0`, the account in `caen`, the running service, and the rules. By hand: `lsusb` (0547:1002), `lsmod \| grep CAENUSBdrvB`, `sudo dkms status`, `ls -lL /dev/usb/v1718_0` (`crw-rw---- root caen`), `id -nG` (has `caen`), `sudo fuser -v /dev/v1718_0` (another program has it), and which rule decides: `sudo udevadm test $(udevadm info -q path -n /dev/v1718_0) 2>&1 \| grep -i -E 'owner\|group\|mode'` |
| in the group `caen`, still refused; `the running v17webdaq service … started without the group` | a program keeps the groups it started with: log in again (or `newgrp caen`); the service: `sudo systemctl restart v17webdaq` (a run that is going goes on) |
| a udev rule gives the V1718 to one account (`OWNER:="…"`, `MODE:="0600"`) | `v1718_access.sh --check` lists it (FIX when it decides who may open the V1718). It is someone else's file: ask them, `sudo rm` it, then `sudo ./v1718_access.sh` or build again. A plain `sudo udevadm trigger` does not set the permissions again; `sudo udevadm trigger --action=add /sys/class/usbmisc/v1718_0` does (the script does that), or unplug the USB cable and plug it in again |
| `Warning: the V1718 is not ready` (build.sh) | the FIX lines above it say what to do; afterwards `/opt/V17webDAQ/v1718_access.sh --check` |
| `build.sh: the service did not start` | `sudo journalctl -u v17webdaq -n 50`; often the port is taken: `sudo ./build.sh --port 8790` |
| the page does not open | the `ssh -L` is closed, another port, or the service stopped: `systemctl status v17webdaq` |
| `open the page as http://localhost:PORT (through ssh -L)` | use `localhost`, not the computer's name or address |
| Check boards: a board does not answer | the crate, the USB cable, `/dev/usb/v1718_0`, the link number and the VME base address (its rotary switches); WaveDump still running |
| `its PLL is not locked: 0x8104 bit 7 still 0 after 1 s` | the message says what to check for the board's place, with the values read: a board on its own clock (the master, or independent clocks) SW2 = INT, a `ref50` PLL file, CLK IN off; a board fed by the clock chain the cable from the board before it, SW2 = EXT, `ref62_5_pll_out62_5`, CLK IN on. Then a power cycle (step 4). A PLL that needs longer: *PLL lock wait* on the Configuration page (`run.pll_timeout_s`) |
| a run says it is *simulated* | the simulator is on: Settings → simulator off → Save settings |

## Versions and git

vMAJOR.MINOR.PATCH (on the page, top left; in `v17webdaq --version`, `BUILD_INFO`, every `run.json` and every data file's header). Every change adds 1 to PATCH; MINOR and MAJOR change only when you choose so. Each version is one commit with the tag `vX.Y.Z`, and [CHANGELOG.md](CHANGELOG.md) says what changed. `version.sh` never pushes: `git push origin BRANCH --tags` sends the commits and tags to GitHub when you choose. `./version.sh` shows the version; `./version.sh minor -m "..."`, `./version.sh major -m "..."`, `./version.sh commit` (after changing the number in `src/v17webdaq/__init__.py` by hand).

**Only the code, the scripts and their documents are in git**, never data: `.gitignore` keeps out the Python environment, the downloaded packages, the test files, and every data file wherever it lands (`*.raw`, `*.root`, `*.evt`, `*.log`, WaveDump folders, `data/`, `runs/`, run records, configurations saved into this folder), and `./run_tests.sh` fails if git tracks anything else or a file over 200 kB. `git status --short --ignored` shows what is kept out.

## The folders

| Path | Content | Details |
|---|---|---|
| `setup.sh`, `build.sh`, `run_web.sh`, `run_tests.sh` | setup, build and service, start (or the account commands), tests | each script's `--help` |
| `v1718_access.sh` | the V1718's device: why a board cannot be reached (`--check`), and its group and udev rule (build.sh runs it) | its `--help` |
| `version.sh`, `CHANGELOG.md` | the version number and what changed in each version | above |
| `src/v17webdaq/core/` | no web: the data format, the configuration and every board's calls, WaveDump's files, ROOT conversion, event building | [core/README.md](src/v17webdaq/core/README.md) |
| `src/v17webdaq/daq/` | the DAQ program: one run of all boards, a board through CAENDigitizer, the simulated boards | [daq/README.md](src/v17webdaq/daq/README.md) |
| `src/v17webdaq/web/` | the server and the page | [web/README.md](src/v17webdaq/web/README.md) |
| `tests/` | automatic tests | [tests/README.md](tests/README.md) |
| `docs/` | how it works, explained for kids (also copied into the build) | [docs/HOW_IT_WORKS_FOR_KIDS.md](docs/HOW_IT_WORKS_FOR_KIDS.md) |
| `wheels/`, `V17_ENV/` | made by `setup.sh` (not in git) | |
