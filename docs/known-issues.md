# MetriDeck known issues

Open gaps in what is already committed, for whoever picks them up. Remove an entry in the commit that fixes it. Ideas for new features are in [planned-features.md](planned-features.md).

The entries below are from the review of 2026-12-19 and apply to the fixes on the branch `fix/audit-findings`. "Reproduced" means with simulators or sample files: no Siglent or Rigol scope has been on the bench for these. The switching core for supplies and loads is being reworked separately, and its findings are not listed here.

## Imports

| # | Gap | What happens | Basis |
| --- | --- | --- | --- |
| K1 | A time heading that is only `t (ms)` or `X (ms)` is not recognised, so all the headings are ignored | `t (ms),CH2 (mA)` imports as CH1, in volts and seconds: 10 mA becomes 10 V. No warning. `Time (ms)` works | Reproduced |
| K2 | Missing or repeated rows can go unnoticed when the times are printed with few digits | `0, 1, 2, 4, 5` imports as five even samples at 0.8 Hz; `0, 0, 1, 2` as four at 1.5 Hz | Reproduced |
| K3 | A gap in the `X` sequence of a Rigol CSV goes unnoticed | `0, 1, 3, 4` closes up to four neighbouring samples | Reproduced |
| K4 | Unknown time units without brackets are read as seconds | `Time_hours`, or a units row `hours,V`. `Time (hours)` is refused | Reproduced |
| K5 | A first row without any number in its samples is dropped | `0,NaN` before valid rows: the capture starts one sample late | Reproduced |
| K6 | Binary files whose lengths contradict each other are accepted | Rigol `.bin`: fewer samples than the header says are imported. LeCroy `.trc`: the size of the sample block is not compared with the sample count | Found by reading the code |

## LAN scopes

| # | Gap | What happens | Basis |
| --- | --- | --- | --- |
| K7 | A fast capture (a limited depth, as Live uses) never asks whether the scope has triggered | `Capture.fresh` is `True` even while the scope waits for a trigger and the record is an old one | Reproduced on the Siglent simulator; Rigol has the same code |
| K8 | A scope that was opened directly stays direct if the service starts but does not answer | Two programs can then change each other's waveform source. Single setters such as `set_timebase()` do not look for the service at all | Found by reading the code |
| K9 | A capture and its settings are read in two steps | Another program can change a setting in between, and the saved settings are then not those of the capture | Found by reading the code |
| K10 | Live drops its first frame if the settings cannot be read, and stops | Only Live: Capture keeps the frame and says why the settings are missing | Found by reading the code |

## Signal generator and Ctrl+C

| # | Gap | What happens | Basis |
| --- | --- | --- | --- |
| K11 | After Ctrl+C, the generator can stay on if the interrupted reply arrives later than the timeout | `preserved()` loses its connection to the service, and the service has no clean-up of its own for the generator | Reproduced |
| K12 | A generator that was on, and still is, stays on while `preserved()` restores its settings | The output passes through a mix of old and new settings | Reproduced |
| K13 | A custom Ctrl+C handler that uses the same connection can get the reply to the interrupted request, and the other way round | Only scripts that install their own `SIGINT` handler. Was already so in v0.3.1 | Reproduced |

## Closing the app

| # | Gap | What happens | Basis |
| --- | --- | --- | --- |
| K14 | Clicking **Download recording** twice clears the warning too early | Once the first download ends, closing MetriDeck no longer asks, although the second is still running | Reproduced |
| K15 | Closing can freeze the window for up to about 20 s if the scope connection is stuck | It waits for the scope's thread on the window's own thread | Found by reading the code |

## Not checked on a real instrument

- Siglent trigger position with a delay: the two programming guides disagree on the sign, and MetriDeck follows the newer one.
- Siglent 16-bit sample order, and everything else changed for Siglent and Rigol scopes on that branch.
