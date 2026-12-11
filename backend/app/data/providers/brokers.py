"""SEBI-registered broker APIs as an optional NSE market-data source.

Kite Connect (Zerodha), SmartAPI (Angel One) and Dhan all publish documented
REST APIs for daily OHLC of NSE equities and indices. They are wrapped here
behind one small interface so the India pipeline can prefer a broker feed and
fall back to the official NSE bhavcopy **only** when no broker is configured or
every configured broker fails its live probe.

Preference order comes from ``MARKET_DATA_PRIORITY`` (default
``kite,angelone,dhan``). A broker is used only after a cheap live call
succeeds, so a misconfigured or expired token never silently replaces the
working NSE path — it degrades back to bhavcopy with a warning.

Fundamentals are **not** available from any of these APIs: annual statements
keep coming from NSE XBRL filings. Brokers supply prices, benchmark history and
therefore beta.
"""
from __future__ import annotations

import asyncio
import base64
import csv
import hashlib
import hmac
import io
import json
import logging
from abc import ABC, abstractmethod
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable

from ...core.config import settings
from ...core.errors import ProviderError
from .base import HttpClient, today

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))


def _short(exc: Exception, limit: int = 160) -> str:
    text = getattr(exc, "detail", None) or str(exc) or exc.__class__.__name__
    text = " ".join(str(text).split())
    return text[:limit] + ("…" if len(text) > limit else "")


def totp_code(secret: str, *, at: datetime | None = None, digits: int = 6,
              period: int = 30) -> str:
    """RFC 6238 TOTP (SHA-1) — SmartAPI login needs the current 6-digit code.

    Implemented with the standard library so enabling Angel One does not add a
    dependency; identical to what authenticator apps generate.
    """
    raw = (secret or "").strip().replace(" ", "").upper()
    if not raw:
        raise ProviderError("Angel One TOTP secret is empty.",
                            hint="Set ANGEL_TOTP_SECRET to the base32 secret from the QR code.")
    padded = raw + "=" * (-len(raw) % 8)
    try:
        key = base64.b32decode(padded, casefold=True)
    except Exception as exc:  # noqa: BLE001
        raise ProviderError("Angel One TOTP secret is not valid base32.",
                            hint="Copy the secret exactly from the authenticator setup screen.") from exc
    moment = at or datetime.now(timezone.utc)
    counter = int(moment.timestamp()) // period
    digest = hmac.new(key, counter.to_bytes(8, "big"), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = int.from_bytes(digest[offset:offset + 4], "big") & 0x7FFFFFFF
    return str(value % (10 ** digits)).zfill(digits)


def _parse_day(value: Any) -> date | None:
    """Parse the several timestamp shapes brokers return into a trading date."""
    if isinstance(value, datetime):
        return value.astimezone(IST).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)):
        stamp = value / 1000 if value > 10_000_000_000 else value
        return datetime.fromtimestamp(float(stamp), tz=timezone.utc).astimezone(IST).date()
    if isinstance(value, str) and value.strip():
        text = value.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            try:
                return date.fromisoformat(text[:10])
            except ValueError:
                return None
        return parsed.astimezone(IST).date() if parsed.tzinfo else parsed.date()
    return None


class BrokerMarketData(ABC):
    """Daily closes + latest price for NSE symbols from a broker API."""

    name: str = "broker"
    label: str = "Broker API"

    @property
    @abstractmethod
    def available(self) -> bool:
        """True when credentials are present (and any SDK dependency exists)."""

    @abstractmethod
    async def latest_price(self, symbol: str) -> dict:
        """``{price, currency, date, exchange, instrument}`` for an NSE equity."""

    @abstractmethod
    async def history(self, symbol: str, days: int | None = None) -> dict[date, float]:
        """Daily closes for the equity, keyed by trading date."""

    @abstractmethod
    async def benchmark_history(self, days: int | None = None) -> dict[date, float]:
        """Daily closes for the benchmark index (NIFTY 50 by default)."""

    # -- shared: beta from date-aligned daily closes ------------------------
    async def compute_beta(self, symbol: str, days: int | None = None) -> dict:
        from ...valuation.beta import regression_beta

        window_days = int(days or settings.broker_history_days)
        stock, index = await asyncio.gather(
            self.history(symbol, window_days),
            self.benchmark_history(window_days),
        )
        common = sorted(set(stock) & set(index))
        if len(common) < 13:
            raise ProviderError(
                f"Only {max(len(common) - 1, 0)} overlapping trading days between "
                f"'{symbol}' and {settings.nse_benchmark_index} via {self.label}.",
                hint="Retry later, or provide beta manually on the Assumptions page.",
            )
        closes_s = [stock[d] for d in common]
        closes_b = [index[d] for d in common]
        s = [(closes_s[i] / closes_s[i - 1]) - 1 for i in range(1, len(closes_s))]
        b = [(closes_b[i] / closes_b[i - 1]) - 1 for i in range(1, len(closes_b))]
        beta, alpha, r2 = regression_beta(s, b)
        return {
            "beta": round(float(beta), 4),
            "alpha_daily": float(alpha),
            "r_squared": round(float(r2), 4),
            "observations": len(common) - 1,
            "benchmark": settings.nse_benchmark_index,
            "window": (f"{window_days} days of daily closes via {self.label} vs "
                       f"{settings.nse_benchmark_index}, "
                       f"date-aligned ({common[0]} to {common[-1]})"),
        }


# ---------------------------------------------------------------------------
# Angel One — SmartAPI
# ---------------------------------------------------------------------------

ANGEL_LOGIN_PATH = "/rest/auth/angelbroking/user/v1/loginByPassword"
ANGEL_CANDLE_PATH = "/rest/secure/angelbroking/historical/v1/getCandleData"
ANGEL_QUOTE_PATH = "/rest/secure/angelbroking/market/v1/quote/"


class AngelOneBroker(BrokerMarketData):
    """Angel One SmartAPI — REST login (password + TOTP), candles and LTP."""

    name = "angelone"
    label = "Angel One SmartAPI"

    _token_map: dict[str, str] | None = None
    _token_map_at: datetime | None = None
    _jwt: str | None = None
    _jwt_at: datetime | None = None

    def __init__(self) -> None:
        self.http = HttpClient()
        self._lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        s = settings
        return bool(
            (s.angel_api_key or "").strip()
            and (s.angel_client_code or "").strip()
            and (s.angel_password or "").strip()
            and ((s.angel_totp_secret or "").strip() or (s.angel_totp or "").strip())
        )

    @property
    def available(self) -> bool:
        return self.configured

    # -- auth --------------------------------------------------------------
    def _headers(self, jwt: str | None = None) -> dict[str, str]:
        s = settings
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-UserType": "USER",
            "X-SourceID": "WEB",
            "X-ClientLocalIP": s.angel_client_ip,
            "X-ClientPublicIP": s.angel_client_ip,
            "X-MACAddress": s.angel_mac_address,
            "X-PrivateKey": (s.angel_api_key or "").strip(),
        }
        if jwt:
            headers["Authorization"] = f"Bearer {jwt}"
        return headers

    async def _login(self) -> str:
        s = settings
        async with self._lock:
            if self._jwt and self._jwt_at and \
                    datetime.now(timezone.utc) - self._jwt_at < timedelta(hours=8):
                return self._jwt
            code = (s.angel_totp or "").strip() or totp_code(s.angel_totp_secret or "")
            payload = {
                "clientcode": (s.angel_client_code or "").strip(),
                "password": (s.angel_password or "").strip(),
                "totp": code,
            }
            data = await self.http.post_json(
                s.angel_base_url.rstrip("/") + ANGEL_LOGIN_PATH,
                payload, headers=self._headers(),
            )
            if not isinstance(data, dict) or not data.get("status"):
                raise ProviderError(
                    f"Angel One login rejected: {_short(ProviderError(str(data)))}",
                    hint="Check ANGEL_API_KEY / ANGEL_CLIENT_CODE / ANGEL_PASSWORD / ANGEL_TOTP_SECRET.",
                )
            jwt = ((data.get("data") or {}) if isinstance(data.get("data"), dict) else {}).get("jwtToken")
            if not jwt:
                raise ProviderError("Angel One login returned no JWT token.",
                                    hint="Request a new TOTP-enabled API key from SmartAPI.")
            type(self)._jwt = jwt
            type(self)._jwt_at = datetime.now(timezone.utc)
            return jwt

    async def _post(self, path: str, payload: dict) -> dict:
        s = settings
        jwt = await self._login()
        data = await self.http.post_json(
            s.angel_base_url.rstrip("/") + path, payload, headers=self._headers(jwt))
        if not isinstance(data, dict) or data.get("status") is False:
            message = (data or {}).get("message") if isinstance(data, dict) else data
            raise ProviderError(f"Angel One API error: {_short(ProviderError(str(message)))}",
                                hint="Angel One tokens expire daily; re-run with a fresh TOTP secret.")
        return data

    # -- instruments -------------------------------------------------------
    async def _instruments(self) -> dict[str, str]:
        """``{NSE trading symbol: symbol token}`` from the public scrip master."""
        if self._token_map and self._token_map_at and \
                datetime.now(timezone.utc) - self._token_map_at < timedelta(hours=12):
            return self._token_map
        raw = await self.http.text(settings.angel_instruments_url)
        try:
            rows = json.loads(raw)
        except ValueError as exc:
            raise ProviderError("Angel One instrument master is not valid JSON.",
                                hint="Retry later or check ANGEL_INSTRUMENTS_URL.") from exc
        mapping: dict[str, str] = {}
        for row in rows if isinstance(rows, list) else []:
            if str(row.get("exch_seg", "")).upper() != "NSE":
                continue
            # Cash equities in the published master carry an empty
            # ``instrumenttype`` and a ``-EQ`` symbol suffix; indices are
            # ``AMXIDX`` and bonds/NCDs end in other suffixes.
            symbol = str(row.get("symbol", "")).strip().upper()
            token = str(row.get("token", "")).strip()
            if not symbol.endswith("-EQ") or not token:
                continue
            mapping[symbol.removesuffix("-EQ")] = token
        if not mapping:
            raise ProviderError("Angel One instrument master contained no NSE equities.")
        type(self)._token_map = mapping
        type(self)._token_map_at = datetime.now(timezone.utc)
        return mapping

    async def _token(self, symbol: str) -> str:
        wanted = symbol.strip().upper()
        mapping = await self._instruments()
        token = mapping.get(wanted)
        if token is None:
            raise ProviderError(f"'{wanted}' is not listed in the Angel One NSE instrument master.",
                                hint="Check the NSE symbol spelling.")
        return token

    # -- market data -------------------------------------------------------
    async def _candles(self, token: str, days: int) -> dict[date, float]:
        end = today()
        start = end - timedelta(days=days)
        payload = {
            "exchange": "NSE",
            "symboltoken": token,
            "interval": "ONE_DAY",
            "fromdate": f"{start:%Y-%m-%d} 09:15",
            "todate": f"{end:%Y-%m-%d} 15:30",
        }
        data = await self._post(ANGEL_CANDLE_PATH, payload)
        rows = data.get("data") or []
        closes: dict[date, float] = {}
        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) < 5:
                continue
            day = _parse_day(row[0])
            if day is None:
                continue
            try:
                closes[day] = float(row[4])
            except (TypeError, ValueError):
                continue
        return closes

    async def history(self, symbol: str, days: int | None = None) -> dict[date, float]:
        token = await self._token(symbol)
        closes = await self._candles(token, int(days or settings.broker_history_days))
        if not closes:
            raise ProviderError(f"Angel One returned no daily candles for '{symbol}'.")
        return closes

    async def benchmark_history(self, days: int | None = None) -> dict[date, float]:
        closes = await self._candles(settings.angel_nifty_token,
                                     int(days or settings.broker_history_days))
        if not closes:
            raise ProviderError("Angel One returned no NIFTY 50 index candles.")
        return closes

    async def latest_price(self, symbol: str) -> dict:
        token = await self._token(symbol)
        payload = {"mode": "LTP", "exchangeTokens": {"NSE": [token]}}
        try:
            data = await self._post(ANGEL_QUOTE_PATH, payload)
            fetched = ((data.get("data") or {}) or {}).get("fetched") or []
            for row in fetched:
                ltp = row.get("ltp") or row.get("lastPrice") or row.get("close")
                if ltp is not None:
                    return {"price": float(ltp), "currency": "INR", "date": today(),
                            "exchange": "NSE", "instrument": "EQ"}
        except ProviderError as exc:
            logger.info("Angel One LTP unavailable (%s); using last candle close.", _short(exc))
        closes = await self._candles(token, 10)
        if not closes:
            raise ProviderError(f"Angel One returned no price for '{symbol}'.")
        last_day = max(closes)
        return {"price": closes[last_day], "currency": "INR", "date": last_day,
                "exchange": "NSE", "instrument": "EQ"}


# ---------------------------------------------------------------------------
# Dhan — DhanHQ API v2
# ---------------------------------------------------------------------------

DHAN_HISTORY_PATH = "/v2/charts/historical"
DHAN_LTP_PATH = "/v2/marketfeed/ltp"


class DhanBroker(BrokerMarketData):
    """Dhan v2 — access-token auth, daily candles and LTP."""

    name = "dhan"
    label = "Dhan (DhanHQ API v2)"

    _scrip_map: dict[str, str] | None = None
    _scrip_map_at: datetime | None = None

    def __init__(self) -> None:
        self.http = HttpClient()

    @property
    def configured(self) -> bool:
        return bool((settings.dhan_client_id or "").strip()
                    and (settings.dhan_access_token or "").strip())

    @property
    def available(self) -> bool:
        return self.configured

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "access-token": (settings.dhan_access_token or "").strip(),
            "client-id": (settings.dhan_client_id or "").strip(),
        }

    async def _post(self, path: str, payload: dict) -> dict:
        data = await self.http.post_json(
            settings.dhan_base_url.rstrip("/") + path, payload, headers=self._headers())
        if not isinstance(data, dict):
            raise ProviderError("Dhan returned an unexpected response.",
                                hint="Check DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN.")
        status = str(data.get("status", "")).lower()
        if status and status not in {"success", "ok"}:
            raise ProviderError(
                f"Dhan API error: {_short(ProviderError(str(data.get('errorMessage') or data.get('remarks') or status)))}",
                hint="Dhan access tokens expire daily; regenerate DHAN_ACCESS_TOKEN.",
            )
        return data

    async def _scrips(self) -> dict[str, str]:
        """``{NSE trading symbol: security id}`` from Dhan's public scrip master."""
        if self._scrip_map and self._scrip_map_at and \
                datetime.now(timezone.utc) - self._scrip_map_at < timedelta(hours=12):
            return self._scrip_map
        raw = await self.http.text(settings.dhan_scrip_master_url)
        mapping: dict[str, str] = {}
        for row in csv.DictReader(io.StringIO(raw)):
            if str(row.get("SEM_EXM_EXCH_ID", "")).upper() != "NSE":
                continue
            if str(row.get("SEM_SEGMENT", "")).upper() != "E":
                continue
            if str(row.get("SEM_INSTRUMENT_NAME", "")).upper() != "EQUITY":
                continue
            symbol = str(row.get("SEM_TRADING_SYMBOL", "")).upper()
            security_id = str(row.get("SEM_SMST_SECURITY_ID", "")).strip()
            if symbol and security_id:
                mapping[symbol] = security_id
        if not mapping:
            raise ProviderError("Dhan scrip master contained no NSE equities.",
                                hint="Check DHAN_SCRIP_MASTER_URL.")
        type(self)._scrip_map = mapping
        type(self)._scrip_map_at = datetime.now(timezone.utc)
        return mapping

    async def _security_id(self, symbol: str) -> str:
        wanted = symbol.strip().upper()
        mapping = await self._scrips()
        security_id = mapping.get(wanted)
        if security_id is None:
            raise ProviderError(f"'{wanted}' is not listed in the Dhan NSE scrip master.",
                                hint="Check the NSE symbol spelling.")
        return security_id

    async def _candles(self, security_id: str, days: int, *,
                       segment: str, instrument: str) -> dict[date, float]:
        end = today()
        start = end - timedelta(days=days)
        payload = {
            "securityId": str(security_id),
            "exchangeSegment": segment,
            "instrument": instrument,
            "expiryCode": 0,
            "oi": False,
            "fromDate": f"{start:%Y-%m-%d}",
            "toDate": f"{end:%Y-%m-%d}",
        }
        data = await self._post(DHAN_HISTORY_PATH, payload)
        closes_raw = data.get("close") or []
        stamps = data.get("timestamp") or []
        closes: dict[date, float] = {}
        for stamp, close in zip(stamps, closes_raw):
            day = _parse_day(stamp)
            if day is None:
                continue
            try:
                closes[day] = float(close)
            except (TypeError, ValueError):
                continue
        return closes

    async def history(self, symbol: str, days: int | None = None) -> dict[date, float]:
        security_id = await self._security_id(symbol)
        closes = await self._candles(security_id, int(days or settings.broker_history_days),
                                     segment="NSE_EQ", instrument="EQUITY")
        if not closes:
            raise ProviderError(f"Dhan returned no daily candles for '{symbol}'.")
        return closes

    async def benchmark_history(self, days: int | None = None) -> dict[date, float]:
        closes = await self._candles(settings.dhan_nifty_security_id,
                                     int(days or settings.broker_history_days),
                                     segment=settings.dhan_index_segment, instrument="INDEX")
        if not closes:
            raise ProviderError("Dhan returned no NIFTY 50 index candles.")
        return closes

    async def latest_price(self, symbol: str) -> dict:
        security_id = await self._security_id(symbol)
        try:
            body = {"NSE_EQ": [int(security_id)]}
        except ValueError:
            body = {"NSE_EQ": [security_id]}
        try:
            data = await self._post(DHAN_LTP_PATH, body)
            node = (((data.get("data") or {}).get("NSE_EQ") or {}).get(str(security_id)) or {})
            ltp = node.get("last_price")
            if ltp is not None:
                return {"price": float(ltp), "currency": "INR", "date": today(),
                        "exchange": "NSE", "instrument": "EQ"}
        except ProviderError as exc:
            logger.info("Dhan LTP unavailable (%s); using last candle close.", _short(exc))
        closes = await self._candles(security_id, 10, segment="NSE_EQ", instrument="EQUITY")
        if not closes:
            raise ProviderError(f"Dhan returned no price for '{symbol}'.")
        last_day = max(closes)
        return {"price": closes[last_day], "currency": "INR", "date": last_day,
                "exchange": "NSE", "instrument": "EQ"}


# ---------------------------------------------------------------------------
# Chain: first configured broker that answers wins; otherwise NSE bhavcopy
# ---------------------------------------------------------------------------

def build_broker(name: str) -> BrokerMarketData | None:
    key = (name or "").strip().lower()
    if key in {"kite", "zerodha", "zerodha_kite"}:
        from .kite import KiteMarketProvider
        return KiteMarketProvider()
    if key in {"angel", "angelone", "angel_one", "smartapi"}:
        return AngelOneBroker()
    if key in {"dhan", "dhanhq"}:
        return DhanBroker()
    return None


def configured_brokers() -> list[BrokerMarketData]:
    """Brokers with credentials present, in ``MARKET_DATA_PRIORITY`` order."""
    order: Iterable[str] = (settings.market_data_priority or "").split(",")
    out: list[BrokerMarketData] = []
    seen: set[str] = set()
    for name in order:
        broker = build_broker(name)
        if broker is None or broker.name in seen:
            continue
        seen.add(broker.name)
        if broker.available:
            out.append(broker)
    return out


class BrokerChain:
    """Resolve the first broker that actually answers for this symbol."""

    def __init__(self, brokers: list[BrokerMarketData] | None = None) -> None:
        self.brokers = configured_brokers() if brokers is None else brokers

    @property
    def configured(self) -> bool:
        return bool(self.brokers)

    async def select(self, symbol: str) -> tuple[BrokerMarketData | None, list[str]]:
        """Probe each configured broker; return the first working one.

        Returns ``(None, notes)`` when nothing is configured or every probe
        failed — callers then keep the official NSE bhavcopy path.
        """
        notes: list[str] = []
        for broker in self.brokers:
            try:
                await broker.latest_price(symbol)
            except Exception as exc:  # noqa: BLE001 - third-party clients raise broadly
                notes.append(f"{broker.label} unavailable for {symbol} "
                             f"({_short(exc)}) — using the official NSE bhavcopy instead.")
                logger.warning("Broker %s probe failed for %s: %s", broker.name, symbol, _short(exc))
                continue
            return broker, notes
        return None, notes
