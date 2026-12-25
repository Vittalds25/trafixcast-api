"""Ride alerts for a locked phone: the browser hands us its push address and how long until each change or destination; we send a
web push when that time comes. Timed from the timetable, never from the rider's position, and nothing is stored in a database.

Who waits: Upstash QStash in production (a serverless host cannot), an in-process timer in development."""
import json
import threading
import uuid
from typing import Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from app.bus.data import get_bus
from app.config import get_settings
from app.limits import limiter
from app.metro.data import get_net

router = APIRouter(prefix="/v1/ride")
# only the browsers' own push services: the address comes from the visitor, so anything else could make us call any server
PUSH_HOSTS = ("fcm.googleapis.com", "push.services.mozilla.com", "web.push.apple.com", "notify.windows.com")
_timers: dict[str, threading.Timer] = {}


def _ready() -> bool:
    s = get_settings()
    if not (s.vapid_public_key and s.vapid_private_key):
        return False
    return s.app_env != "production" or bool(s.qstash_token and s.public_api_url and s.ride_push_secret)


class Keys(BaseModel):
    p256dh: str = Field(min_length=20, max_length=200)
    auth: str = Field(min_length=8, max_length=100)


class Subscription(BaseModel):
    endpoint: str = Field(max_length=1000)
    keys: Keys

    @field_validator("endpoint")
    @classmethod
    def _known_service(cls, v: str) -> str:
        u = urlsplit(v)
        host = u.hostname or ""
        if u.scheme != "https" or not any(host == h or host.endswith("." + h) for h in PUSH_HOSTS):
            raise ValueError("Not a browser push address.")
        return v


class Alert(BaseModel):
    station_id: str = Field(max_length=80)
    line: str = Field(max_length=20)
    kind: Literal["change", "stop"]
    in_seconds: int = Field(ge=1, le=4 * 3600)


class Schedule(BaseModel):
    subscription: Subscription
    alerts: list[Alert] = Field(min_length=1, max_length=6)


class Cancel(BaseModel):
    ids: list[str] = Field(max_length=6)


class Push(BaseModel):
    subscription: Subscription
    title: str = Field(max_length=100)
    body: str = Field(max_length=200)


def message(net, a: Alert) -> dict:
    """The words of an alert, from our own station and stop data (the visitor never supplies text)."""
    if a.line == "bus":  # station_id is then the stop's number in the bus data
        stops = get_bus().stops
        if not (a.station_id.isdecimal() and int(a.station_id) < len(stops)):
            raise HTTPException(422, "We do not know that stop.")
        return {"title": f"Next stop {stops[int(a.station_id)][0]}",
                "body": ("Get ready to change buses." if a.kind == "change" else "Get ready, this is your stop.") + " Timed from the timetable."}
    if a.station_id not in net.stations or a.line not in net.lines:
        raise HTTPException(422, "We do not know that station.")
    side = net.door_side(a.line, a.station_id)
    return {"title": f"Next stop {net.display(a.station_id)}",
            "body": ("Get ready to change trains." if a.kind == "change" else "Get ready, this is your stop.")
                    + (f" Doors usually open on the {side}." if side else "") + " Timed from the timetable."}


def deliver(push: dict) -> None:
    from pywebpush import webpush  # imported here so the rest of the site runs without it
    s = get_settings()
    webpush(subscription_info=push["subscription"], data=json.dumps({"title": push["title"], "body": push["body"]}),
            vapid_private_key=s.vapid_private_key, vapid_claims={"sub": s.vapid_contact}, ttl=120, timeout=10)


def _schedule(push: dict, delay: int) -> str:
    s = get_settings()
    if not s.qstash_token:  # development
        key = uuid.uuid4().hex

        def fire():
            _timers.pop(key, None)
            deliver(push)

        _timers[key] = t = threading.Timer(delay, fire)
        t.daemon = True
        t.start()
        return key
    r = httpx.post(f"{s.qstash_url}/v2/publish/{s.public_api_url.rstrip('/')}/v1/ride/send", json=push, timeout=10.0, headers={
        "Authorization": f"Bearer {s.qstash_token}", "Upstash-Delay": f"{delay}s", "Upstash-Retries": "0",
        "Upstash-Forward-X-Ride-Secret": s.ride_push_secret})
    r.raise_for_status()
    return r.json()["messageId"]


@router.get("/push-key")
def push_key():
    return {"key": get_settings().vapid_public_key if _ready() else None}


@router.post("/alerts")
@limiter.limit("10/minute;80/hour")
def schedule(request: Request, body: Schedule):
    if not _ready():
        raise HTTPException(503, "Locked-phone alerts are not set up.")
    net = get_net()
    sub = body.subscription.model_dump()
    pushes = [({"subscription": sub, **message(net, a)}, a.in_seconds) for a in body.alerts]  # all checked before any is scheduled
    try:
        return {"ids": [_schedule(p, d) for p, d in pushes]}
    except (httpx.HTTPError, KeyError, ValueError):
        raise HTTPException(503, "Could not set the alerts. Keep the ride view open instead.") from None


@router.post("/cancel")
@limiter.limit("10/minute;80/hour")
def cancel(request: Request, body: Cancel):
    s = get_settings()
    for key in body.ids:
        if t := _timers.pop(key, None):
            t.cancel()
        elif s.qstash_token and key.replace("_", "").isalnum():
            try:
                httpx.delete(f"{s.qstash_url}/v2/messages/{key}", headers={"Authorization": f"Bearer {s.qstash_token}"}, timeout=5.0)
            except httpx.HTTPError:
                pass  # an alert that cannot be cancelled just arrives early or late
    return {"ok": True}


@router.post("/send")
def send(body: Push, x_ride_secret: str = Header("")):
    """Called by the scheduler only."""
    secret = get_settings().ride_push_secret
    if not secret or x_ride_secret != secret:
        raise HTTPException(403, "Not allowed.")
    deliver(body.model_dump())
    return {"ok": True}
