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
