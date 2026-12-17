"""Tests du bot, sans réseau : OKX est remplacé par un faux client qui enregistre les appels.

Lancer : python -m pytest
"""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import sys
from decimal import Decimal as Dec

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bot  # noqa: E402


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def instrument(monkeypatch):
    """Contrat de test : pas de prix 0,001, lots de 1, 1 contrat = 1 INJ ; risque 1 %, levier 1."""
    monkeypatch.setitem(bot.INST, "id", "INJ-USDC-XPERP")
    monkeypatch.setitem(bot.INST, "tick", Dec("0.001"))
    monkeypatch.setitem(bot.INST, "lot", Dec("1"))
    monkeypatch.setitem(bot.INST, "min", Dec("1"))
    monkeypatch.setitem(bot.INST, "ctval", Dec("1"))
    monkeypatch.setattr(bot, "RISK_PCT", Dec("0.01"))
    monkeypatch.setattr(bot, "LEVERAGE", Dec("1"))
    monkeypatch.setattr(bot, "DEFAULT_STOP_PCT", Dec("0.015"))
    monkeypatch.setattr(bot, "FEE_RATE", Dec("0.0005"))
    monkeypatch.setattr(bot.asyncio, "sleep", _no_sleep)
    bot.STATE["had_position"] = False


async def _no_sleep(_):
    return None


class FakeOKX:
    """Imite les méthodes de bot.OKX utilisées par la logique de trading."""

    def __init__(self, last="10", equity="1000", avail="1000", position=None, algos=None):
        self.calls = []
        self.last = Dec(last)
        self.eq, self.avail = Dec(equity), Dec(avail)
        self.position = position
        self.algos = list(algos or [])
        self.fail = set()          # noms de méthodes qui lèvent une erreur OKX

    def _call(self, name, *args):
        self.calls.append((name, *args))
        if name in self.fail:
            raise bot.OKXError(f"refus simulé : {name}")

    async def last_price(self):
        return self.last

    async def balance(self):
        return self.eq, self.avail

    async def get_position(self):
        return self.position

    async def pending_tpsl(self):
        return self.algos

    async def last_realized_pnl(self):
        return Dec("12.5")

    async def market_order(self, side, sz):
        self._call("market_order", side, sz)
        self.position = {"pos": str(sz if side == "buy" else -sz), "avgPx": str(self.last), "posSide": "net"}

    async def place_tpsl(self, direction, sl, tp):
        self._call("place_tpsl", direction, sl, tp)
        self.algos = [{"algoId": "a1", "slTriggerPx": str(sl) if sl else "", "tpTriggerPx": str(tp) if tp else ""}]

    async def amend_tpsl(self, algo_id, sl, tp, delete_tp):
        self._call("amend_tpsl", algo_id, sl, tp, delete_tp)
        self.algos = [{"algoId": algo_id, "slTriggerPx": str(sl) if sl else "", "tpTriggerPx": str(tp) if tp else ""}]

    async def cancel_algos(self, algos):
        self._call("cancel_algos", [a["algoId"] for a in algos])
        self.algos = []

    async def close_position(self):
        self._call("close_position")
        self.position = None

    def names(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def fake(monkeypatch):
    f = FakeOKX()
    monkeypatch.setattr(bot, "okx", f, raising=False)
    return f


# ---------------------------------------------------------------------------- nombres
def test_q_step_rounds_to_the_tick():
    assert bot.q_step(Dec("7.12345"), Dec("0.001")) == Dec("7.123")
    assert bot.q_step(Dec("66.9"), Dec("1"), bot.ROUND_DOWN) == Dec("66")   # une taille s'arrondit vers le bas


@pytest.mark.parametrize("text,value", [("7,10", Dec("7.10")), ("7.1", Dec("7.1")), ("12", Dec("12"))])
def test_parse_price_accepts_comma_and_dot(text, value):
    assert bot.parse_price(text) == value


@pytest.mark.parametrize("text", ["abc", "-3", "0", "7,1,0"])
def test_parse_price_refuses_invalid_values(text):
    with pytest.raises(bot.TradeError):
        bot.parse_price(text)


def test_french_formatting():
    assert bot.fmt(Dec("7.100")) == "7,1"
    assert bot.money(Dec("1234.5")) == "1 234,50"


@pytest.mark.parametrize("direction,sl,tp", [("long", "10.5", None), ("long", None, "9.5"),
                                             ("short", "9.5", None), ("short", None, "10.5")])
def test_stop_and_target_must_be_on_the_right_side(direction, sl, tp):
    with pytest.raises(bot.TradeError):
        bot.check_levels(direction, Dec("10"), sl and Dec(sl), tp and Dec(tp))


def test_valid_levels_pass():
    bot.check_levels("long", Dec("10"), Dec("9.8"), Dec("11"))
    bot.check_levels("short", Dec("10"), Dec("10.2"), Dec("9"))


# ---------------------------------------------------------------------------- client OKX : signature et erreurs
def okx_client(monkeypatch, handler):
    monkeypatch.setattr(bot, "OKX_API_KEY", "cle")
    monkeypatch.setattr(bot, "OKX_API_SECRET", "secret-de-test")
    monkeypatch.setattr(bot, "OKX_PASSPHRASE", "phrase")
    c = bot.OKX()
    c.http = httpx.AsyncClient(base_url="https://okx.test", transport=httpx.MockTransport(handler))
    return c


def test_requests_are_signed_with_hmac_sha256(monkeypatch):
    seen = {}

    def handler(request):
        seen["request"] = request
        return httpx.Response(200, json={"code": "0", "data": [{"ok": 1}]})

    c = okx_client(monkeypatch, handler)
    body = {"instId": "INJ-USDC-XPERP", "sz": "3"}
    assert run(c.request("POST", "/api/v5/trade/order", body=body)) == [{"ok": 1}]
    r = seen["request"]
    ts = r.headers["OK-ACCESS-TIMESTAMP"]
    expected = base64.b64encode(hmac.new(b"secret-de-test", (ts + "POST/api/v5/trade/order" + json.dumps(body)).encode(),
                                         hashlib.sha256).digest()).decode()
    assert r.headers["OK-ACCESS-SIGN"] == expected
    assert r.headers["OK-ACCESS-KEY"] == "cle" and r.headers["OK-ACCESS-PASSPHRASE"] == "phrase"
    assert r.content.decode() == json.dumps(body)   # le corps envoyé est exactement celui qui a été signé


def test_query_string_is_part_of_the_signed_path(monkeypatch):
    seen = {}

    def handler(request):
        seen["request"] = request
        return httpx.Response(200, json={"code": "0", "data": []})

    c = okx_client(monkeypatch, handler)
    run(c.request("GET", "/api/v5/account/balance", {"ccy": "USDC", "vide": None}))
    r = seen["request"]
    ts = r.headers["OK-ACCESS-TIMESTAMP"]
    expected = base64.b64encode(hmac.new(b"secret-de-test", (ts + "GET/api/v5/account/balance?ccy=USDC").encode(),
                                         hashlib.sha256).digest()).decode()
    assert r.headers["OK-ACCESS-SIGN"] == expected


def test_demo_mode_adds_the_simulated_trading_header(monkeypatch):
    monkeypatch.setattr(bot, "DEMO", True)
    assert bot.OKX()._headers("GET", "/x", "")["x-simulated-trading"] == "1"
    monkeypatch.setattr(bot, "DEMO", False)
    assert "x-simulated-trading" not in bot.OKX()._headers("GET", "/x", "")


def test_okx_error_code_becomes_a_readable_error(monkeypatch):
    c = okx_client(monkeypatch, lambda r: httpx.Response(200, json={
        "code": "1", "msg": "Operation failed", "data": [{"sMsg": "Insufficient margin"}]}))
    with pytest.raises(bot.OKXError, match="Insufficient margin"):
        run(c.request("POST", "/api/v5/trade/order", body={}))


def test_unreadable_response(monkeypatch):
    c = okx_client(monkeypatch, lambda r: httpx.Response(502, text="<html>Bad gateway</html>"))
    with pytest.raises(bot.OKXError, match="HTTP 502"):
        run(c.request("GET", "/api/v5/market/ticker"))


# ---------------------------------------------------------------------------- ouverture de position
def test_position_size_risks_one_percent_of_the_bankroll(fake):
    # 1 000 USDC, risque 1 % = 10 ; entrée 10, stop 9,85 → 0,15 par INJ → 66,7 → 66 contrats (arrondi vers le bas)
    msg = run(bot.open_position("long", Dec("9.85"), None))
    assert ("market_order", "buy", Dec("66")) in fake.calls
    assert ("place_tpsl", "long", Dec("9.850"), None) in fake.calls
    assert "LONG ouvert" in msg and "Taille réduite" not in msg


def test_default_stop_is_applied_when_none_is_given(fake):
    run(bot.open_position("short", None, None))
    assert ("place_tpsl", "short", Dec("10.150"), None) in fake.calls   # 10 + 1,5 %


def test_size_is_capped_by_available_margin(fake):
    fake.avail = Dec("200")          # 200 × levier 1 × 95 % / 10 = 19 contrats au maximum
    msg = run(bot.open_position("long", Dec("9.85"), None))
    assert ("market_order", "buy", Dec("19")) in fake.calls
    assert "Taille réduite" in msg


def test_too_small_size_sends_no_order(fake):
    fake.eq = Dec("1")
    with pytest.raises(bot.TradeError, match="trop petite"):
        run(bot.open_position("long", Dec("9.85"), None))
    assert "market_order" not in fake.names()


def test_refuses_a_second_position(fake):
    fake.position = {"pos": "5", "avgPx": "10"}
    with pytest.raises(bot.TradeError, match="déjà ouverte"):
        run(bot.open_position("long", None, None))
    assert fake.calls == []


def test_wrong_side_stop_sends_no_order(fake):
    with pytest.raises(bot.TradeError):
        run(bot.open_position("long", Dec("10.5"), None))
    assert fake.calls == []


def test_position_is_closed_if_the_stop_cannot_be_placed(fake):
    fake.fail.add("place_tpsl")
    with pytest.raises(bot.TradeError, match="FERMÉE par sécurité"):
        run(bot.open_position("long", Dec("9.85"), None))
    assert fake.names() == ["market_order", "place_tpsl", "close_position"]


def test_loud_alert_if_neither_stop_nor_close_work(fake):
    fake.fail |= {"place_tpsl", "close_position"}
    with pytest.raises(bot.TradeError, match="OUVERTE SANS STOP"):
        run(bot.open_position("long", Dec("9.85"), None))


# ---------------------------------------------------------------------------- stop et objectif
def test_existing_stop_is_amended_in_place(fake):
    fake.algos = [{"algoId": "a1", "slTriggerPx": "9.5", "tpTriggerPx": ""}]
    run(bot.update_tpsl("long", Dec("9.7"), None))
    assert fake.names() == ["amend_tpsl"]


def test_refused_amendment_never_removes_the_existing_stop(fake):
    fake.algos = [{"algoId": "a1", "slTriggerPx": "9.5", "tpTriggerPx": ""}]
    fake.fail.add("amend_tpsl")
    with pytest.raises(bot.TradeError, match="TOUJOURS ACTIF"):
        run(bot.update_tpsl("long", Dec("9.7"), None))
    assert "cancel_algos" not in fake.names()


def test_without_stop_the_order_can_be_replaced(fake):
    fake.algos = [{"algoId": "a1", "slTriggerPx": "", "tpTriggerPx": "11"},
                  {"algoId": "a2", "slTriggerPx": "", "tpTriggerPx": "12"}]
    run(bot.update_tpsl("long", Dec("9.7"), Dec("11")))
    assert fake.names() == ["cancel_algos", "place_tpsl"]


# ---------------------------------------------------------------------------- commandes Telegram
class FakeMessage:
    def __init__(self):
        self.replies = []

    async def reply_text(self, text):
        self.replies.append(text)


class FakeUpdate:
    def __init__(self, user_id):
        self.effective_user = type("U", (), {"id": user_id})()
        self.message = FakeMessage()


def command(fn, args=(), user_id=42):
    update = FakeUpdate(user_id)
    run(fn(update, type("C", (), {"args": list(args)})()))
    return update.message.replies


@pytest.fixture
def owner(monkeypatch):
    monkeypatch.setattr(bot, "ALLOWED_USER_ID", 42)


def test_other_users_are_ignored(fake, owner):
    assert command(bot.cmd_achat, user_id=666) == []
    assert fake.calls == []


def test_errors_are_answered_not_raised(fake, owner):
    (reply,) = command(bot.cmd_achat, ["abc"])
    assert reply.startswith("❌") and "Prix invalide" in reply
    assert fake.calls == []


def test_close_happens_before_the_stop_is_removed(fake, owner):
    fake.position = {"pos": "5", "avgPx": "10"}
    fake.algos = [{"algoId": "a1", "slTriggerPx": "9.5", "tpTriggerPx": ""}]
    (reply,) = command(bot.cmd_fermer)
    assert fake.names() == ["close_position", "cancel_algos"]
    assert "Position fermée" in reply and "12,50" in reply


def test_failed_close_keeps_the_stop(fake, owner):
    fake.position = {"pos": "5", "avgPx": "10"}
    fake.algos = [{"algoId": "a1", "slTriggerPx": "9.5", "tpTriggerPx": ""}]
    fake.fail.add("close_position")
    (reply,) = command(bot.cmd_fermer)
    assert reply.startswith("❌")
    assert "cancel_algos" not in fake.names()


def test_break_even_stop_covers_fees(fake, owner):
    fake.position = {"pos": "5", "avgPx": "10", "posSide": "net"}
    fake.last = Dec("10.5")
    fake.algos = [{"algoId": "a1", "slTriggerPx": "9.5", "tpTriggerPx": ""}]
    (reply,) = command(bot.cmd_sl, ["be"])
    assert ("amend_tpsl", "a1", Dec("10.010"), None, False) in fake.calls   # 10 × (1 + 2 × 0,05 %)
    assert "break-even" in reply


def test_monitor_warns_when_the_position_has_no_stop(fake, owner):
    fake.position = {"pos": "5", "avgPx": "10"}
    sent = []

    class Bot:
        async def send_message(self, chat_id, text):
            sent.append((chat_id, text))

    bot.STATE["last_nostop_alert"] = -1e9
    run(bot.monitor(type("C", (), {"bot": Bot()})()))
    assert sent and sent[0][0] == 42 and "AUCUN STOP" in sent[0][1]
