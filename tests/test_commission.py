from decimal import Decimal

import pytest

from ridgeline_dispatch.commission import CommissionError, fmt_money, parse_money, parse_percent, split_payout


def test_default_split_is_65_percent():
    s = split_payout(Decimal("100.00"))
    assert s.driver_pay == Decimal("65.00")
    assert s.company_share == Decimal("35.00")


def test_rounding_half_up_and_remainder_to_company():
    s = split_payout(Decimal("125.50"), Decimal("65"))
    assert s.driver_pay == Decimal("81.58")
    assert s.company_share == Decimal("43.92")
    assert s.driver_pay + s.company_share == Decimal("125.50")


@pytest.mark.parametrize("payout", ["0.01", "0.03", "19.99", "333.33", "1234.57", "99999.99"])
@pytest.mark.parametrize("pct", ["65", "62.5", "70", "0", "100", "33.3333"])
def test_split_always_sums_to_payout(payout, pct):
    s = split_payout(Decimal(payout), Decimal(pct))
    assert s.driver_pay + s.company_share == Decimal(payout)
    assert s.driver_pay.as_tuple().exponent == -2


def test_configurable_rate():
    assert split_payout(Decimal("200"), Decimal("70")).driver_pay == Decimal("140.00")


def test_missing_payout_is_none_not_zero():
    assert split_payout(None) is None
    assert fmt_money(None) == "Pending"
    assert parse_money(None) is None
    assert parse_money("") is None
    assert parse_money("n/a") is None
    assert parse_money(True) is None


def test_parse_money_formats():
    assert parse_money("$1,234.5") == Decimal("1234.50")
    assert parse_money(85) == Decimal("85.00")
    assert parse_money(0.1 + 0.2) == Decimal("0.30")
    assert parse_money("NaN") is None


@pytest.mark.parametrize("bad", ["-1", "101", "abc", "", "inf"])
def test_invalid_percent(bad):
    with pytest.raises(CommissionError):
        parse_percent(bad)


def test_fmt_money_real_zero_is_shown():
    assert fmt_money(Decimal("0")) == "$0.00"
    assert fmt_money("1234.5") == "$1,234.50"
