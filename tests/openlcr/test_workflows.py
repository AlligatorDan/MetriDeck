"""Unit tests for OpenLCR frequency sweep and component batch logging workflows."""
from __future__ import annotations

import json

import pytest

from metrideck.errors import ScopeTimeout
from metrideck.instruments.openlcr import (
    SUPPORTED_FREQUENCIES,
    BatchResult,
    BatchSession,
    BatchSpec,
    CapacitorDut,
    FakeLCR,
    FakeLCRLink,
    OpenFixtureDut,
    OpenLCR,
    ResistorDut,
    SweepResult,
    run_sweep,
)


def test_run_sweep_capacitor_preserves_settings_and_roundtrips() -> None:
    link = FakeLCRLink(CapacitorDut(capacitance_f=100e-6, esr_ohm=0.45, esl_h=20e-9))
    seen_freqs: list[int] = []

    with OpenLCR(link) as lcr:
        lcr.set_bias(False)
        lcr.set_level(0.6)
        lcr.set_func("R")
        lcr.set_freq("120")

        res = lcr.sweep(
            SUPPORTED_FREQUENCIES,
            func="AUTO",
            sec="ESR",
            circuit="SER",
            level=0.3,
            speed="FAST",
            preserve=True,
            name="100uF electrolytic",
            notes="bench check",
            on_point=lambda pt: seen_freqs.append(pt.freq_hz),
        )

        assert seen_freqs == list(SUPPORTED_FREQUENCIES)
        assert len(res.points) == 5
        assert [p.freq_hz for p in res.points] == list(SUPPORTED_FREQUENCIES)
        assert res.points[0].z_ohm is not None and res.points[-1].z_ohm is not None
        assert res.points[-1].z_ohm < res.points[0].z_ohm
        assert res.level_v == pytest.approx(0.3)
        assert res.speed == "FAST"

        # Initial settings restored
        cfg = lcr.config()
        assert cfg.level_v == pytest.approx(0.6)
        assert cfg.func == "R"
        assert cfg.freq_hz == 120
        assert cfg.bias is False

        payload = json.loads(json.dumps(res.to_dict()))
        restored = SweepResult.from_dict(payload)
        assert restored == res

        csv_rows = res.to_csv_rows()
        assert csv_rows[0] == [
            "freq_hz", "state", "param", "value", "unit",
            "sec_param", "sec_value", "sec_unit", "z_ohm", "theta_deg",
        ]
        assert len(csv_rows) == 6
        assert csv_rows[1][0] == 100
        assert csv_rows[-1][0] == 100000


def test_run_sweep_empty_freqs_raises() -> None:
    with FakeLCR() as lcr:
        with pytest.raises(ValueError):
            run_sweep(lcr, freqs=[])


def test_batch_spec_evaluate_verdicts() -> None:
    cap_spec = BatchSpec(
        nominal=100e-6,
        unit="F",
        param="C",
        tol_pct=20.0,
        sec_param="ESR",
        sec_max=0.6,
        freq_hz=1000,
    )
    assert cap_spec.bounds() == pytest.approx((80e-6, 120e-6))

    with FakeLCR(CapacitorDut(100e-6, esr_ohm=0.45)) as lcr:
        lcr.set_freq(1000)
        lcr.set_func("C")
        lcr.set_sec("ESR")
        verdict, _ = cap_spec.evaluate(lcr.measure())
        assert verdict == "PASS"

    with FakeLCR(CapacitorDut(100e-6, esr_ohm=0.95)) as lcr:
        lcr.set_freq(1000)
        lcr.set_func("C")
        lcr.set_sec("ESR")
        verdict, reason = cap_spec.evaluate(lcr.measure())
        assert verdict == "FAIL"
        assert "ESR" in reason

    with FakeLCR(CapacitorDut(60e-6, esr_ohm=0.3)) as lcr:
        lcr.set_freq(1000)
        lcr.set_func("C")
        lcr.set_sec("ESR")
        verdict, reason = cap_spec.evaluate(lcr.measure())
        assert verdict == "FAIL"
        assert "outside" in reason

    with FakeLCR(OpenFixtureDut()) as lcr:
        verdict, _ = cap_spec.evaluate(lcr.measure())
        assert verdict == "OPEN"

    asym_spec = BatchSpec(nominal=10.0, unit="Ohm", tol_low=9.5, tol_high=11.0)
    assert asym_spec.bounds() == (9.5, 11.0)


def test_batch_session_manual_and_auto_wait_next_part() -> None:
    link = FakeLCRLink()
    link.queue_duts([
        ResistorDut(100.0),
        ResistorDut(104.5),
        ResistorDut(115.0),
        OpenFixtureDut(),
    ])
    spec = BatchSpec(nominal=100.0, unit="Ohm", param="R", tol_pct=5.0)

    with OpenLCR(link) as lcr:
        session = lcr.batch_session(spec, name="100R lot")
        r1 = session.record_manual()
        r2 = session.record_manual()
        r3 = session.record_manual(label="Outlier")
        r4 = session.record_manual()

        assert r1.label == "Part #1" and r1.verdict == "PASS"
        assert r2.label == "Part #2" and r2.verdict == "PASS"
        assert r3.label == "Outlier" and r3.verdict == "FAIL"
        assert r4.label == "Part #4" and r4.verdict == "OPEN"

        res = session.result()
        assert res.pass_count == 2
        assert res.fail_count == 1
        assert res.open_count == 1

        restored = BatchResult.from_dict(json.loads(json.dumps(res.to_dict())))
        assert restored == res
        csv_rows = res.to_csv_rows()
        assert len(csv_rows) == 5
        assert csv_rows[0][0] == "part_number"
        assert csv_rows[0][-2:] == ["verdict", "reason"]


def test_batch_session_wait_next_part_with_open_transitions() -> None:
    link = FakeLCRLink()
    link.queue_duts([
        OpenFixtureDut(),
        ResistorDut(100.0),
        OpenFixtureDut(),
        ResistorDut(101.0),
        OpenFixtureDut(),
        ResistorDut(120.0),
    ])
    spec = BatchSpec(nominal=100.0, unit="Ohm", param="R", tol_pct=5.0)

    with OpenLCR(link) as lcr:
        session = BatchSession(lcr, spec)
        p1 = session.wait_next_part(timeout_s=2.0, poll_s=0.0, require_open_between=True)
        p2 = session.wait_next_part(timeout_s=2.0, poll_s=0.0, require_open_between=True)
        p3 = session.wait_next_part(timeout_s=2.0, poll_s=0.0, require_open_between=True)

        assert (p1.part_number, p1.verdict) == (1, "PASS")
        assert (p2.part_number, p2.verdict) == (2, "PASS")
        assert (p3.part_number, p3.verdict) == (3, "FAIL")

        res = session.result()
        assert (res.pass_count, res.fail_count, res.open_count) == (2, 1, 0)


def test_batch_session_wait_next_part_requires_open_between_timeout() -> None:
    link = FakeLCRLink()
    link.queue_duts([ResistorDut(100.0), ResistorDut(100.0)])
    spec = BatchSpec(nominal=100.0, unit="Ohm", param="R", tol_pct=5.0)

    with OpenLCR(link) as lcr:
        session = BatchSession(lcr, spec)
        p1 = session.wait_next_part(timeout_s=1.0, poll_s=0.0, require_open_between=True)
        assert p1.verdict == "PASS"

        with pytest.raises(ScopeTimeout):
            session.wait_next_part(timeout_s=0.1, poll_s=0.02, require_open_between=True)

        # When require_open_between=False, captures immediately without open transition
        p2 = session.wait_next_part(timeout_s=1.0, poll_s=0.0, require_open_between=False)
        assert p2.part_number == 2
        assert p2.verdict == "PASS"
