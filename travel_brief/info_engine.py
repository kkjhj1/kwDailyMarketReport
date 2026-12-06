"""Independent travel public-information engine.

This engine never calls the fare/FX ``watch_engine``.  It is intentionally small
and can be run from a cron tick with a dry-run sender.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, time, timedelta, timezone
import html
from typing import Any, Callable, Optional

from shared.weather_client import KmaForecastClient, OpenMeteoForecastClient, SharedWeatherSnapshot
from travel_brief.city_catalog import resolve_city_coords, resolve_mofa_scope
from travel_brief.public_data import IiacAirportClient, MofaAdvisoryClient, PublicDataResult

KST = timezone(timedelta(hours=9))


def _kst(value: Optional[datetime] = None) -> datetime:
    dt = value or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def _date(raw: Any) -> Optional[date]:
    try:
        return date.fromisoformat(str(raw)[:10])
    except (TypeError, ValueError):
        return None


class TravelInfoEngine:
    def __init__(
        self, db: Any, *, mofa_client: Optional[MofaAdvisoryClient] = None,
        iiac_client: Optional[IiacAirportClient] = None, kma_client: Optional[KmaForecastClient] = None,
        weather_client: Optional[OpenMeteoForecastClient] = None, sender: Optional[Callable[..., Any]] = None,
        now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc), lease_owner: str = "travel-info",
        dry_run: bool = False,
    ):
        self.db = db
        self.mofa = mofa_client or MofaAdvisoryClient()
        self.iiac = iiac_client or IiacAirportClient()
        self.kma = kma_client or KmaForecastClient()
        self.weather = weather_client or OpenMeteoForecastClient()
        self.sender, self.now_fn, self.lease_owner, self.dry_run = sender, now_fn, lease_owner, dry_run

    @staticmethod
    def _watch_active(watch: dict[str, Any]) -> bool:
        return bool(int(watch.get("is_active", 0) or 0)) and not bool(int(watch.get("is_paused", 0) or 0))

    def _watches(self) -> list[dict[str, Any]]:
        try:
            watches = self.db.list_travel_watches(active_only=True)
        except TypeError:
            watches = self.db.list_travel_watches()
        return [w for w in watches if self._watch_active(w)]

    @staticmethod
    def _scope(code: str) -> Optional[tuple[str, Optional[str]]]:
        return resolve_mofa_scope(code)

    @staticmethod
    def _mofa_text(level: Any) -> str:
        return {0: "특이사항 없음", 1: "여행유의", 2: "여행자제", 3: "출국권고", 4: "여행금지"}.get(level, "확인 필요")

    def _send(self, watch: dict[str, Any], key: str, kind: str, trip_date: str, text: str) -> bool:
        claim = self.db.claim_info_delivery(key, int(watch["watch_id"]), str(watch["chat_id"]), str(watch["dest_code"]), kind, trip_date, lease_owner=self.lease_owner, now=self.now_fn())
        if not claim.claimed:
            return False
        if self.dry_run or self.sender is None:
            self.db.mark_info_delivery_sent(key, claim.lease_token, None)
            return True
        try:
            result = self.sender(str(watch["chat_id"]), text)
            if isinstance(result, tuple):
                status, msg_id, err = (result + (None, None, None))[:3]
            elif isinstance(result, dict):
                status, msg_id, err = result.get("status", "UNKNOWN"), result.get("message_id"), result.get("error")
            else:
                status, msg_id, err = "SENT", result, None
        except Exception as exc:
            status, msg_id, err = "UNKNOWN", None, str(exc)
        status = str(status).upper()
        if status == "SENT":
            self.db.mark_info_delivery_sent(key, claim.lease_token, int(msg_id) if msg_id is not None else None)
            return True
        if status == "FAILED":
            self.db.mark_info_delivery_failed(key, claim.lease_token, str(err or "send failed"))
            return False
        self.db.mark_info_delivery_unknown(key, claim.lease_token, str(err or "ambiguous send"))
        return False

    def _fetch_and_store_mofa(self, scope: tuple[str, Optional[str]]) -> tuple[str, Optional[dict[str, Any]], PublicDataResult]:
        iso, hint = scope
        key = iso if not hint else f"{iso}:{hint}"
        old = self.db.get_info_snapshot("MOFA", key)
        new = self.mofa.fetch(iso, hint, old.get("etag") if old else None)
        if new.not_modified:
            touched = self.db.touch_info_snapshot_ttl("MOFA", key, fetched_at=new.observed_at)
            if touched:
                new = PublicDataResult(touched["status"], json_data(touched.get("payload_json")), new.observed_at, new.source, etag=touched.get("etag"), not_modified=True, normalized_level=touched.get("normalized_level"))
        else:
            self.db.upsert_info_snapshot("MOFA", key, new.status, new.observed_at, new.data, etag=new.etag, normalized_level=new.normalized_level, error_detail=new.error_detail)
        return key, old, new

    def _summaries(self, watches: list[dict[str, Any]], now: datetime, result: dict[str, int]) -> None:
        local = _kst(now)
        if not (time(7, 20) <= local.time().replace(tzinfo=None) < time(8, 5)):
            return
        today = local.date()
        for watch in watches:
            if str(watch.get("watch_mode", "")).upper() != "FIXED":
                continue
            dep = _date(watch.get("fixed_dep_date"))
            if dep is None or dep not in (today, today + timedelta(days=1)):
                continue
            if dep == today:
                created = _date(watch.get("created_at"))
                if created is not None and created < today - timedelta(days=1):
                    continue
            code = str(watch.get("dest_code", "")).upper()
            scope = self._scope(code)
            mofa_key = (scope[0] if not scope[1] else f"{scope[0]}:{scope[1]}") if scope else ""
            mofa = self.db.get_info_snapshot("MOFA", mofa_key) if mofa_key else None
            iiac_key = "D-1" if dep == today + timedelta(days=1) else "D-0"
            iiac = self.db.get_info_snapshot("IIAC", iiac_key)
            weather = self.db.get_info_snapshot("WEATHER", code)
            if not iiac:
                raw = self.iiac.fetch_passenger_forecast(1 if iiac_key == "D-1" else 0)
                iiac = self.db.upsert_info_snapshot("IIAC", iiac_key, raw.status, raw.observed_at, raw.data, etag=raw.etag, error_detail=raw.error_detail)
            if not weather:
                coords = resolve_city_coords(code)
                raw_w = self.weather.fetch(code, *coords) if coords else None
                if raw_w:
                    weather = self.db.upsert_info_snapshot("WEATHER", code, raw_w.status, raw_w.observed_at, {"condition_ko": raw_w.condition_ko, "advisory_ko": raw_w.advisory_ko, "daily_summary": raw_w.daily_summary, "is_severe": raw_w.is_severe}, normalized_level=None, error_detail=raw_w.advisory_ko if raw_w.status != "OK" else "")
            level = mofa.get("normalized_level") if mofa else None
            missing = any(not x or x.get("status") != "OK" for x in (mofa, iiac, weather))
            mofa_line = self._mofa_text(level) if level is not None and not missing else "확인 필요"
            weather_line = (json_data(weather.get("payload_json")).get("condition_ko") if weather else None) or "확인 필요"
            daily = json_data(weather.get("payload_json")).get("daily_summary") if weather else None
            iiac_line = "확인 필요" if not iiac or iiac.get("status") != "OK" else "승객예측 확인"
            text = f"🧳 <b>여행 정보 요약 · {html.escape(code)} · {dep.isoformat()}</b>\n✈️ 인천공항: {iiac_line}\n🛂 여행경보: {html.escape(mofa_line)}\n🌦️ 목적지 날씨: {html.escape(str(weather_line))}"
            if daily:
                text += f"\n📅 7일 예보: {html.escape(' · '.join(str(x) for x in list(daily)[:7]))}"
            key = f"travel-info:{watch['watch_id']}:SUMMARY:{dep.isoformat()}"
            if self._send(watch, key, "TRIP_SUMMARY", dep.isoformat(), text):
                result["sent"] += 1
                result["summary"] += 1

    def _severe_push(self, watches: list[dict[str, Any]], now: datetime, result: dict[str, int]) -> None:
        today = _kst(now).date()
        kma = self.kma.fetch("ICN")
        if kma.status == "OK":
            self.db.upsert_info_snapshot("WEATHER", "ICN", kma.status, kma.observed_at, {"advisory_ko": kma.advisory_ko, "is_severe": kma.is_severe, "severe_basis": kma.severe_basis}, error_detail=kma.advisory_ko if kma.is_severe else "")
        for watch in watches:
            if str(watch.get("watch_mode", "")).upper() != "FIXED":
                continue
            dep = _date(watch.get("fixed_dep_date"))
            if dep is None or not (today <= dep <= today + timedelta(days=3)):
                continue
            code = str(watch.get("dest_code", "")).upper()
            if kma.status == "OK" and kma.is_severe:
                severe = kma
            else:
                coords = resolve_city_coords(code)
                severe = self.weather.fetch(code, *coords) if coords else None
            if not severe or severe.status != "OK" or not severe.is_severe or severe.severe_basis not in ("OFFICIAL_KMA", "FORECAST_THRESHOLD"):
                continue
            basis = "기상청 공식 특보" if severe.severe_basis == "OFFICIAL_KMA" else "예보 기반 주의"
            key = f"travel-info:{watch['watch_id']}:SEVERE:{dep.isoformat()}"
            text = f"⚠️ <b>여행 날씨 주의</b>\n🌦️ {html.escape(code)} · {html.escape(basis)}\n{html.escape(severe.advisory_ko or '강수·악기상 가능성 확인 필요')}"
            if self._send(watch, key, "SEVERE_WEATHER", dep.isoformat(), text):
                result["sent"] += 1
                result["severe"] += 1

    def run_once(self) -> dict[str, int]:
        watches = self._watches()
        result = {"sent": 0, "mofa": 0, "severe": 0, "summary": 0}
        scopes = []
        for watch in watches:
            scope = self._scope(str(watch.get("dest_code", "")))
            if scope and scope not in scopes:
                scopes.append(scope)
        fetched: list[tuple[str, Optional[dict[str, Any]], PublicDataResult]] = []
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="TravelInfoMOFA") as pool:
            futures = [pool.submit(self._fetch_and_store_mofa, scope) for scope in scopes]
            fetched = [f.result() for f in as_completed(futures)]
        for key, old, new in fetched:
            if old and old.get("status") == "OK" and new.status == "OK" and old.get("normalized_level") is not None and new.normalized_level is not None and int(new.normalized_level) > int(old["normalized_level"]):
                for watch in watches:
                    scope = self._scope(str(watch.get("dest_code", "")))
                    wkey = f"{scope[0]}:{scope[1]}" if scope and scope[1] else scope[0] if scope else ""
                    if wkey == key and self._send(watch, f"travel-info:{watch['watch_id']}:MOFA:{new.normalized_level}", "MOFA_UPGRADE", "", f"⚠️ <b>여행 경보 상향</b>\n🛂 {html.escape(str(watch['dest_code']))} · {self._mofa_text(new.normalized_level)}"):
                        result["sent"] += 1
        self._summaries(watches, self.now_fn(), result)
        self._severe_push(watches, self.now_fn(), result)
        return result


def json_data(raw: Any) -> dict[str, Any]:
    try:
        import json
        value = json.loads(raw or "{}") if isinstance(raw, str) else raw
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


__all__ = ["TravelInfoEngine"]
