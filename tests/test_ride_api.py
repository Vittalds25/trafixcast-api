"""Locked-phone ride alerts: only real push services, our own words, cancellable, and nothing when it is not set up."""
import pytest

from app import ride_api
from app.config import get_settings

SUB = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": {"p256dh": "p" * 40, "auth": "a" * 16}}
ALERT = {"station_id": "cubbon-park", "line": "purple", "kind": "stop", "in_seconds": 3600}


@pytest.fixture
def configured(monkeypatch):
    for k, v in {"vapid_public_key": "pub", "vapid_private_key": "priv", "qstash_token": "", "app_env": "development", "ride_push_secret": "s3"}.items():
        monkeypatch.setattr(get_settings(), k, v)


def test_off_until_the_keys_are_set(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "vapid_public_key", "")
    assert client.get("/v1/ride/push-key").json() == {"key": None}
    assert client.post("/v1/ride/alerts", json={"subscription": SUB, "alerts": [ALERT]}).status_code == 503


def test_schedules_with_our_words_and_cancels(client, configured):
    ids = client.post("/v1/ride/alerts", json={"subscription": SUB, "alerts": [ALERT]}).json()["ids"]
    assert ids[0] in ride_api._timers
    assert client.post("/v1/ride/cancel", json={"ids": ids}).json() == {"ok": True} and not ride_api._timers
    text = ride_api.message(ride_api.get_net(), ride_api.Alert(**ALERT))
    assert text["title"] == "Next stop Cubbon Park" and "on the right" in text["body"]


@pytest.mark.parametrize("endpoint", ["http://fcm.googleapis.com/x", "https://evil.example/x", "https://127.0.0.1/x", "https://fcm.googleapis.com.evil.example/x"])
def test_only_browser_push_services(client, configured, endpoint):
    r = client.post("/v1/ride/alerts", json={"subscription": {**SUB, "endpoint": endpoint}, "alerts": [ALERT]})
    assert r.status_code == 422 and not ride_api._timers


def test_send_needs_the_scheduler_secret(client, configured, monkeypatch):
    sent = []
    monkeypatch.setattr(ride_api, "deliver", sent.append)
    body = {"subscription": SUB, "title": "t", "body": "b"}
    assert client.post("/v1/ride/send", json=body).status_code == 403 and not sent
    assert client.post("/v1/ride/send", json=body, headers={"X-Ride-Secret": "s3"}).status_code == 200 and len(sent) == 1


def test_bus_alerts_name_the_stop_from_the_bus_data(monkeypatch):
    monkeypatch.setattr(ride_api, "get_bus", lambda: type("B", (), {"stops": [["Hebbal", 13.0, 77.6]]}))
    ok = ride_api.Alert(station_id="0", line="bus", kind="change", in_seconds=60)
    assert ride_api.message(None, ok) == {"title": "Next stop Hebbal", "body": "Get ready to change buses. Timed from the timetable."}
    for bad in ("1", "-1", "x"):
        with pytest.raises(ride_api.HTTPException):
            ride_api.message(None, ride_api.Alert(station_id=bad, line="bus", kind="stop", in_seconds=60))
