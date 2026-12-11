"""WACC user inputs must stay in the units the model expects.

Two failures motivated this file:

* the WACC page held percentages (7 meaning 7%) and fed them straight into the
  decimal CAPM identity, so the live panel showed 700%;
* "manual" capital structure read ``equity_weight``/``debt_weight`` keys that
  were never assembled, so choosing it always failed.

These tests pin the contract: rates are decimals, debt weight is the single
manual control, and a percent-magnitude number is rejected instead of silently
producing an absurd discount rate.
"""
from datetime import date

import pytest

from app.core.errors import MissingDataError, ValidationError
from app.data.providers.base import MarketSnapshot
from app.schemas.common import SourceType, SourcedValue, Unit, ValueStatus
from app.schemas.company import PeriodData
from app.schemas.valuation import ValuationOptions
from app.services.assumptions import apply_overrides, build_assumptions
from app.services.historical import analyze
from app.services.wacc import build_wacc


def _sv(v: float, unit: Unit = Unit.CURRENCY) -> SourcedValue:
    return SourcedValue(value=v, unit=unit, source="test",
                        source_type=SourceType.USER_INPUT, status=ValueStatus.USER_DATA)


def _periods() -> list[PeriodData]:
    out, rev = [], 100e6
    for i, y in enumerate(range(2024, 2026)):
        if i:
            rev *= 1.08
        out.append(PeriodData(period=f"FY{y}", fiscal_year=y, end_date=date(y, 12, 31), metrics={
            "revenue": _sv(rev), "cogs": _sv(rev * .6), "gross_profit": _sv(rev * .4),
            "ebit": _sv(rev * .18), "ebt": _sv(rev * .17),
            "income_tax_expense": _sv(rev * .04), "net_income": _sv(rev * .13),
            "da": _sv(rev * .03), "capex": _sv(rev * .04), "change_nwc": _sv(rev * .01),
            "cash": _sv(50e6), "total_debt": _sv(120e6),
            "shares_outstanding": _sv(10e6, Unit.COUNT),
        }))
    return out


def _assumptions():
    periods = _periods()
    market = MarketSnapshot(share_price=42.0, shares_outstanding=10e6,
                            market_cap=420e6, risk_free_rate=0.0425,
                            risk_free_source="FRED DGS10")
    return build_assumptions(analyze(periods, private=True), periods, market,
                             private=True, excel_values={"beta": 1.1})


def _values(**over) -> dict[str, float | None]:
    values: dict[str, float | None] = {
        "tax_rate": 0.25,
        "beta": 1.3,
        "risk_free_rate": 0.07,
        "market_risk_premium": 0.06,
        "cost_of_debt": 0.09,
        "debt_weight": 0.20,
        "market_equity": 1e9,
        "market_debt": 2.5e8,
        "terminal_growth": 0.025,
    }
    values.update(over)
    return values


def _manual_options() -> ValuationOptions:
    return ValuationOptions(capital_structure_method="manual",
                            cost_of_debt_method="manual", tax_rate_method="manual")


# ---------------------------------------------------------------------------
# manual capital structure
# ---------------------------------------------------------------------------

def test_debt_weight_assumption_is_assembled_and_derived_from_market_values():
    a = next(x for x in _assumptions() if x.key == "debt_weight")
    assert a.unit == Unit.RATIO
    assert a.value == pytest.approx(120e6 / (420e6 + 120e6))
    assert a.editable is True


def test_manual_structure_uses_debt_weight_with_equity_as_complement():
    out = build_wacc(_values(), _manual_options(), _periods())
    assert out.debt_weight.value == pytest.approx(0.20)
    assert out.equity_weight.value == pytest.approx(0.80)
    assert out.equity_weight.value + out.debt_weight.value == pytest.approx(1.0)
    assert out.wacc.value == pytest.approx(0.8 * (0.07 + 1.3 * 0.06) + 0.2 * 0.09 * 0.75)
    assert "Manual weights" in out.debt_weight.note


def test_manual_structure_falls_back_to_equity_weight_when_only_that_is_given():
    out = build_wacc(_values(debt_weight=None, equity_weight=0.35),
                     _manual_options(), _periods())
    assert out.debt_weight.value == pytest.approx(0.65)
    assert out.equity_weight.value == pytest.approx(0.35)


def test_manual_structure_without_any_weight_fails_with_a_hint():
    with pytest.raises(MissingDataError) as ei:
        build_wacc(_values(debt_weight=None), _manual_options(), _periods())
    assert "debt weight" in str(ei.value.detail).lower()


def test_debt_weight_is_clamped_into_range():
    out = build_wacc(_values(debt_weight=1.4), _manual_options(), _periods())
    assert out.debt_weight.value == pytest.approx(1.0)
    assert out.equity_weight.value == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# units: percent typed where a decimal belongs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key,value", [
    ("risk_free_rate", 7.0),
    ("market_risk_premium", 6.5),
    ("cost_of_debt", 9.0),
    ("tax_rate", 25.0),
])
def test_percent_magnitude_overrides_are_rejected_at_the_boundary(key, value):
    with pytest.raises(ValidationError) as ei:
        apply_overrides(_assumptions(), {key: value})
    assert "outside plausible range" in str(ei.value.detail)
    assert "decimal" in str(ei.value.hint).lower()


def test_decimal_overrides_produce_a_sane_discount_rate():
    assumptions = apply_overrides(_assumptions(), {
        "risk_free_rate": 0.07, "market_risk_premium": 0.06,
        "cost_of_debt": 0.09, "tax_rate": 0.25, "debt_weight": 0.20,
    })
    values = {a.key: a.value for a in assumptions}
    out = build_wacc(values, _manual_options(), _periods())

    assert out.risk_free_rate.value == pytest.approx(0.07)
    assert out.wacc.value == pytest.approx(0.8 * (0.07 + 1.1 * 0.06) + 0.2 * 0.09 * 0.75)
    assert 0.0 < out.wacc.value < 0.30, "WACC must never be hundreds of percent"


def test_wacc_page_slider_payload_round_trips_in_percent_units():
    """What the page sends after dividing its % sliders by 100."""
    payload = {"risk_free_rate": 6.0 / 100, "beta": 1.3,
               "market_risk_premium": 7.0 / 100, "cost_of_debt": 9.0 / 100,
               "tax_rate": 25.0 / 100, "debt_weight": 20.0 / 100}
    assumptions = apply_overrides(_assumptions(), payload)
    values = {a.key: a.value for a in assumptions}
    out = build_wacc(values, _manual_options(), _periods())

    assert out.risk_free_rate.value == pytest.approx(0.06)
    assert out.market_risk_premium.value == pytest.approx(0.07)
    assert out.wacc.value == pytest.approx(0.8 * (0.06 + 1.3 * 0.07) + 0.2 * 0.09 * 0.75)
    assert out.wacc.value < 0.25
