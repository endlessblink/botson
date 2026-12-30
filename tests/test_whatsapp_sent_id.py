"""30.12.2026: the 17:00 post was reported as failed ("wa_id=None") although WAHA had sent it."""
import asyncio

import httpx
import pytest

from bot.utils import shared_events, whatsapp_sender

GROUP = "111@g.us"
# What NOWEB's sendText and sendImage return: WhatsApp's own message, without WAHA's "id".
NOWEB = {"key": {"remoteJid": GROUP, "fromMe": True, "id": "3EB0AA"}, "messageTimestamp": "1", "status": "PENDING"}


@pytest.fixture
def waha(monkeypatch):
    calls = []
    monkeypatch.setenv("WHATSAPP_WAHA_URL", "http://waha.test")
    monkeypatch.setenv("WHATSAPP_WAHA_API_KEY", "k")

    def answer(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json={"ack": 2}) if request.method == "GET" else httpx.Response(201, json=NOWEB)

    real = httpx.AsyncClient
    monkeypatch.setattr(whatsapp_sender.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(answer), **kw))
    return calls


def test_a_sent_text_has_an_id_and_its_delivery_is_confirmed(waha):
    async def go():
        msg_id = await whatsapp_sender.send_text(GROUP, "שלום")
        return msg_id, await whatsapp_sender.confirm_delivery(GROUP, msg_id, delay_s=0)

    assert asyncio.run(go()) == (f"true_{GROUP}_3EB0AA", 2)


def test_an_event_card_with_a_picture_goes_out_once(waha):
    sent = asyncio.run(shared_events.send_card_to_whatsapp(GROUP, "ערב סרט", "https://x.test/a.jpg"))
    assert sent == f"true_{GROUP}_3EB0AA"
    assert [path for _, path in waha] == ["/api/sendImage"]


@pytest.mark.parametrize("data,expected", [
    ({"id": "true_111@g.us_A_9@c.us"}, "true_111@g.us_A_9@c.us"),
    ({"id": {"_serialized": "true_111@g.us_A"}}, "true_111@g.us_A"),
    ({"key": {"remoteJid": "97250@s.whatsapp.net", "fromMe": True, "id": "B"}}, "true_97250@c.us_B"),
    ({"key": {"remoteJid": GROUP, "fromMe": True, "id": "C", "participant": "97250:7@s.whatsapp.net"}}, "true_111@g.us_C_97250@c.us"),
    ({"key": {"remoteJid": "5@lid", "fromMe": True, "id": "D"}}, "true_5@lid_D"),
    ({"key": {}}, None), ({}, None), ([], None), (None, None),
])
def test_sent_message_id(data, expected):
    assert whatsapp_sender.sent_message_id(data) == expected
