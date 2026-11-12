# Install, update and versions

Back to the [README](README.md).

## The computer

The DAQ computer is a Linux computer with systemd (Debian 12, Ubuntu 24.04 LTS or newer; Python 3.11–3.13: PyPI has the pinned versions of `requirements.lock` for them). Ubuntu 22.04 has Python 3.10, too old: install `python3.11` and `python3.11-venv` and run `PYTHON=python3.11 ./setup.sh`, `sudo PYTHON=/usr/bin/python3.11 ./build.sh`. Once, what the scripts need:

```bash
sudo apt install git python3-venv
git clone git@github.com:Eclipsedclaw/V17webDAQ.git
cd V17webDAQ
```

**The CAEN software**, from CAEN's site (a free account), as for WaveDump: the **CAENVMELib**, **CAENComm** and **CAENDigitizer** libraries (each with its `install` script, into `/usr/lib`), and for the V1718 its USB driver **CAENUSBdrvB** (a kernel module: `lsmod | grep CAENUSBdrvB`; with the crate on, the V1718 is `/dev/usb/v1718_0`). An optical link (A2818/A3818) needs its own driver instead. V17webDAQ calls CAENDigitizer directly (ctypes); it was written against CAENDigitizer 2.18.0, CAENComm 1.7.0 and CAENVMELib 4.1.3. The service account must be able to open the V1718's device (`build.sh` warns when it cannot): a udev rule with `MODE="0666"` for it, or a group. Without the libraries only the simulator runs.

The boards need the **waveform recording firmware** (the one WaveDump uses) and the **PLL file** of the clock setting you use; the lab's runbook (`SJTU_TOFmeter/DAQ_CAEN/README.md`) has the steps (caen-toolbox `dig1 upgrade`, `dig1 pll`, then a power cycle). The PLL files are in `/opt/caen-toolbox/_internal/_common/pll/`:

| Clocks | The first board (master) | Every other board |
|---|---|---|
| independent | `v1725_vcxo500_ref50_pll_out0.rbf`, SW2 = INT | the same |
| clock chain (CLK-OUT → CLK-IN, A317 cables) | `v1725_vcxo500_ref50_pll_out62_5.rbf`, SW2 = INT | `v1725_vcxo500_ref62_5_pll_out62_5.rbf`, SW2 = EXT |

(V1730: `v1730_…`, the chain's other boards `v1730_vcxo500_ref62.5_pll_out62.5.rbf`; S versions `v1725S_…`, `v1730S_…`.)

## Install

1. Once, as your normal user (no sudo), set up this folder: the exact packages of `requirements.lock` from PyPI into `wheels/`, and the Python environment `V17_ENV/`; it also says whether CAENDigitizer can be loaded:

   ```bash
   ./setup.sh
   ```

2. The first build: it goes to `/opt/V17webDAQ`, adds the command `v17webdaq`, installs the systemd service `v17webdaq` that runs the server as the account you name (the one that writes the data folder, `~/V17webDAQ_data` of that account by default), and makes the first admin account:

   ```bash
   sudo ./build.sh --service-user ACCOUNT --admin NAME
   ```

3. Every update: `git pull`, then `sudo ./build.sh` (a run that is going goes on; `./setup.sh` first when `requirements.lock` changed). Check a build with `./run_tests.sh --build /opt/V17webDAQ`; `BUILD_INFO` says its version, git commit and the CAENDigitizer it found.

4. Accounts from the command line, as the service account: `sudo -u ACCOUNT v17webdaq user add alice --role operator` (also `user list`, `user password NAME`, `user role NAME ROLE`, `user remove NAME`). Passwords are set by an admin (Users page, or this command); each user can change their own (account menu, top right).

5. The service: `sudo systemctl status v17webdaq`, `sudo systemctl restart v17webdaq`, `sudo journalctl -u v17webdaq`. Remove everything: `sudo systemctl disable --now v17webdaq; sudo rm -rf /opt/V17webDAQ /usr/local/bin/v17webdaq /etc/systemd/system/v17webdaq.service`.

To try the page from this folder without the service, as yourself: `./run_web.sh serve --port 8781` (your own settings and accounts; turn on the simulator on the Settings page to run without boards). Only one program at a time can use the V1718: close WaveDump before a run.

## Versions and git

vMAJOR.MINOR.PATCH (on the page, top left; in `v17webdaq --version`, `BUILD_INFO`, every `run.json` and every data file's header). Every change adds 1 to PATCH; MINOR and MAJOR change only when you choose so. Each version is one commit with the tag `vX.Y.Z`, and [CHANGELOG.md](CHANGELOG.md) says what changed. `version.sh` never pushes: `git push origin BRANCH --tags` sends the commits and tags to GitHub when you choose. `./version.sh` shows the version; `./version.sh minor -m "..."`, `./version.sh major -m "..."`, `./version.sh commit` (after changing the number in `src/v17webdaq/__init__.py` by hand).

**Only the code, the scripts and their documents are in git**, never data: `.gitignore` keeps out the Python environment, the downloaded packages, the test files, and every data file wherever it lands (`*.raw`, `*.root`, `*.evt`, `*.log`, WaveDump folders, `data/`, `runs/`, run records, configurations saved into this folder), and `./run_tests.sh` fails if git tracks anything else or a file over 200 kB. `git status --short --ignored` shows what is kept out.

## The folders

| Path | Content | Details |
|---|---|---|
| `setup.sh`, `build.sh`, `run_web.sh`, `run_tests.sh` | setup, build and service, start (or the account commands), tests | each script's `--help` |
| `version.sh`, `CHANGELOG.md` | the version number and what changed in each version | above |
| `src/v17webdaq/core/` | no web: the data format, the configuration and every board's calls, WaveDump's files, ROOT conversion, event building | [core/README.md](src/v17webdaq/core/README.md) |
| `src/v17webdaq/daq/` | the DAQ program: one run of all boards, a board through CAENDigitizer, the simulated boards | [daq/README.md](src/v17webdaq/daq/README.md) |
| `src/v17webdaq/web/` | the server and the page | [web/README.md](src/v17webdaq/web/README.md) |
| `tests/` | automatic tests | [tests/README.md](tests/README.md) |
| `docs/` | how it works, explained for kids (also copied into the build) | [docs/HOW_IT_WORKS_FOR_KIDS.md](docs/HOW_IT_WORKS_FOR_KIDS.md) |
| `wheels/`, `V17_ENV/` | made by `setup.sh` (not in git) | |
