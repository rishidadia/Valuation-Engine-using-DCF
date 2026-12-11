"""Broker market-data adapters (Kite / Angel One / Dhan) — offline tests.

Every broker call is stubbed, so no credentials or network access are needed.
The point of these tests is the contract the India pipeline relies on:

  * request shapes match the published REST APIs (so a real key works first try);
  * only NSE cash equities resolve from the instrument masters;
  * a broker that fails its probe is skipped, and the NSE bhavcopy path is kept;
  * an Indian beta is never labelled as a US/SPY regression.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from app.core.config import settings
from app.data.providers import brokers as broker_mod
from app.data.providers.brokers import (
    AngelOneBroker,
    BrokerChain,
    BrokerMarketData,
    DhanBroker,
    _parse_day,
    configured_brokers,
    totp_code,
)
from app.schemas.company import PeriodData
from app.schemas.valuation import ValuationOptions
from app.services.wacc import build_wacc

# Mirrors the published file: cash equities have an EMPTY instrumenttype and a
# "-EQ" suffix; indices are AMXIDX; bonds/NCDs use other suffixes.
ANGEL_MASTER = [
    {"token": "99926000", "symbol": "Nifty 50", "exch_seg": "NSE", "instrumenttype": "AMXIDX"},
    {"token": "11536", "symbol": "TCS-EQ", "exch_seg": "NSE", "instrumenttype": ""},
    {"token": "2885", "symbol": "RELIANCE-EQ", "exch_seg": "NSE", "instrumenttype": ""},
    {"token": "28973", "symbol": "825TCSL27-N0", "exch_seg": "NSE", "instrumenttype": ""},
    {"token": "999", "symbol": "TCS-EQ", "exch_seg": "BSE", "instrumenttype": ""},
    {"token": "500", "symbol": "TCS26NOVFUT", "exch_seg": "NFO", "instrumenttype": "FUT"},
]

DHAN_MASTER = (
    "SEM_TRADING_SYMBOL,SEM_SMST_SECURITY_ID,SEM_EXM_EXCH_ID,SEM_SEGMENT,SEM_INSTRUMENT_NAME\n"
    "TCS,11536,NSE,E,EQUITY\n"
    "TCS,5400,BSE,E,EQUITY\n"
    "NIFTY,13,NSE,I,INDEX\n"
)

SERIES_START = date(2026, 10, 1)
SERIES_DAYS = 20


def _angel_rows(days: int = SERIES_DAYS, base: float = 3000.0) -> list[list[object]]:
    """SmartAPI candle rows: [ISO timestamp, open, high, low, close, volume]."""
    rows: list[list[object]] = []
    for i in range(days):
        day = SERIES_START + timedelta(days=i)
        close = round(base + i * 10, 2)
        rows.append([f"{day:%Y-%m-%d}T00:00:00+05:30", close, close + 5, close - 5, close, 100])
    return rows


def _dhan_closes(days: int = SERIES_DAYS, base: float = 3000.0) -> dict[str, list[object]]:
    """Dhan candle payload keyed by column, with epoch-second timestamps."""
    stamps = [int((datetime(SERIES_START.year, SERIES_START.month, SERIES_START.day,
                            tzinfo=timezone.utc) + timedelta(days=i)).timestamp())
              for i in range(days)]
    return {"close": [round(base + i * 10, 2) for i in range(days)], "timestamp": stamps}


class _StubHttp:
    """Records requests and replays canned broker responses by URL fragment."""

    def __init__(self, posts: dict[str, object], text: str = "") -> None:
        self.posts = posts
        self.text_body = text
        self.calls: list[tuple[str, str, object]] = []

    async def post_json(self, url: str, payload: object, **_: object) -> object:
        self.calls.append(("POST", url, payload))
        for fragment, response in self.posts.items():
            if fragment in url:
                if isinstance(response, Exception):
                    raise response
                return response
        raise AssertionError(f"unexpected POST {url}")

    async def text(self, url: str, **_: object) -> str:
        self.calls.append(("GET", url, None))
        return self.text_body


@pytest.fixture(autouse=True)
def _reset_module_caches():
    AngelOneBroker._token_map = None
    AngelOneBroker._token_map_at = None
    AngelOneBroker._jwt = None
    AngelOneBroker._jwt_at = None
    DhanBroker._scrip_map = None
    DhanBroker._scrip_map_at = None
    yield


@pytest.fixture
def angel(monkeypatch) -> AngelOneBroker:
    monkeypatch.setattr(settings, "angel_api_key", "api-key", raising=False)
    monkeypatch.setattr(settings, "angel_client_code", "A123456", raising=False)
    monkeypatch.setattr(settings, "angel_password", "secret", raising=False)
    monkeypatch.setattr(settings, "angel_totp", "123456", raising=False)
    monkeypatch.setattr(settings, "angel_totp_secret", None, raising=False)
    broker = AngelOneBroker()
    broker.http = _StubHttp(
        posts={
            "loginByPassword": {"status": True, "data": {"jwtToken": "jwt-token"}},
            "getCandleData": {"status": True, "data": _angel_rows()},
            "quote": {"status": True, "data": {"fetched": [{"ltp": 3291.75}]}},
        },
        text=broker_mod.json.dumps(ANGEL_MASTER),
    )
    return broker


@pytest.fixture
def dhan(monkeypatch) -> DhanBroker:
    monkeypatch.setattr(settings, "dhan_client_id", "1000000001", raising=False)
    monkeypatch.setattr(settings, "dhan_access_token", "dhan-jwt", raising=False)
    broker = DhanBroker()
    broker.http = _StubHttp(
        posts={
            "/charts/historical": _dhan_closes(),
            "/marketfeed/ltp": {
                "status": "success",
                "data": {"NSE_EQ": {"11536": {"last_price": 4321.5}}},
            },
        },
        text=DHAN_MASTER,
    )
    return broker


# -- TOTP ------------------------------------------------------------------

def test_totp_matches_rfc6238_vector():
    # RFC 6238 appendix B: ASCII secret "12345678901234567890" (base32 below).
    moment = datetime.fromtimestamp(59, tz=timezone.utc)
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert totp_code(secret, at=moment) == "287082"
    assert totp_code(secret, at=datetime.fromtimestamp(1111111109, tz=timezone.utc)) == "081804"


def test_totp_rejects_invalid_secret():
    from app.core.errors import ProviderError

    with pytest.raises(ProviderError):
        totp_code("not base32!!")


# -- timestamp parsing -----------------------------------------------------

def test_parse_day_handles_broker_timestamp_shapes():
    stamp = _dhan_closes(days=1)["timestamp"][0]
    assert _parse_day("2026-11-03T00:00:00+05:30") == date(2026, 11, 3)
    assert _parse_day("2026-11-03") == date(2026, 11, 3)
    assert _parse_day(stamp) == SERIES_START
    assert _parse_day(stamp * 1000) == SERIES_START  # Dhan intraday-style ms
    assert _parse_day(None) is None


# -- Angel One -------------------------------------------------------------

def test_angel_instrument_master_keeps_only_nse_equities(angel: AngelOneBroker):
    import asyncio

    mapping = asyncio.run(angel._instruments())

    assert mapping == {"TCS": "11536", "RELIANCE": "2885"}


def test_angel_history_uses_documented_candle_request(angel: AngelOneBroker):
    import asyncio

    closes = asyncio.run(angel.history("TCS", days=30))

    assert len(closes) == SERIES_DAYS
    assert closes[SERIES_START] == pytest.approx(3000.0)
    assert closes[SERIES_START + timedelta(days=SERIES_DAYS - 1)] == pytest.approx(3190.0)
    candle_call = next(c for c in angel.http.calls if "getCandleData" in c[1])
    payload = candle_call[2]
    assert payload["exchange"] == "NSE"
    assert payload["symboltoken"] == "11536"
    assert payload["interval"] == "ONE_DAY"
    assert payload["fromdate"].endswith("09:15")
    assert payload["todate"].endswith("15:30")


def test_angel_latest_price_uses_ltp_quote(angel: AngelOneBroker):
    import asyncio

    quote = asyncio.run(angel.latest_price("TCS"))

    assert quote["price"] == pytest.approx(3291.75)
    assert quote["currency"] == "INR"
    assert quote["exchange"] == "NSE"
    quote_call = next(c for c in angel.http.calls if "quote" in c[1])
    assert quote_call[2]["exchangeTokens"] == {"NSE": ["11536"]}


def test_angel_benchmark_uses_nifty_index_token(angel: AngelOneBroker):
    import asyncio

    closes = asyncio.run(angel.benchmark_history(days=30))

    assert len(closes) == SERIES_DAYS
    tokens = [c[2]["symboltoken"] for c in angel.http.calls if "getCandleData" in c[1]]
    assert settings.angel_nifty_token in tokens


def test_angel_beta_is_against_nifty_not_spy(angel: AngelOneBroker):
    import asyncio

    out = asyncio.run(angel.compute_beta("TCS", days=30))

    assert out["benchmark"] == settings.nse_benchmark_index
    assert "NIFTY" in out["window"] and "SPY" not in out["window"]
    assert out["observations"] == SERIES_DAYS - 1
    # Identical stock and index series -> beta ~1 with a near-perfect fit.
    assert 0.9 < out["beta"] < 1.1
    assert out["r_squared"] > 0.99


# -- Dhan ------------------------------------------------------------------

def test_dhan_scrip_master_keeps_only_nse_equity(dhan: DhanBroker):
    import asyncio

    mapping = asyncio.run(dhan._scrips())

    assert mapping == {"TCS": "11536"}


def test_dhan_history_request_and_parsing(dhan: DhanBroker):
    import asyncio

    closes = asyncio.run(dhan.history("TCS", days=30))

    assert len(closes) == SERIES_DAYS
    assert closes[SERIES_START] == pytest.approx(3000.0)
    assert max(closes) == SERIES_START + timedelta(days=SERIES_DAYS - 1)
    call = next(c for c in dhan.http.calls if "/charts/historical" in c[1])
    assert call[2]["securityId"] == "11536"
    assert call[2]["exchangeSegment"] == "NSE_EQ"
    assert call[2]["instrument"] == "EQUITY"


def test_dhan_index_history_uses_idx_i_segment(dhan: DhanBroker):
    import asyncio

    asyncio.run(dhan.benchmark_history(days=30))

    call = next(c for c in dhan.http.calls if "/charts/historical" in c[1])
    assert call[2]["securityId"] == settings.dhan_nifty_security_id
    assert call[2]["exchangeSegment"] == settings.dhan_index_segment
    assert call[2]["instrument"] == "INDEX"


def test_dhan_latest_price_reads_marketfeed(dhan: DhanBroker):
    import asyncio

    quote = asyncio.run(dhan.latest_price("TCS"))

    assert quote["price"] == pytest.approx(4321.5)
    call = next(c for c in dhan.http.calls if "/marketfeed/ltp" in c[1])
    assert call[2] == {"NSE_EQ": [11536]}


# -- chain: broker only wins when it actually answers -----------------------

class _Dummy(BrokerMarketData):
    def __init__(self, *, ok: bool, name: str) -> None:
        self.name = name
        self.label = name.upper()
        self._ok = ok

    @property
    def available(self) -> bool:
        return True

    async def latest_price(self, symbol: str) -> dict:
        if not self._ok:
            from app.core.errors import ProviderError
            raise ProviderError("HTTP 401 from broker — credentials rejected or expired.")
        return {"price": 100.0, "currency": "INR", "date": date(2026, 11, 3),
                "exchange": "NSE", "instrument": "EQ"}

    async def history(self, symbol: str, days: int | None = None) -> dict[date, float]:
        return {}

    async def benchmark_history(self, days: int | None = None) -> dict[date, float]:
        return {}


def test_chain_skips_a_failing_broker_and_reports_why():
    import asyncio

    chain = BrokerChain([_Dummy(ok=False, name="kite"), _Dummy(ok=True, name="dhan")])
    broker, notes = asyncio.run(chain.select("TCS"))

    assert broker is not None and broker.name == "dhan"
    assert len(notes) == 1 and "KITE" in notes[0] and "bhavcopy" in notes[0]


def test_chain_returns_none_when_no_broker_answers():
    import asyncio

    chain = BrokerChain([_Dummy(ok=False, name="kite")])
    broker, notes = asyncio.run(chain.select("TCS"))

    assert broker is None
    assert len(notes) == 1


def test_chain_without_credentials_does_no_network_work():
    import asyncio

    broker, notes = asyncio.run(BrokerChain([]).select("TCS"))

    assert broker is None and notes == []


def test_configured_brokers_follow_priority_and_skip_unconfigured(monkeypatch):
    monkeypatch.setattr(settings, "market_data_priority", "dhan,angelone,kite", raising=False)
    monkeypatch.setattr(settings, "dhan_client_id", "1", raising=False)
    monkeypatch.setattr(settings, "dhan_access_token", "t", raising=False)
    monkeypatch.setattr(settings, "angel_api_key", None, raising=False)
    monkeypatch.setattr(settings, "angel_client_code", None, raising=False)
    monkeypatch.setattr(settings, "angel_password", None, raising=False)
    monkeypatch.setattr(settings, "angel_totp", None, raising=False)
    monkeypatch.setattr(settings, "angel_totp_secret", None, raising=False)
    monkeypatch.setattr(settings, "kite_api_key", None, raising=False)
    monkeypatch.setattr(settings, "kite_access_token", None, raising=False)

    assert [b.name for b in configured_brokers()] == ["dhan"]


def test_no_credentials_means_nse_bhavcopy_path(monkeypatch):
    for field in ("dhan_client_id", "dhan_access_token", "kite_api_key",
                  "kite_access_token", "angel_api_key", "angel_client_code",
                  "angel_password", "angel_totp", "angel_totp_secret"):
        monkeypatch.setattr(settings, field, None, raising=False)

    assert configured_brokers() == []
    assert BrokerChain().configured is False


# -- provenance ------------------------------------------------------------

def _periods() -> list[PeriodData]:
    return [PeriodData(period="FY2026", fiscal_year=2026, end_date=date(2026, 3, 31))]


def _values(**over: float | None) -> dict[str, float | None]:
    values: dict[str, float | None] = {
        "tax_rate": 0.25, "beta": 1.25, "risk_free_rate": 0.0706,
        "market_risk_premium": 0.065, "cost_of_debt": 0.08, "target_de": 0.08,
        "market_equity": 5e12, "market_debt": 4e11, "terminal_growth": 0.04,
    }
    values.update(over)
    return values


def _options() -> ValuationOptions:
    return ValuationOptions(beta_method="market", cost_of_equity_method="capm",
                            capital_structure_method="target")


def test_indian_beta_is_not_labelled_as_a_spy_regression():
    out = build_wacc(
        _values(), _options(), _periods(),
        beta_source="NSE India (month-end bhavcopy closes vs NIFTY 50)",
        risk_free_source="FRED INDIRLTLT01STM (India 10Y G-Sec) as of 2026-11-01 (7.06%)",
    )

    assert "NIFTY 50" in out.beta.source
    assert "SPY" not in out.beta.source
    assert "NIFTY 50" in (out.beta.note or "")
    assert "DGS10" not in out.risk_free_rate.source
    assert "INDIRLTLT01STM" in out.risk_free_rate.source


def test_us_beta_labels_are_unchanged_without_a_market_source():
    out = build_wacc(_values(), _options(), _periods())

    assert out.beta.source == "Market regression vs SPY"
    assert out.risk_free_rate.source == "FRED DGS10 / user"
