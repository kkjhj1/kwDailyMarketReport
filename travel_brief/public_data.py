"""Read-only public travel data clients with honest UNKNOWN handling."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from typing import Any, Callable, Optional
from urllib.parse import urlencode
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from shared.weather_client import normalize_data_go_kr_key


@dataclass(frozen=True)
class PublicDataResult:
    status: str
    data: dict[str, Any]
    observed_at: str
    source: str
    etag: Optional[str] = None
    not_modified: bool = False
    normalized_level: Optional[int] = None
    error_detail: str = ""

    @property
    def payload_json(self) -> str:
        return json.dumps(self.data, ensure_ascii=False, sort_keys=True)

    @property
    def payload_hash(self) -> str:
        return hashlib.sha256(self.payload_json.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _unknown(source: str, detail: str, etag: Optional[str] = None) -> PublicDataResult:
    return PublicDataResult("UNKNOWN", {}, _now(), source, etag=etag, error_detail=detail)


def _json_body(response: Any) -> Any:
    raw = response.read()
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8-sig", errors="replace")
    return json.loads(raw)


def _items(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        return []
    root = data.get("response", data)
    body = root.get("body", root) if isinstance(root, dict) else {}
    item = body.get("items", {}).get("item", []) if isinstance(body, dict) else []
    if isinstance(item, dict):
        item = [item]
    return [x for x in item if isinstance(x, dict)]


def _alarm_level(raw: Any) -> Optional[int]:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value in (0, 1, 2, 3, 4) else None


class MofaAdvisoryClient:
    ENDPOINT = "https://apis.data.go.kr/1262000/TravelAlarmService2/getTravelAlarmList2"

    def __init__(self, service_key: Optional[str] = None, timeout: float = 2.5, opener: Callable[..., Any] = urlopen):
        self.service_key = normalize_data_go_kr_key(service_key or os.getenv("DATA_GO_KR_SERVICE_KEY", ""))
        self.timeout, self.opener = timeout, opener

    @staticmethod
    def _region_match(row: dict[str, Any], hint: str) -> bool:
        h = hint.strip().casefold()
        remark = str(row.get("remark", ""))
        values = " ".join(str(row.get(k, "")) for k in ("region_ty", "continent_nm", "country_nm", "remark", "country_eng_nm"))
        # MOFA often encodes US advisory as remark="하와이 제외한 지역" (meaning mainland/Guam/CNMI apply, Hawaii is excluded)
        excludes_hawaii = ("하와이" in remark and "제외" in remark) or ("except hawaii" in remark.casefold())
        if h in {"northern mariana", "northern mariana islands", "cnmi"}:
            return excludes_hawaii or any(token in values.casefold() for token in ("northern mariana", "cnmi", "사이판"))
        if h == "guam":
            return excludes_hawaii or "guam" in values.casefold() or "괌" in values
        if h == "hawaii":
            if excludes_hawaii:
                return False
            return "hawai" in values.casefold() or "하와이" in values
        if h == "mainland":
            return excludes_hawaii or h in values.casefold()
        return h in values.casefold()

    def fetch(self, iso2: str, region_hint: Optional[str] = None, etag: Optional[str] = None) -> PublicDataResult:
        source = f"MOFA:{iso2.upper()}:{region_hint or ''}"
        if not self.service_key:
            return _unknown(source, "missing service key", etag)
        params = {"serviceKey": self.service_key, "returnType": "JSON", "cond[country_iso_alp2::EQ]": iso2.upper(), "numOfRows": 50}
        req = Request(self.ENDPOINT + "?" + urlencode(params), headers={"Accept": "application/json"})
        if etag:
            req.add_header("If-None-Match", etag)
        try:
            with self.opener(req, timeout=self.timeout) as response:
                if getattr(response, "status", None) == 304:
                    return PublicDataResult("OK", {}, _now(), source, etag=etag, not_modified=True)
                new_etag = response.headers.get("ETag") if getattr(response, "headers", None) else etag
                data = _json_body(response)
            rows = _items(data)
            if region_hint:
                matches = [r for r in rows if self._region_match(r, region_hint)]
                if not matches:
                    return _unknown(source, f"no row for region {region_hint}", new_etag)
                rows = matches
            if not rows:
                return PublicDataResult("OK", {"level": 0, "row": {}}, _now(), source, etag=new_etag, normalized_level=0)
            row = rows[0]
            level = _alarm_level(row.get("alarm_lvl"))
            if level is None:
                return _unknown(source, "missing or malformed alarm_lvl", new_etag)
            return PublicDataResult("OK", {"level": level, "row": row}, _now(), source, etag=new_etag, normalized_level=level)
        except HTTPError as exc:
            if exc.code == 304:
                return PublicDataResult("OK", {}, _now(), source, etag=etag, not_modified=True)
            return _unknown(source, f"MOFA HTTP {exc.code}", etag)
        except Exception as exc:
            return _unknown(source, f"MOFA error: {exc}", etag)


class IiacAirportClient:
    FORECAST_ENDPOINT = "https://apis.data.go.kr/B551177/passgrAnncmt/getPassgrAnncmt"
    PARKING_ENDPOINT = "https://apis.data.go.kr/B551177/StatusOfParking/getStatusOfParking"

    def __init__(self, service_key: Optional[str] = None, timeout: float = 2.5, opener: Callable[..., Any] = urlopen):
        self.service_key = normalize_data_go_kr_key(service_key or os.getenv("DATA_GO_KR_SERVICE_KEY", ""))
        self.timeout, self.opener = timeout, opener

    def _get(self, endpoint: str, params: dict[str, Any], etag: Optional[str], source: str) -> PublicDataResult:
        if not self.service_key:
            return _unknown(source, "missing service key", etag)
        params = {"serviceKey": self.service_key, "type": "json", **params}
        req = Request(endpoint + "?" + urlencode(params), headers={"Accept": "application/json"})
        if etag:
            req.add_header("If-None-Match", etag)
        try:
            with self.opener(req, timeout=self.timeout) as response:
                if getattr(response, "status", None) == 304:
                    return PublicDataResult("OK", {}, _now(), source, etag=etag, not_modified=True)
                new_etag = response.headers.get("ETag") if getattr(response, "headers", None) else etag
                data = _json_body(response)
            rows = _items(data)
            if not rows:
                return _unknown(source, "empty or unentitled response", new_etag)
            return PublicDataResult("OK", {"items": rows, "raw": data}, _now(), source, etag=new_etag)
        except HTTPError as exc:
            if exc.code == 304:
                return PublicDataResult("OK", {}, _now(), source, etag=etag, not_modified=True)
            return _unknown(source, f"IIAC HTTP {exc.code}", etag)
        except Exception as exc:
            return _unknown(source, f"IIAC error: {exc}", etag)

    def fetch_passenger_forecast(self, selectdate: int = 0, etag: Optional[str] = None) -> PublicDataResult:
        day = 1 if int(selectdate) else 0
        return self._get(self.FORECAST_ENDPOINT, {"selectdate": day}, etag, f"IIAC:PASSENGER:{day}")

    def fetch_parking(self, etag: Optional[str] = None) -> PublicDataResult:
        return self._get(self.PARKING_ENDPOINT, {"schAirportCode": "ICN"}, etag, "IIAC:PARKING:ICN")

    def fetch(self, selectdate: int = 0, etag: Optional[str] = None) -> PublicDataResult:
        """Compatibility alias for the passenger forecast call."""
        return self.fetch_passenger_forecast(selectdate, etag)

    fetch_passenger = fetch_passenger_forecast
    fetch_parking_status = fetch_parking


__all__ = ["PublicDataResult", "MofaAdvisoryClient", "IiacAirportClient"]
