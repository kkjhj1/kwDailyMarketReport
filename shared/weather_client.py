"""Provider-neutral, bounded-cache weather clients used by travel and market bots.

The module deliberately has no dependency on a bot-specific model package.  A provider
failure is represented as UNKNOWN; this is important for alerts where an absent answer
must never be interpreted as reassuring weather.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import quote, unquote, urlencode
from urllib.request import Request, urlopen


@dataclass(frozen=True)
class SharedWeatherSnapshot:
    scope_key: str
    status: str
    temp_c: Optional[float]
    apparent_temp_c: Optional[float]
    precip_mm: Optional[float]
    pop_pct: Optional[int]
    condition_ko: str
    advisory_ko: str
    is_severe: bool
    severe_basis: str
    daily_summary: tuple[str, ...]
    observed_at: str
    source: str


def normalize_data_go_kr_key(raw: str) -> str:
    """Decode one already-encoded key before ``urlencode`` encodes it once."""
    return unquote(str(raw or "").strip())


class _TtlLru:
    def __init__(self, maxsize: int = 64, ttl: float = 1800.0, clock: Callable[[], float] = time.monotonic):
        self.maxsize, self.ttl, self.clock = maxsize, ttl, clock
        self._items: OrderedDict[str, tuple[float, SharedWeatherSnapshot]] = OrderedDict()
        self._lock = threading.RLock()

    def get(self, key: str) -> Optional[SharedWeatherSnapshot]:
        with self._lock:
            item = self._items.get(key)
            if item is None:
                return None
            if self.clock() - item[0] >= self.ttl:
                self._items.pop(key, None)
                return None
            self._items.move_to_end(key)
            return item[1]

    def put(self, key: str, value: SharedWeatherSnapshot) -> SharedWeatherSnapshot:
        with self._lock:
            self._items[key] = (self.clock(), value)
            self._items.move_to_end(key)
            while len(self._items) > self.maxsize:
                self._items.popitem(last=False)
        return value


def _observed_at() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _unknown(scope: str, source: str, detail: str = "") -> SharedWeatherSnapshot:
    return SharedWeatherSnapshot(scope, "UNKNOWN", None, None, None, None, "확인 필요", detail or "확인 필요", False, "", (), _observed_at(), source)


def _http_json(url: str, params: dict[str, Any], timeout: float) -> Any:
    req = Request(url + ("?" + urlencode(params, doseq=True)), headers={"Accept": "application/json"})
    with urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


_WMO_KO = {
    0: "맑음", 1: "대체로 맑음", 2: "구름 조금", 3: "흐림", 45: "안개", 48: "결빙 안개",
    51: "이슬비", 53: "이슬비", 55: "강한 이슬비", 61: "비", 63: "비", 65: "강한 비",
    71: "눈", 73: "눈", 75: "강한 눈", 80: "소나기", 81: "소나기", 82: "강한 소나기",
    95: "뇌우", 96: "우박 동반 뇌우", 99: "우박 동반 뇌우",
}


class OpenMeteoForecastClient:
    BASE_URL = "https://api.open-meteo.com/v1/forecast"

    def __init__(self, timeout: float = 2.5, cache: Any = None, opener: Callable[..., Any] = urlopen):
        self.timeout = timeout
        self.cache = cache or _TtlLru()
        self.opener = opener

    def fetch(self, scope_key: str, lat: float, lon: float) -> SharedWeatherSnapshot:
        key = f"{scope_key}:{lat:.5f}:{lon:.5f}"
        cached = self.cache.get(key)
        if cached:
            return cached
        try:
            params = {"latitude": lat, "longitude": lon, "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max", "timezone": "auto", "forecast_days": 7}
            req = Request(self.BASE_URL + "?" + urlencode(params), headers={"Accept": "application/json"})
            with self.opener(req, timeout=self.timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
            daily = data.get("daily") or {}
            codes = list(daily.get("weather_code") or [])
            highs = list(daily.get("temperature_2m_max") or [])
            lows = list(daily.get("temperature_2m_min") or [])
            pops = list(daily.get("precipitation_probability_max") or [])
            if not codes and not highs:
                raise ValueError("empty daily forecast")
            severe = any(int(c or 0) >= 80 for c in codes) or any(int(p or 0) >= 70 for p in pops)
            summary = tuple(
                f"{(daily.get('time') or [''])[i] if i < len(daily.get('time') or []) else ''} "
                f"{_WMO_KO.get(int(c or 0), '확인 필요')} "
                f"{highs[i] if i < len(highs) else '?'}~{lows[i] if i < len(lows) else '?'}°C"
                for i, c in enumerate(codes[:7])
            )
            snap = SharedWeatherSnapshot(
                scope_key, "OK", float(highs[0]) if highs and highs[0] is not None else None,
                None, None, int(pops[0]) if pops and pops[0] is not None else None,
                _WMO_KO.get(int(codes[0] or 0), "확인 필요") if codes else "확인 필요",
                "예보 기반 주의" if severe else "", severe, "FORECAST_THRESHOLD" if severe else "", summary,
                _observed_at(), "OPEN_METEO",
            )
            return self.cache.put(key, snap)
        except Exception as exc:
            return _unknown(scope_key, "OPEN_METEO", f"weather error: {exc}")

    fetch_forecast = fetch


class KmaForecastClient:
    FORECAST_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getVilageFcst"
    WARNING_URL = "https://apis.data.go.kr/1360000/WthrWrnInfoService/getWthrWrnList"

    def __init__(self, service_key: str = "", timeout: float = 2.5, cache: Any = None, opener: Callable[..., Any] = urlopen, api_key: Optional[str] = None):
        raw_key = api_key if api_key is not None else (service_key or os.getenv("DATA_GO_KR_SERVICE_KEY", ""))
        self.service_key, self.timeout = normalize_data_go_kr_key(raw_key), timeout
        self.cache, self.opener = cache or _TtlLru(), opener

    def _get(self, url: str, params: dict[str, Any]) -> Any:
        req = Request(url + "?" + urlencode(params), headers={"Accept": "application/json"})
        with self.opener(req, timeout=self.timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    def fetch(self, scope_key: str = "ICN") -> SharedWeatherSnapshot:
        cached = self.cache.get(scope_key)
        if cached:
            return cached
        if not self.service_key:
            return _unknown(scope_key, "KMA", "missing service key")
        try:
            kst_ref = datetime.now(timezone(timedelta(hours=9))) - timedelta(hours=1)
            valid_hours = [h for h in (2, 5, 8, 11, 14, 17, 20, 23) if h <= kst_ref.hour]
            if not valid_hours:
                kst_ref = kst_ref - timedelta(days=1)
                base_h = 23
            else:
                base_h = max(valid_hours)
            base = kst_ref.strftime("%Y%m%d")
            fcst = self._get(self.FORECAST_URL, {"serviceKey": self.service_key, "pageNo": 1, "numOfRows": 120, "dataType": "JSON", "base_date": base, "base_time": f"{base_h:02d}00", "nx": 55, "ny": 124})
            items = (((fcst.get("response") or {}).get("body") or {}).get("items") or {}).get("item") or []
            values = {str(i.get("category")): i.get("fcstValue") for i in items}
            if not values:
                raise ValueError("empty KMA forecast")
            warning = self._get(self.WARNING_URL, {"serviceKey": self.service_key, "pageNo": 1, "numOfRows": 20, "dataType": "JSON"})
            warning_items = (((warning.get("response") or {}).get("body") or {}).get("items") or {}).get("item") or []
            active_icn = [
                w for w in warning_items
                if "해제" not in str(w.get("title", ""))
                and (
                    not w.get("title")
                    or any(tok in str(w.get("title", "")) for tok in ("인천", "수도권", "서울", "경기", "서해중부", "전국"))
                )
            ]
            severe = bool(active_icn)
            condition = "맑음" if str(values.get("SKY", "1")) == "1" else "흐림"
            snap = SharedWeatherSnapshot(scope_key, "OK", _num(values.get("TMP")), _num(values.get("REH")), _num(values.get("PCP")), None, condition, "기상청 공식 특보" if severe else "", severe, "OFFICIAL_KMA" if severe else "", (), _observed_at(), "KMA")
            return self.cache.put(scope_key, snap)
        except Exception as exc:
            return _unknown(scope_key, "KMA", f"KMA error: {exc}")

    fetch_forecast = fetch


def _num(value: Any) -> Optional[float]:
    try:
        return float(value) if value not in (None, "", "-", "강수없음") else None
    except (TypeError, ValueError):
        return None


__all__ = ["SharedWeatherSnapshot", "normalize_data_go_kr_key", "KmaForecastClient", "OpenMeteoForecastClient"]
