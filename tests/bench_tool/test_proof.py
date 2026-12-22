"""What counts as proof in the steps of the bench test, and what does not."""
from __future__ import annotations

from .helpers import bad, only_the_first, run, switched_on


def test_other_bits_of_the_status_word_are_not_the_output(tool, bench):
    """The supply says in it, too, whether it is limiting its current: that changes while its output settles."""
    b = bench()
    real, asked = b.sim._interpret, []

    def interpret(cmd):
        got = real(cmd)
        if cmd == "SYSTem:STATus?":
            asked.append(cmd)
            got = f"0x{int(got, 16) | len(asked) % 2:04X}"
        return got
    b.sim._interpret = interpret
    code, results = run(tool, b, "on_off")
    assert code == 0, bad(results["on_off"])


def test_a_mode_that_was_skipped_is_not_checked(tool, bench):
    b = bench(says={"in series mode": None})
    code, results = run(tool, b, "tracking")
    assert code == 1 and [c["ok"] for c in results["tracking"]["checks"] if "series" in c["what"]] == [None]


def test_nothing_goes_on_until_the_supply_is_independent_again(tool, bench):
    b = bench(says={"INDEPENDENT": only_the_first(1, None)})
    code, results = run(tool, b, "tracking", "left_on")
    assert code == 1 and "stopped" in results["tracking"] and not switched_on(b)
