"""The publishing page: every item carries one state line in words and its own actions."""

import unittest
from datetime import date

from bot.utils import publishing_view as pv
from bot.utils.question_bank import SOURCE

COPY = {
    "day_names": ["א", "ב", "ג", "ד", "ה", "ו", "ש"], "page_today": "היום", "page_tomorrow": "מחר",
    "page_where_main": "הקבוצה", "page_where_test": "בדיקה", "page_where_whatsapp": "וואטסאפ",
    "page_state_waiting": "מחכה", "page_state_scheduled": "יוצא {day} ב-{time} · {where}",
    "page_state_botti": "אצל בוטי", "page_state_sent": "פורסם · {where}", "page_state_cancelled": "בוטל",
    "page_state_failed": "תקלה", "page_plan": "{day} {time}", "page_do_approve": "לאשר {day} {time}",
    "page_do_swap": "להחליף", "page_do_to_botti": "לבוטי", "page_do_skip_slot": "לא במועד",
    "page_do_cancel": "לבטל", "page_do_restore": "להחזיר", "page_do_reopen": "לערוך",
    "page_do_to_botson": "לבוטסון", "page_do_cancel_botti": "לבטל בוטי", "page_do_publish": "לפרסם",
    "type_names": {"discussion": "דיון", "poll": "סקר", "custom": "הודעה"},
    "page_quick_approve": "לאשר", "page_quick_swap": "להחליף", "page_quick_skip_slot": "להוריד",
    "page_quick_cancel": "להוריד", "page_quick_restore": "להחזיר", "page_quick_to_botson": "לבוטסון",
    "page_quick_cancel_botti": "להוריד",
}
TODAY = date(2026, 12, 9)


def msg(i, status, **kw):
    return {"id": i, "text": f"t{i}", "message_type": kw.get("type", "poll"), "status": status,
            "target_group": kw.get("group", "main"), "channel_topic_id": 54,
            "scheduled_date": kw.get("day", "2026-12-10"), "scheduled_time": "18:00:00",
            "created_by": kw.get("by", "dashboard")}


class PublishingViewTests(unittest.TestCase):
    def build(self, messages=(), bank=()):
        return pv.build(today=TODAY, messages=list(messages), bank=list(bank), copy=COPY,
                        topic_names={54: "סרטים"}, target="test")

    def test_states_in_words(self):
        view = self.build([msg(1, "scheduled"), msg(2, "sent", day="2026-12-09"), msg(3, "cancelled"),
                           msg(4, "failed")])
        states = {i["id"]: i["state"] for d in view["timeline"] for i in d["items"]}
        self.assertEqual(states[1], "יוצא מחר ב-18:00 · סרטים")
        self.assertEqual(states[2], "פורסם · סרטים")
        self.assertNotIn(3, states)  # cancelled posts leave the page (operator 2026-12-09)
        self.assertEqual(states[4], "תקלה")
        sent = view["items"]["m2"]
        self.assertEqual(sent["actions"], [])  # information only: no buttons
        self.assertEqual([a["key"] for a in view["items"]["m1"]["actions"]], ["cancel"])
        self.assertNotIn("m3", view["items"])

    def test_waiting_and_botti(self):
        bank = [{"id": 7, "text": "q", "status": "proposed", "slot_date": "2026-12-10", "slot_time": "18:00",
                 "topic_id": 54, "hook": ""},
                {"id": 8, "text": "w", "status": "whatsapp", "slot_date": None, "topic_id": 54}]
        view = self.build(bank=bank)
        self.assertEqual([i["ref"] for i in view["waiting"]], ["b7"])
        self.assertEqual(view["waiting"][0]["actions"][0]["label"], "לאשר מחר 18:00")
        self.assertEqual(view["timeline"][0]["items"][0]["ref"], "b7")
        self.assertEqual([a["action"] for a in view["botti"][0]["actions"]], ["botson", "undo"])

    def test_approved_question_acts_through_the_bank(self):
        bank = [{"id": 9, "text": "q", "status": "approved", "slot_date": "2026-12-10", "scheduled_msg_id": 5}]
        view = self.build([msg(5, "scheduled", type="discussion", by=SOURCE), msg(6, "cancelled", by=SOURCE)], bank)
        refs = [i["ref"] for d in view["timeline"] for i in d["items"]]
        self.assertEqual(refs, ["m5"])  # the superseded cancelled copy is hidden
        item = view["items"]["m5"]
        self.assertEqual(item["id"], 9)
        self.assertEqual([(a["endpoint"], a["action"]) for a in item["actions"]], [("bank", "undo"), ("bank", "skip")])

    def test_a_draft_can_be_approved_from_its_own_screen(self):
        item = self.build([msg(5, "draft")])["waiting"][0]
        self.assertEqual([a["key"] for a in item["quick"]], ["publish", "cancel"])

    def test_quick_actions_sit_on_the_row(self):
        bank = [{"id": 7, "text": "q", "status": "proposed", "slot_date": "2026-12-10", "slot_time": "18:00"}]
        view = self.build([msg(1, "scheduled"), msg(2, "sent", day="2026-12-09")], bank)
        self.assertEqual([a["label"] for a in view["waiting"][0]["quick"]], ["לאשר", "להחליף", "להוריד"])
        self.assertEqual([a["action"] for a in view["waiting"][0]["quick"]], ["approve", "swap", "skip"])
        self.assertEqual([a["label"] for a in view["items"]["m1"]["quick"]], ["להוריד"])
        self.assertEqual(view["items"]["m2"]["quick"], [])  # published: information only


if __name__ == "__main__":
    unittest.main()
