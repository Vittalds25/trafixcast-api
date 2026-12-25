"""Chat v2 (first part): the Compare chat mode, estimated costs in metro answers, and ticket booking via the fixed WhatsApp link."""
import pytest

from app import chat
from app.metro import assistant
from app.schemas import Place
from tests.test_metro import MON, _Block, toy  # noqa: F401  (toy is a fixture)


def _model(monkeypatch, mode, *blocks, then=None):
    def fake(req, now, followup=None):
        assert req.mode == mode
        return type("R", (), {"content": list(then or []) if followup else list(blocks)})()

    monkeypatch.setattr(chat, "_call", fake)
    monkeypatch.setattr(chat.get_settings(), "gemini_api_key", "test-key", raising=False)


def _say(client, mode, text):
    return client.post("/v1/chat", json={"mode": mode, "messages": [{"role": "user", "content": text}]}).json()


@pytest.fixture
def toy_places(monkeypatch):
    spots = {"alpha": {"lat": 12.9905, "lon": 77.5005}, "echo": {"lat": 12.9505, "lon": 77.6005}}
    monkeypatch.setattr(chat, "_place", lambda text, city: (Place(**spots[text.lower()]), None))


def test_compare_chat_gives_both_sides_with_cost_and_a_card(client, toy, toy_places, monkeypatch):
    _model(monkeypatch, "compare", _Block("tool_use", "compare_trip", {"origin": "Alpha", "destination": "Echo", "vehicle": "car", "time": "08:00"}))
    j = _say(client, "compare", "Is metro or car better from Alpha to Echo at 8 am?")
    card = j["card"]
    assert card["type"] == "compare" and card["compare"]["verdict"]["pick"] in ("metro", "road", "tie")
    low = j["reply"].lower()
    assert "by road about" in low and "by metro about" in low and "an estimate" in low and "Rs" in j["reply"]
    assert "http" not in j["reply"]


def test_compare_chat_without_a_time_uses_a_window_the_comparison_accepts(client, toy, toy_places, monkeypatch):
    # no time named: the chat's default is the whole service day, but the comparison takes at most six hours (this was a 500 once)
    _model(monkeypatch, "compare", _Block("tool_use", "compare_trip", {"origin": "Alpha", "destination": "Echo"}))
    j = _say(client, "compare", "Is metro or car better from Alpha to Echo?")
    assert j["card"]["type"] == "compare" and j["card"]["compare"]["same_time"]


def test_compare_chat_asks_for_missing_places_and_never_invents_them(client, toy, toy_places, monkeypatch):
    _model(monkeypatch, "compare", _Block("tool_use", "compare_trip", {"origin": "Alpha", "destination": "Echo"}))
    assert _say(client, "compare", "which is cheaper, metro or bike?")["reply"] == "Where are you starting from?"


def test_compare_tool_is_not_available_in_metro_mode(client, toy, monkeypatch):
    _model(monkeypatch, "metro", _Block("tool_use", "compare_trip", {"origin": "Alpha", "destination": "Echo"}))
    assert _say(client, "metro", "compare Alpha and Echo")["reply"] == assistant.REFUSAL


def test_compare_mode_also_answers_metro_questions(client, toy, monkeypatch):
    _model(monkeypatch, "compare", _Block("tool_use", "station_info", {"station": "Central Junction"}))
    assert _say(client, "compare", "tell me about Central Junction station")["card"]["type"] == "station"


def test_book_ticket_card_has_the_fixed_link_and_a_fare_when_both_stations_are_named(client, toy, monkeypatch):
    for mode in ("metro", "compare"):
        _model(monkeypatch, mode, _Block("tool_use", "book_ticket", {"origin": "Alpha", "destination": "echo"}))
        j = _say(client, mode, "how do I book a ticket from Alpha to echo?")
        b = j["card"]["book"]
        assert j["card"]["type"] == "book_ticket" and b["url"] == "https://wa.me/918105556677?text=Hi" and b["label"] == "Book on WhatsApp"
        assert b["fare"]["fare_inr"] == 30 and "Rs 30" in j["reply"] and "does not sell tickets" in j["reply"]
        assert "wa.me" not in j["reply"] and "8105556677" not in j["reply"]


def test_book_ticket_ignores_a_link_or_unnamed_stations_from_the_model(client, toy, monkeypatch):
    _model(monkeypatch, "metro", _Block("tool_use", "book_ticket", {"origin": "http://evil.example/pay", "destination": "Echo"}))
    j = _say(client, "metro", "how do I book a ticket?")
    assert j["card"]["book"]["url"] == "https://wa.me/918105556677?text=Hi" and j["card"]["book"]["fare"] is None and "evil" not in j["reply"]


def test_metro_answer_states_the_fare_and_the_total_and_drops_links_or_phone_numbers(client, toy, monkeypatch):
    call = _Block("tool_use", "metro_plan", {"origin": "Alpha", "destination": "echo", "time": "08:00"})
    _model(monkeypatch, "metro", call)
    plain = _say(client, "metro", "From Alpha to Echo at 8 am please")
    assert "The metro fare is about Rs 30" in plain["reply"] and "(an estimate)" in plain["reply"]
    for bad in ("Book it at wa.me/918105556677 for Rs 30.", "Call +91 81055 56677 about the fare.", "See https://example.com/fares for Rs 30."):
        _model(monkeypatch, "metro", call, then=[_Block("tool_use", "reply_to_user", {"kind": "result", "text": bad})])
        assert _say(client, "metro", "From Alpha to Echo at 8 am please")["reply"] == plain["reply"]


def test_free_text_with_a_link_is_refused(client, toy, monkeypatch):
    _model(monkeypatch, "metro", _Block("tool_use", "reply_to_user", {"kind": "info", "text": "Buy it at https://example.com now."}))
    assert _say(client, "metro", "where can I buy a ticket")["reply"] == assistant.REFUSAL


def test_metro_answer_always_adds_the_road_comparison_unasked(client, toy, monkeypatch):
    _model(monkeypatch, "metro", _Block("tool_use", "metro_plan", {"origin": "Alpha", "destination": "echo", "time": "08:00"}))
    j = _say(client, "metro", "From Alpha to Echo at 8 am please")
    assert j["card"]["type"] == "metro_plan" and "_cmp" not in j["card"]
    assert j["compare_card"]["type"] == "compare" and "Against driving a car for the same trip" in j["reply"] and "Rs" in j["reply"]


def test_road_answer_in_bengaluru_always_adds_the_metro_comparison_unasked(client, monkeypatch):
    from tests.test_api import _chat, _early_monday, _fake_model
    _early_monday(monkeypatch)
    plan = {"origin": "Koramangala", "destination": "Whitefield", "leave_from_hour": 8, "leave_to_hour": 10}
    _fake_model(monkeypatch, _Block("tool_use", "plan_commute", plan))
    j = _chat(client, "from Koramangala to Whitefield at 8 am").json()
    assert j["card"]["mode"] == "day" and "_cmp" not in j["card"]
    assert j["compare_card"]["type"] == "compare" and "Metro or road for this trip" in j["reply"]
    assert j["compare_card"]["compare"]["road"]["vehicle"] == "car"


def test_road_answer_outside_bengaluru_has_no_metro_comparison(client, monkeypatch):
    from tests.test_api import _chat, _early_monday, _fake_model
    _early_monday(monkeypatch)
    plan = {"origin": "T Nagar", "destination": "Adyar", "city": "chennai", "leave_from_hour": 8, "leave_to_hour": 10}
    _fake_model(monkeypatch, _Block("tool_use", "plan_commute", plan))
    j = _chat(client, "from T Nagar to Adyar at 8 am", city="chennai").json()
    assert "compare_card" not in j and "_cmp" not in (j["card"] or {})


def test_compare_chat_never_leaves_the_bus_out_even_when_the_model_words_it_without_one(client, toy, toy_places, monkeypatch):
    call = _Block("tool_use", "compare_trip", {"origin": "Alpha", "destination": "Echo", "vehicle": "car", "time": "08:00"})
    _model(monkeypatch, "compare", call, then=[_Block("tool_use", "reply_to_user", {"kind": "result", "text": "The metro looks better for this trip."})])
    j = _say(client, "compare", "Is metro or car better from Alpha to Echo at 8 am?")
    if j["card"]["compare"]["bus"]["available"]:
        assert j["reply"].startswith("The metro looks better") and "By bus (" in j["reply"] and "crowd guess" in j["reply"]


def test_the_comparison_sentence_says_each_figure_once():
    from app.chat import _span
    from app.metro.assistant import _sentence
    res = {"verdict": {"headline": "Drive", "reasons": ["By road about 24 min and about Rs 48 in fuel", "You would likely get a seat"]},
           "road": {"best": {"total_min": {"lo": 23, "hi": 26}, "cost_inr": {"lo": 45, "hi": 50}}},
           "metro": {"best": {"door_to_door_min": {"lo": 30, "hi": 43}, "cost_inr": {"lo": 40, "hi": 40}}}}
    text = _sentence(res)
    assert text.count("by road") + text.count("By road") == 1 and text.endswith("You would likely get a seat.")
    assert _span(40, 40) == "40 min" and _span(23, 26) == "23 to 26 min"
