# Tests

Back to the [README](../README.md).

```bash
./run_tests.sh                                # this source folder (189 tests, about three minutes)
./run_tests.sh -k NAME                        # only the tests whose name contains NAME
./run_tests.sh -p 'test_web.py'               # only one file
./run_tests.sh --build /opt/V17webDAQ         # a build made by build.sh
```

They need no browser and no hardware: every run uses simulated boards, and the web tests refuse to start the DAQ program without `--simulate`. Everything they write stays in `.test_tmp/` (set `V17WEBDAQ_TEST_TMP` for another place); every DAQ program a test starts has a time limit and is stopped at the end, also when the test fails.

- `test_core.py` (49): the 725/730 event format bit by bit (with and without the 48-bit time tag), `.raw` files (parts, cut files), the models, the configuration and its check, the CAENDigitizer calls of every board in WaveDump's order with their values, WaveDump's configuration files (the lab's `pedestal_slot3.txt`, every OPEN variant) and output files (ASCII and BINARY, byte by byte), the simulator, the sync check, whole runs of the DAQ program in every clock, start and trigger setup (pedestals with BASELINE_LEVEL, the clock chain with the first-trigger start, the external chain and fan-out, the logic unit, the S-IN chain and gate, independent clocks with drift, self-triggering boards) and with failures, ROOT files, event building, the commands, and the repository's contents.
- `test_web.py` (30): the server without a browser: accounts and roles, whole runs with the live views, Force trigger and live tuning, Stop and Kill, a restart during a run, the board check, Send to boards and the manual controller, sequences, WaveDump import and export, data files, the combined view, and that every text of the page (and every action of the activity log and every reason of the plan) has its Chinese and Japanese translation.
- `test_fixes_core_daq.py` (46) and `test_fixes_web.py` (64): one test for each defect fixed, Vx27webDAQ's as they apply here and V17webDAQ's own (V1–V6), each one failing on the code before its fix.

## What is verified and what is not

Verified with the simulated boards (these tests, and the page in headless Chromium): the event format as UM3148 and UM5118 give it, WaveDump's call order, numbers (DC offsets, thresholds) and files, every clock, start and trigger setup (one trigger for all boards gives the same event counters and, with the clock chain, the same timestamps), Stop, Kill, a server restart during a run, failures (a board that does not answer, refuses a call, loses its PLL lock, has the wrong clock source, loses triggers, a read error), ROOT files, the board check, and every page in light and dark.

**Not verified: the real boards.** What to check on the first runs with them: [the DAQ program's README](../src/v17webdaq/daq/README.md#on-the-real-boards).
