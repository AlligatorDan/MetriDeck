# MetriDeck known issues

Open gaps in what is already committed, for whoever picks them up. Remove an entry in the commit that fixes it. Ideas for new features are in [planned-features.md](planned-features.md).

The entries below are from the review of 2026-12-19 and apply to the fixes on the branch `fix/audit-findings`. "Reproduced" means with simulators or sample files: no Siglent or Rigol scope has been on the bench for these. The supply and load entries (K16 on) are from the rework of the switching core on the branch `feat/output-safety`, tested with simulators only.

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

## Supplies and loads

| # | Gap | What happens | Basis |
| --- | --- | --- | --- |
| K16 | The output engine binds an instrument to the first unit it sees at that address | Another unit of the same model put in its place is refused until the service is restarted | By design, for now |
| K17 | A record of what may still be on that cannot be read is set aside | `outputs-obligations.json` is renamed to `outputs-obligations.corrupt` and logged as an error. What it said is lost, so nothing is switched off for it: check the instruments yourself | By design |
| K18 | Supply and load drivers from plugins are not under the output engine | Only YAML profiles get one controller, the Safe State latch and the clean-up of a failed program | Found by reading the code |
| K19 | Closing MetriDeck does not hold other programs back while it asks | A script can switch an output on after the question listed what was on. That output can stay on after MetriDeck closes; only the script's own clean-up (if it crashes or is interrupted) then switches it off | Found by reading the code |
| K20 | Removing a supply or load from the deck only says what it leaves on | It does not offer to switch it off, as closing does | Found by reading the code |
| K21 | An Override that could not confirm everything off does not keep the instrument for whoever asked | Once the open output is confirmed off, the first program to change something takes control, which may be the script that was overridden | By design, for now |
| K22 | An instrument that goes on reporting OFF while its output is on is believed | One false report is caught (an OFF counts after two agreeing reads, and an output seen to be ON again within 3 s is switched off again). If every report is false, MetriDeck shows OFF, and other programs may change the settings of the live output. No software can tell: use a hardware cut-off | By design: outside the [fault model](design/output-safety-plan.md#fault-model-what-the-rules-hold-against) |
| K23 | An output switched on at the front panel within 3 s of a confirmed OFF is switched off again | It looks the same as an OFF that did not hold. Wait 3 s, or switch it on from MetriDeck. After three times within 30 s MetriDeck stops sending OFF, and shows the output as still to be switched off. The other way round, an OFF that did not hold is only noticed if MetriDeck reads the state within those 3 s: the panel does while it polls, a script that asks for nothing does not (`query()` does not count). A service that was restarted in between does not know of the OFF either | By design |
| K24 | An output whose OFF could not be delivered is not switched off by itself once the instrument can be reached again | A cable is pulled while an output is on, and its script ends meanwhile: the OFF fails. When the cable is back, MetriDeck shows the output as on and still to be switched off, and nobody else may change the instrument, but no OFF goes out until somebody asks for one (**Safe State**, an OFF, or restarting the service) | By design, for now: somebody may have switched it on at the front panel since |

## Not checked on a real instrument

- Siglent trigger position with a delay: the two programming guides disagree on the sign, and MetriDeck follows the newer one.
- Siglent 16-bit sample order, and everything else changed for Siglent and Rigol scopes on that branch.
- Every supply and load change on `feat/output-safety`: the output engine, Safe State and its latch, control by one program, CH3 confirmation, and the closing questions have run only against simulators.
