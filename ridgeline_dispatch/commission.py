from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CENT = Decimal("0.01")
DEFAULT_DRIVER_PERCENT = Decimal("65")


class CommissionError(ValueError):
    pass


def parse_money(value) -> Decimal | None:
    """Parse a money value without ever inventing one. Returns None when the value is absent or unreadable."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        amount = value
    elif isinstance(value, int):
        amount = Decimal(value)
    elif isinstance(value, float):
        amount = Decimal(str(value))
    elif isinstance(value, str):
        cleaned = value.strip().replace("$", "").replace(",", "")
        if not cleaned:
            return None
        try:
            amount = Decimal(cleaned)
        except InvalidOperation:
            return None
    else:
        return None
    if not amount.is_finite():
        return None
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def parse_percent(value) -> Decimal:
    try:
        pct = Decimal(str(value).strip().rstrip("%"))
    except (InvalidOperation, AttributeError) as exc:
        raise CommissionError("Commission percentage must be a number") from exc
    if not pct.is_finite() or pct < 0 or pct > 100:
        raise CommissionError("Commission percentage must be between 0 and 100")
    return pct.quantize(Decimal("0.0001"))


@dataclass(frozen=True)
class Split:
    payout: Decimal
    driver_percent: Decimal
    driver_pay: Decimal
    company_share: Decimal


def split_payout(payout: Decimal | None, driver_percent: Decimal = DEFAULT_DRIVER_PERCENT) -> Split | None:
    """Driver pay is rounded half-up to the cent; the company share is whatever remains, so the two always sum to the payout."""
    if payout is None:
        return None
    payout = Decimal(payout).quantize(CENT, rounding=ROUND_HALF_UP)
    pct = parse_percent(driver_percent)
    driver = (payout * pct / Decimal(100)).quantize(CENT, rounding=ROUND_HALF_UP)
    company = payout - driver
    return Split(payout=payout, driver_percent=pct, driver_pay=driver, company_share=company)


def fmt_money(value: Decimal | str | None) -> str:
    if value is None or value == "":
        return "Pending"
    amount = Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)
    sign = "-" if amount < 0 else ""
    return f"{sign}${abs(amount):,.2f}"


def fmt_percent(value: Decimal | str | None) -> str:
    if value is None or value == "":
        return "—"
    pct = Decimal(str(value)).normalize()
    text = format(pct, "f")
    return f"{text}%"
