"""Regression tests for cross-project sanity bugs found in the full audit.

Each test pins a bug that produced a *plausible but wrong* screen:

* sensitivity grid centred on 2.5% when the valuation used 0% terminal growth;
* a missing terminal growth crashing the whole DCF instead of disabling one
  terminal method;
* the audit rejecting a tax rate the model itself accepts;
* the audit reporting the perpetuity share of EV while the exit multiple drove
  the headline number.
"""
from datetime import date
from types import SimpleNamespace

import pytest

from app.schemas.common import SourceType, SourcedValue, Unit, ValueStatus
from app.schemas.company import PeriodData
from app.schemas.valuation import (
    DcfResult, TerminalMethodResult, ValuationOptions,
)
from app.services.audit import run_audit
from app.services.dcf import build_dcf
from app.services.fcf import build_fcf
from app.services.forecast import build_forecast
from app.services.sensitivity import build_sensitivity


# ---------------------------------------------------------------------------
# sensitivity grid centring
# ---------------------------------------------------------------------------

def test_sensitivity_grid_centred_on_zero_terminal_growth():
    def compute(overrides=None, *, forced_wacc=None, forced_terminal=None):
        g = (overrides or {}).get("terminal_growth", 0.0)
        w = forced_wacc if forced_wacc is not None else 0.10
        return SimpleNamespace(dcf=SimpleNamespace(implied_share_price=100.0 * (1 + g) / (w - g)))

    base_dcf = SimpleNamespace(discount_rate=0.10, implied_share_price=1000.0)  # g = 0
    out = build_sensitivity(compute, {"terminal_growth": 0.0, "exit_multiple": 10.0}, base_dcf)
    table = out.tables[0]

    assert table.base_col == 0.0, "grid must be centred on the terminal growth actually used"
    assert table.col_values == pytest.approx([-0.005, -0.0025, 0.0, 0.0025, 0.005])
    centre = table.matrix[table.row_values.index(pytest.approx(0.10))][2]
    assert centre == pytest.approx(out.base_implied_price), (
        "the highlighted centre cell must equal the base valuation"
    )


# ---------------------------------------------------------------------------
# missing terminal growth degrades to the exit multiple instead of crashing
# ---------------------------------------------------------------------------

def _sv(v: float, unit: Unit = Unit.CURRENCY) -> SourcedValue:
    return SourcedValue(value=v, unit=unit, source="test",
                        source_type=SourceType.USER_INPUT, status=ValueStatus.USER_DATA)


def _periods() -> list[PeriodData]:
    out, rev = [], 100e6
    for i, y in enumerate(range(2024, 2027)):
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


def _schedule():
    periods = _periods()
    forecast = build_forecast(periods, {
        "revenue_growth": 0.08, "ebit_margin": 0.18, "da_pct": 0.03,
        "capex_pct": 0.04, "nwc_pct": 0.10,
    }, years=5)
    return build_fcf(forecast, 0.25, 0.10), periods


def test_dcf_without_terminal_growth_marks_perpetuity_unavailable():
    fcf, periods = _schedule()
    result = build_dcf(
        fcf, wacc=0.10,
        values={"terminal_growth": None, "exit_multiple": 12.0,
                "shares_outstanding": 1e7, "share_price": 10.0},
        periods=periods,
        options=ValuationOptions(terminal_method="perpetuity_growth"),
    )

    perp = next(m for m in result.terminal_methods if m.method == "perpetuity_growth")
    assert perp.valid is False
    assert "terminal growth rate is required" in (perp.issue or "")
    assert result.valid is True, "the exit multiple should still produce a valuation"
    assert result.selected_method == "exit_multiple"
    assert any("unavailable" in w for w in result.warnings)


# ---------------------------------------------------------------------------
# audit bounds and terminal-share provenance
# ---------------------------------------------------------------------------

def _check(result, name: str):
    return next(c for c in result.checks if c.name == name)


@pytest.mark.parametrize("rate,status", [(0.60, "PASS"), (0.80, "FAIL")])
def test_audit_tax_bound_matches_the_model(rate, status):
    result = run_audit([], None, None, None, None, {"tax_rate": rate})
    assert _check(result, "Tax treatment").status.value == status


def test_audit_terminal_share_uses_the_selected_method():
    methods = [
        TerminalMethodResult(method="perpetuity_growth", label="Perpetuity Growth (Gordon)",
                             valid=True, terminal_value=1000.0, pv_terminal_value=50.0),
        TerminalMethodResult(method="exit_multiple", label="Exit Multiple (EV/EBITDA)",
                             valid=True, terminal_value=1600.0, pv_terminal_value=800.0),
    ]
    dcf = DcfResult(
        discount_rate=0.10, forecast_years=5, pv_forecast_fcf=200.0,
        terminal_methods=methods, selected_method="exit_multiple",
        terminal_growth=0.025, exit_multiple=12.0, enterprise_value=1000.0,
        equity_value=880.0, cash=50.0, debt=170.0, implied_share_price=88.0,
        valid=True,
    )
    result = run_audit([], None, None, None, dcf, {"tax_rate": 0.25})

    share = _check(result, "Terminal value share of EV")
    assert "80%" in share.detail
    assert "Exit Multiple" in share.detail


# ---------------------------------------------------------------------------
# terminal inputs must move the table/scenario that actually uses them
# ---------------------------------------------------------------------------

def _two_method_compute(overrides=None, *, forced_wacc=None, forced_terminal=None, **_):
    overrides = overrides or {}
    g = overrides.get("terminal_growth", 0.03)
    w = forced_wacc if forced_wacc is not None else 0.10
    if forced_terminal == "perpetuity_growth":
        price = 100.0 * (1 + g) / (w - g)
    else:
        price = 800.0 + overrides.get("exit_multiple", 10.0) * 5.0
    return SimpleNamespace(dcf=SimpleNamespace(implied_share_price=price))


def test_sensitivity_growth_table_uses_perpetuity_even_for_exit_multiple_runs():
    base = SimpleNamespace(discount_rate=0.10, implied_share_price=1000.0)
    out = build_sensitivity(_two_method_compute,
                            {"terminal_growth": 0.03, "exit_multiple": 10.0}, base)
    growth_table = out.tables[0]
    first_row = growth_table.matrix[0]
    assert len({round(v or 0.0, 6) for v in first_row}) > 1, (
        "terminal growth must change the price; every column was identical"
    )

    tornado = next(t for t in out.tornado if t.input_key == "exit_multiple")
    assert tornado.swing is not None and tornado.swing > 0, (
        "the exit-multiple row must be run with the exit-multiple method"
    )


def test_scenario_does_not_invent_a_terminal_input():
    from app.services.scenarios import apply_scenario

    base = {"revenue_growth": 0.08, "ebit_margin": 0.2}
    bull = apply_scenario(base, "bull")
    assert "terminal_growth" not in bull
    assert "exit_multiple" not in bull
    assert bull["revenue_growth"] == pytest.approx(0.11)


def test_audit_only_blocks_perpetuity_when_it_was_requested():
    methods = [
        TerminalMethodResult(method="perpetuity_growth", label="Perpetuity Growth (Gordon)",
                             valid=False, issue="terminal growth rate is required"),
        TerminalMethodResult(method="exit_multiple", label="Exit Multiple (EV/EBITDA)",
                             valid=True, terminal_value=1600.0, pv_terminal_value=800.0),
    ]
    common = dict(
        discount_rate=0.10, forecast_years=5, pv_forecast_fcf=200.0,
        terminal_methods=methods, selected_method="exit_multiple",
        exit_multiple=12.0, enterprise_value=1000.0, equity_value=880.0,
        cash=50.0, debt=170.0, implied_share_price=88.0, valid=True,
    )
    asked_exit = run_audit([], None, None, None,
                           DcfResult(**common, requested_method="exit_multiple"),
                           {"tax_rate": 0.25})
    assert _check(asked_exit, "Terminal value (perpetuity)").status.value == "WARNING"
    assert not any("perpetuity" in b.lower() for b in asked_exit.blocking_issues), (
        "an unused alternative method must not block the valuation"
    )

    asked_perp = run_audit([], None, None, None,
                           DcfResult(**common, requested_method="perpetuity_growth"),
                           {"tax_rate": 0.25})
    assert _check(asked_perp, "Terminal value (perpetuity)").status.value == "FAIL"


def test_historical_keeps_effective_tax_rates_up_to_the_model_bound():
    from app.services.historical import analyze

    periods = []
    for y in (2024, 2025):
        ebt = 100.0
        periods.append(PeriodData(period=f"FY{y}", fiscal_year=y, end_date=date(y, 12, 31), metrics={
            "revenue": _sv(1000.0), "ebit": _sv(150.0), "ebt": _sv(ebt),
            "income_tax_expense": _sv(60.0), "net_income": _sv(40.0),
        }))
    hist = analyze(periods)
    rates = [r.values.get("effective_tax_rate") for r in hist.rows]
    assert all(r is not None and r.value == pytest.approx(0.6) for r in rates), (
        "a 60% effective rate is inside the model's 75% bound and must not be dropped"
    )
