from datetime import datetime, timezone
import json

from shared.weather_client import OpenMeteoForecastClient, SharedWeatherSnapshot, normalize_data_go_kr_key


def test_data_go_key_is_decoded_once():
    assert normalize_data_go_kr_key("  abc%2Bdef%2F  ") == "abc+def/"


def test_open_meteo_severe_is_forecast_basis_and_cached():
    class Resp:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self):
            return json.dumps({"daily": {"time": ["2026-12-06"], "weather_code": [95], "temperature_2m_max": [10], "temperature_2m_min": [1], "precipitation_probability_max": [80]}}).encode()

    calls = []
    def opener(req, timeout):
        calls.append(req.full_url)
        return Resp()

    client = OpenMeteoForecastClient(opener=opener)
    first = client.fetch("FUK", 33.5, 130.4)
    second = client.fetch("FUK", 33.5, 130.4)
    assert first == second
    assert first.status == "OK" and first.is_severe and first.severe_basis == "FORECAST_THRESHOLD"
    assert len(calls) == 1


def test_kma_reads_env_key_and_ignores_lifted_warnings(monkeypatch):
    import json
    from shared.weather_client import KmaForecastClient
    monkeypatch.setenv("DATA_GO_KR_SERVICE_KEY", "env-key-123")
    seen_urls = []

    class _Resp:
        def __init__(self, body):
            self._b = json.dumps(body).encode("utf-8")
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return self._b

    def fake_open(req, timeout=2.5):
        seen_urls.append(req.full_url)
        if "getVilageFcst" in req.full_url:
            return _Resp({"response": {"body": {"items": {"item": [{"category": "TMP", "fcstValue": "12"}, {"category": "SKY", "fcstValue": "1"}]}}}})
        return _Resp({"response": {"body": {"items": {"item": [{"title": "[특보] 풍랑주의보 해제 (*)"}]}}}})

    snap = KmaForecastClient(opener=fake_open).fetch("ICN")
    assert snap.status == "OK" and snap.temp_c == 12.0 and snap.is_severe is False
    assert "env-key-123" in seen_urls[0]
