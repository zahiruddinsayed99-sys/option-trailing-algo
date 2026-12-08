"""Read-only offline data providers (static fixtures and deterministic mocks) for P1 Shadow Observer.

Live OpenAlgo/Fyers polling is intentionally absent in P1 offline development.
"""

from __future__ import annotations

import json
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from shadow_observer.models import FuturesContext, OHLCVBar


@dataclass
class RawEODInput:
    """Raw market input payload for a previous trading-day EOD snapshot."""

    instrument: str
    trading_date: str
    source_timestamp_ist: Optional[str]
    index_open: float
    index_high: float
    index_low: float
    index_close: float
    bars: List[OHLCVBar] = field(default_factory=list)
    prior_daily_closes: List[float] = field(default_factory=list)
    india_vix: Optional[float] = None
    india_vix_prev_close: Optional[float] = None
    atm_strike: Optional[float] = None
    atm_iv_pct: Optional[float] = None
    expiry_date: Optional[str] = None
    dte: Optional[int] = None
    futures_context: Optional[FuturesContext] = None
    provider_name: str = "offline_provider"
    raw_metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class RawMorningInput:
    """Raw market input payload for a 9:20-9:30 IST morning snapshot."""

    instrument: str
    trading_date: str
    source_timestamp_ist: Optional[str]
    open_price: float
    morning_high: float
    morning_low: float
    morning_price: float
    bars: List[OHLCVBar] = field(default_factory=list)
    index_volume: Optional[float] = None
    futures_or_option_volume: Optional[float] = None
    india_vix: Optional[float] = None
    atm_strike: Optional[float] = None
    atm_ce_symbol: Optional[str] = None
    atm_pe_symbol: Optional[str] = None
    atm_ce_premium: Optional[float] = None
    atm_pe_premium: Optional[float] = None
    atm_iv_pct: Optional[float] = None
    expiry_date: Optional[str] = None
    dte: Optional[int] = None
    provider_name: str = "offline_provider"
    raw_metadata: Dict[str, Any] = field(default_factory=dict)


def _parse_bars(items: Optional[List[Dict[str, Any]]]) -> List[OHLCVBar]:
    bars: List[OHLCVBar] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        bars.append(
            OHLCVBar(
                timestamp_ist=str(item.get("timestamp_ist", item.get("timestamp", ""))),
                open=item.get("open", 0.0),
                high=item.get("high", 0.0),
                low=item.get("low", 0.0),
                close=item.get("close", 0.0),
                volume=item.get("volume"),
            )
        )
    return bars


def _parse_futures(raw: Optional[Dict[str, Any]]) -> Optional[FuturesContext]:
    if not isinstance(raw, dict):
        return None
    if not raw.get("symbol") or raw.get("close") is None:
        return None
    return FuturesContext(
        symbol=str(raw["symbol"]),
        exchange=str(raw.get("exchange", "")),
        close=float(raw["close"]),
        basis_points=raw.get("basis_points"),
        basis_pct=raw.get("basis_pct"),
        volume=raw.get("volume"),
    )


def raw_eod_from_dict(data: Dict[str, Any], provider_name: str = "static_fixture") -> RawEODInput:
    """Constructs a RawEODInput from a parsed JSON dict."""
    meta = dict(data.get("raw_metadata") or {})
    if data.get("data_source") and "data_source" not in meta:
        meta["data_source"] = str(data["data_source"])
    return RawEODInput(
        instrument=str(data.get("instrument", "")).upper(),
        trading_date=str(data.get("trading_date", "")),
        source_timestamp_ist=data.get("source_timestamp_ist"),
        index_open=data.get("index_open", 0.0),
        index_high=data.get("index_high", 0.0),
        index_low=data.get("index_low", 0.0),
        index_close=data.get("index_close", 0.0),
        bars=_parse_bars(data.get("bars")),
        prior_daily_closes=list(data.get("prior_daily_closes") or []),
        india_vix=data.get("india_vix"),
        india_vix_prev_close=data.get("india_vix_prev_close"),
        atm_strike=data.get("atm_strike"),
        atm_iv_pct=data.get("atm_iv_pct"),
        expiry_date=data.get("expiry_date"),
        dte=data.get("dte"),
        futures_context=_parse_futures(data.get("futures_context")),
        provider_name=provider_name,
        raw_metadata=meta,
    )


def raw_morning_from_dict(data: Dict[str, Any], provider_name: str = "static_fixture") -> RawMorningInput:
    """Constructs a RawMorningInput from a parsed JSON dict."""
    meta = dict(data.get("raw_metadata") or {})
    if data.get("data_source") and "data_source" not in meta:
        meta["data_source"] = str(data["data_source"])
    return RawMorningInput(
        instrument=str(data.get("instrument", "")).upper(),
        trading_date=str(data.get("trading_date", "")),
        source_timestamp_ist=data.get("source_timestamp_ist"),
        open_price=data.get("open_price", 0.0),
        morning_high=data.get("morning_high", 0.0),
        morning_low=data.get("morning_low", 0.0),
        morning_price=data.get("morning_price", 0.0),
        bars=_parse_bars(data.get("bars")),
        index_volume=data.get("index_volume"),
        futures_or_option_volume=data.get("futures_or_option_volume"),
        india_vix=data.get("india_vix"),
        atm_strike=data.get("atm_strike"),
        atm_ce_symbol=data.get("atm_ce_symbol"),
        atm_pe_symbol=data.get("atm_pe_symbol"),
        atm_ce_premium=data.get("atm_ce_premium"),
        atm_pe_premium=data.get("atm_pe_premium"),
        atm_iv_pct=data.get("atm_iv_pct"),
        expiry_date=data.get("expiry_date"),
        dte=data.get("dte"),
        provider_name=provider_name,
        raw_metadata=meta,
    )


class SnapshotDataProvider(ABC):
    """Abstract read-only provider for P1 EOD and Morning raw market inputs."""

    @abstractmethod
    def get_eod_input(self, instrument: str, trading_date: str) -> Optional[RawEODInput]:
        """Returns RawEODInput for (instrument, trading_date) or None if unavailable."""

    @abstractmethod
    def get_morning_input(self, instrument: str, trading_date: str) -> Optional[RawMorningInput]:
        """Returns RawMorningInput for (instrument, trading_date) or None if unavailable."""


class StaticFixtureProvider(SnapshotDataProvider):
    """Reads immutable JSON fixture files from disk for offline replay and tests.

    Supported file layout under `fixture_root`:
      - `eod/<INSTRUMENT>_<YYYY-MM-DD>.json`
      - `morning/<INSTRUMENT>_<YYYY-MM-DD>.json`
    """

    def __init__(self, fixture_root: str) -> None:
        self.fixture_root = os.path.abspath(fixture_root)

    def _load_json(self, subdir: str, instrument: str, trading_date: str) -> Optional[Dict[str, Any]]:
        path = os.path.join(self.fixture_root, subdir, f"{instrument.upper()}_{trading_date}.json")
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None

    def get_eod_input(self, instrument: str, trading_date: str) -> Optional[RawEODInput]:
        data = self._load_json("eod", instrument, trading_date)
        if data is None:
            return None
        return raw_eod_from_dict(data, provider_name="static_fixture")

    def get_morning_input(self, instrument: str, trading_date: str) -> Optional[RawMorningInput]:
        data = self._load_json("morning", instrument, trading_date)
        if data is None:
            return None
        return raw_morning_from_dict(data, provider_name="static_fixture")


class MockDataProvider(SnapshotDataProvider):
    """Deterministic in-memory provider supporting error injection for offline testing."""

    def __init__(self) -> None:
        self._eod: Dict[tuple[str, str], RawEODInput] = {}
        self._morning: Dict[tuple[str, str], RawMorningInput] = {}
        self._eod_errors: Dict[tuple[str, str], Exception] = {}
        self._morning_errors: Dict[tuple[str, str], Exception] = {}

    def register_eod(self, raw: RawEODInput) -> None:
        self._eod[(raw.instrument.upper(), raw.trading_date)] = raw

    def register_morning(self, raw: RawMorningInput) -> None:
        self._morning[(raw.instrument.upper(), raw.trading_date)] = raw

    def register_eod_error(self, instrument: str, trading_date: str, exc: Exception) -> None:
        self._eod_errors[(instrument.upper(), trading_date)] = exc

    def register_morning_error(self, instrument: str, trading_date: str, exc: Exception) -> None:
        self._morning_errors[(instrument.upper(), trading_date)] = exc

    def get_eod_input(self, instrument: str, trading_date: str) -> Optional[RawEODInput]:
        key = (instrument.upper(), trading_date)
        if key in self._eod_errors:
            raise self._eod_errors[key]
        return self._eod.get(key)

    def get_morning_input(self, instrument: str, trading_date: str) -> Optional[RawMorningInput]:
        key = (instrument.upper(), trading_date)
        if key in self._morning_errors:
            raise self._morning_errors[key]
        return self._morning.get(key)
