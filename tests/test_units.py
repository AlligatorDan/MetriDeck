import pytest

from hantek_dso2000.units import format_eng, parse_eng, parse_range


@pytest.mark.parametrize("text,val", [("1k", 1e3), ("500u", 500e-6), ("500µ", 500e-6), ("2m", 2e-3),
                                      ("2M", 2e6), ("2.5", 2.5), ("1e-3", 1e-3), ("-1.5", -1.5),
                                      ("10n", 10e-9), (3, 3.0), (" 1k ", 1e3)])
def test_parse_eng(text, val):
    assert parse_eng(text) == pytest.approx(val)


@pytest.mark.parametrize("bad", ["", "k", "1kk", "abc", "1x", "--1"])
def test_parse_eng_rejects(bad):
    with pytest.raises(ValueError):
        parse_eng(bad)


def test_parse_range():
    assert parse_range("990..1010") == (990, 1010)
    assert parse_range("1k..1.1k") == (1000, 1100)
    assert parse_range("-1..1") == (-1, 1)


def test_parse_range_rejects_reversed():
    with pytest.raises(ValueError):
        parse_range("10..1")


def test_parse_range_rejects_garbage():
    with pytest.raises(ValueError):
        parse_range("10-20")


def test_format_eng():
    assert format_eng(0.0005, "s") == "500 us"
    assert format_eng(1000, "Hz") == "1 kHz"
    assert format_eng(5.12, "V") == "5.12 V"
    assert format_eng(0, "V") == "0 V"


def test_format_eng_below_pico_has_no_prefix():
    from hantek_dso2000.units import format_eng
    assert format_eng(2.168e-19, "s") == "2.168e-19 s"
    assert format_eng(-3e-15, "V") == "-3e-15 V"
    assert format_eng(1e-12, "s") == "1 ps"
