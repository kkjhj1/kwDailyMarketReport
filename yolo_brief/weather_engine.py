"""Weather Hard Gate & KST Season/Week Engine for YOLO Bot.
Enforces [INV-02]:
- Never treat missing/failed weather data as CLEAR (fail-safe to UNKNOWN / severe).
- Evaluates precipitation, snow, extreme heat/cold, dust, fog, and weather advisories.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Optional

from yolo_brief.models import (
    KST,
    ActivityMode,
    Season,
    WeatherClass,
    WeatherSnapshot,
    YoloCuration,
)


def get_kst_today(ref_date: Optional[date] = None) -> date:
    if ref_date is not None:
        return ref_date
    return datetime.now(KST).date()


def get_kst_season(ref_date: Optional[date] = None) -> Season:
    d = get_kst_today(ref_date)
    return Season.from_month(d.month)


def get_iso_week_key(ref_date: Optional[date] = None) -> str:
    """Returns ISO week key in KST, e.g., '2026-W45'."""
    d = get_kst_today(ref_date)
    iso_year, iso_week, _ = d.isocalendar()
    return f"{iso_year:04d}-W{iso_week:02d}"


def evaluate_weather_gate(
    snapshot: Optional[WeatherSnapshot],
) -> tuple[bool, WeatherClass, str]:
    """Evaluates whether the current weather triggers the Severe Weather Hard Gate.

    Returns:
        (is_severe_weather, effective_weather_class, human_readable_reason_ko)
    """
    if snapshot is None or snapshot.weather_class == WeatherClass.UNKNOWN:
        return (
            True,
            WeatherClass.UNKNOWN,
            "기상 정보 미확인 (안전 실내 모드)",
        )

    if snapshot.has_advisory:
        eff = (
            snapshot.weather_class
            if snapshot.weather_class not in (WeatherClass.CLEAR, WeatherClass.ALL)
            else WeatherClass.RAIN
        )
        return True, eff, "기상특보 발령"

    if snapshot.snow_mm > 0 or snapshot.weather_class == WeatherClass.SNOW:
        snow_txt = f" ({snapshot.snow_mm:.1f}mm)" if snapshot.snow_mm > 0 else ""
        return True, WeatherClass.SNOW, f"강설 예보{snow_txt}"

    if (
        snapshot.pop_percent >= 60 and snapshot.precip_mm >= 1.0
    ) or snapshot.weather_class == WeatherClass.RAIN:
        pop_txt = f" (강수확률 {snapshot.pop_percent}%)" if snapshot.pop_percent > 0 else ""
        return True, WeatherClass.RAIN, f"우천 예보{pop_txt}"

    # [DATA-01] `feels_like_c is None` = 미확인: 0.0°C/20.0°C 로 대체하지 않는다.
    feels = snapshot.feels_like_c
    feels_txt = f" (체감 {feels:.0f}°C)" if feels is not None else ""

    if (feels is not None and feels >= 33.0) or snapshot.weather_class == WeatherClass.HEAT:
        return True, WeatherClass.HEAT, f"폭염 주의{feels_txt}"

    if (feels is not None and feels <= -10.0) or snapshot.weather_class == WeatherClass.COLD:
        return True, WeatherClass.COLD, f"한파 주의{feels_txt}"

    if (
        str(snapshot.pm_grade).upper() in ("BAD", "VERY_BAD")
        or snapshot.weather_class == WeatherClass.DUST
    ):
        return True, WeatherClass.DUST, "미세먼지 나쁨"

    if snapshot.weather_class == WeatherClass.FOG:
        return True, WeatherClass.FOG, "짙은 안개 주의"

    return False, WeatherClass.CLEAR, "맑음·활동 양호"


def get_temp_advice_ko(feels_like_c: Optional[float]) -> str:
    """Short Korean outfit/activity advice for a feels-like temperature ("" when unknown)."""
    if feels_like_c is None:
        return ""
    t = float(feels_like_c)
    if t <= 0.0:
        return "방한 필수 · 실내 위주"
    if t <= 10.0:
        return "겉옷 챙기기"
    if t <= 25.0:
        return "야외 활동 쾌적"
    if t < 27.0:
        return "가벼운 옷차림 · 수분 챙기기"
    return "수분 보충 · 실내/야간 위주"


TEMP_BONUS_MAX = 6.0


def temperature_bonus(curation: YoloCuration, feels_like_c: Optional[float]) -> float:
    """Bounded (0..+6) feels-like temperature ranking bonus. `None` (unknown) => 0.0.

    - <= 2.0°C: INDOOR (warmth) items
    - >= 27.0°C: INDOOR items (heat avoidance)
    - 10.0..24.0°C: OUTDOOR items (comfortable outdoor weather)
    """
    if feels_like_c is None:
        return 0.0
    t = float(feels_like_c)
    if t <= 2.0 or t >= 27.0:
        return TEMP_BONUS_MAX if curation.activity_mode == ActivityMode.INDOOR else 0.0
    if 10.0 <= t <= 24.0:
        return TEMP_BONUS_MAX if curation.activity_mode == ActivityMode.OUTDOOR else 0.0
    return 0.0


LIVE_WEATHER_TIMEOUT_SEC = 3.0
_LIVE_CLIENT = None


def fetch_live_weather_snapshot(
    area_code: str = "1100000000",
    client: Optional[object] = None,
) -> WeatherSnapshot:
    """Live Open-Meteo snapshot for previews/reports with a short timeout.

    [INV-02] Any failure degrades to `UNKNOWN` (never a fabricated CLEAR/20.0°C).
    `client` may be any object with `get_weather(area_code)` (e.g. `StaticWeatherClient`).
    """
    global _LIVE_CLIENT
    try:
        if client is None:
            if _LIVE_CLIENT is None:
                from yolo_brief.weather_client import OpenMeteoWeatherClient

                _LIVE_CLIENT = OpenMeteoWeatherClient(timeout=LIVE_WEATHER_TIMEOUT_SEC)
            client = _LIVE_CLIENT
        snap = client.get_weather(area_code)  # type: ignore[attr-defined]
        if isinstance(snap, WeatherSnapshot):
            return snap
    except Exception:  # noqa: BLE001 - fail-safe to UNKNOWN
        pass
    return WeatherSnapshot(area_code=str(area_code), weather_class=WeatherClass.UNKNOWN, pm_grade="UNKNOWN")
