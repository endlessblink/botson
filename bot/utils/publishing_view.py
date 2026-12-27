"""What the operator's publishing page shows: every item, its state in words, its actions.

One page for everything Botson publishes (scheduled_messages, both groups) plus the
question bank (questions waiting for approval, Botti's WhatsApp queue). Rows carry
no buttons; each item lists the actions its own sheet offers. All wording comes
from copy (config/copy/question_bank.yaml), keyed by state and action.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from .question_bank import SOURCE

TEXT_TYPES = {"morning", "evening", "discussion", "custom"}
CANCELLED = {"cancelled", "skipped"}


def _t(copy: dict, key: str, **fmt) -> str:
    template = copy.get(key)
    if not isinstance(template, str):
        return "[copy missing]"
    try:
        return template.format(**fmt)
    except (KeyError, IndexError, ValueError):
        return template


def _day(copy: dict, iso: str, today: date) -> str:
    try:
        day = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return str(iso or "")
    if day == today:
        return _t(copy, "page_today")
    if day == today + timedelta(days=1):
        return _t(copy, "page_tomorrow")
    names = list(copy.get("day_names") or [])
    name = names[(day.weekday() + 1) % 7] if len(names) == 7 else iso
    return f"{name} {day.day}.{day.month}"


def _where(copy: dict, group: str | None, topic_id, topic_names: dict[int, str]) -> str:
    group = str(group or "main")
    if group == "test":
        return _t(copy, "page_where_test")
    if group.startswith("whatsapp"):
        return _t(copy, "page_where_whatsapp")
    try:
        name = topic_names.get(int(topic_id)) if topic_id is not None else None
    except (TypeError, ValueError):
        name = None
    return name or _t(copy, "page_where_main")


def _kind(copy: dict, message_type: str | None) -> str:
    names = copy.get("type_names") or {}
    return str(names.get(message_type or "") or names.get("custom") or "")


def _action(copy: dict, key: str, endpoint: str, action: str, *, primary: bool = False, **fmt) -> dict:
    return {"key": key, "label": _t(copy, f"page_do_{key}", **fmt), "endpoint": endpoint,
            "action": action, "primary": primary}


def build(*, today: date, messages: list[dict], bank: list[dict], copy: dict,
          topic_names: dict[int, str], target: str = "main",
          free: list[tuple[str, str]] = ()) -> dict[str, Any]:
    """messages: scheduled_messages rows from today on; bank: question_bank rows that matter;
    free: slot days with no Botson question yet (date, time)."""
    by_msg = {int(b["scheduled_msg_id"]): b for b in bank if b.get("scheduled_msg_id")}
    days: dict[str, list[dict]] = {}
    waiting: list[dict] = []
    botti: list[dict] = []

    for m in messages:
        status = str(m.get("status") or "")
        when_day = _day(copy, m.get("scheduled_date"), today)
        when_time = str(m.get("scheduled_time") or "")[:5]
        where = _where(copy, m.get("target_group"), m.get("channel_topic_id"), topic_names)
        linked = by_msg.get(int(m["id"])) if m.get("created_by") == SOURCE else None
        if m.get("created_by") == SOURCE and not linked:
            continue  # superseded: the question went back for editing and shows as its bank row
        item = {
            "ref": f"m{m['id']}", "id": int(m["id"]), "text": m.get("text") or "",
            "kind": _kind(copy, m.get("message_type")), "time": when_time, "where": where,
            "date": m.get("scheduled_date"), "editable": False, "move": False, "actions": [],
        }
        if status == "sent":
            item["state"], item["tone"] = _t(copy, "page_state_sent", where=where), "done"
        elif status == "failed":
            item["state"], item["tone"] = _t(copy, "page_state_failed"), "bad"
        elif status in CANCELLED:
            # Cancelled posts leave the page (operator 2026-12-09: "why do I need this here?");
            # the decision is already stored as feedback the writer learns from.
            continue
            if linked:
                item["id"] = int(linked["id"])
                item["actions"] = [_action(copy, "restore", "bank", "undo", primary=True)]
            else:
                item["actions"] = [_action(copy, "restore", "calendar", "restore", primary=True)]
        elif status == "draft":
            item["state"], item["tone"] = _t(copy, "page_state_waiting"), "wait"
            item["when"] = f"{when_day} · {when_time}"
            item["editable"] = m.get("message_type") in TEXT_TYPES
            item["move"] = True
            item["actions"] = [
                _action(copy, "publish", "calendar", "publish", primary=True, day=when_day, time=when_time),
                _action(copy, "cancel", "calendar", "cancel"),
            ]
            waiting.append(item)
        else:  # scheduled
            item["state"] = _t(copy, "page_state_scheduled", day=when_day, time=when_time, where=where)
            item["tone"] = "set"
            if linked:
                item["id"] = int(linked["id"])
                item["actions"] = [
                    _action(copy, "reopen", "bank", "undo"),
                    _action(copy, "cancel", "bank", "skip"),
                ]
            else:
                item["editable"] = m.get("message_type") in TEXT_TYPES
                item["move"] = True
                item["actions"] = [_action(copy, "cancel", "calendar", "cancel")]
        days.setdefault(str(m.get("scheduled_date")), []).append(item)

    for b in bank:
        status = b.get("status")
        where = _where(copy, target, b.get("topic_id"), topic_names)
        base = {"ref": f"b{b['id']}", "id": int(b["id"]), "text": b.get("text") or "",
                "kind": _kind(copy, "discussion"), "where": where, "hook": b.get("hook") or "",
                "editable": False, "move": False}
        if status == "proposed" and b.get("slot_date"):
            when_day = _day(copy, b["slot_date"], today)
            when_time = str(b.get("slot_time") or "")[:5]
            item = {**base, "date": b["slot_date"], "time": when_time, "tone": "wait",
                    "when": f"{when_day} · {when_time}",
                    "state": _t(copy, "page_state_waiting"), "editable": True,
                    "plan": _t(copy, "page_plan", day=when_day, time=when_time, where=where),
                    "actions": [
                        _action(copy, "approve", "bank", "approve", primary=True, day=when_day, time=when_time),
                        _action(copy, "swap", "bank", "swap"),
                        _action(copy, "to_botti", "bank", "whatsapp"),
                        _action(copy, "skip_slot", "bank", "skip"),
                    ]}
            waiting.append(item)
            days.setdefault(b["slot_date"], []).append(item)
        elif status == "wa_proposed":
            waiting.append({**base, "time": "", "tone": "wait", "where": _t(copy, "page_where_whatsapp"),
                            "when": _t(copy, "page_when_botti"), "state": _t(copy, "page_state_waiting"),
                            "editable": True, "plan": _t(copy, "page_when_botti"),
                            "actions": [
                                _action(copy, "approve_botti", "bank", "approve", primary=True),
                                _action(copy, "swap", "bank", "swap"),
                                _action(copy, "skip_botti", "bank", "skip"),
                            ]})
        elif status == "whatsapp":
            botti.append({**base, "time": "", "tone": "botti", "where": _t(copy, "page_where_whatsapp"),
                          "state": _t(copy, "page_state_botti"),
                          "actions": [
                              _action(copy, "to_botson", "bank", "botson", primary=True),
                              _action(copy, "cancel_botti", "bank", "undo"),
                          ]})

    for iso, slot_time in free:
        when_day = _day(copy, iso, today)
        time_s = str(slot_time or "")[:5]
        item = {"ref": f"d{iso}", "id": 0, "date": iso, "time": time_s, "tone": "empty", "own": True,
                "kind": _kind(copy, "discussion"), "where": _where(copy, target, None, topic_names),
                "text": _t(copy, "page_free_text"), "editable": False, "move": False, "hook": "",
                "state": _t(copy, "page_state_free"),
                "actions": [_action(copy, "own", "day", "own", primary=True)]}
        days.setdefault(iso, []).append(item)

    # Quick actions sit on the row itself (operator 2026-12-09: "not open every message");
    # the sheet stays for editing. Short labels, same endpoints as the sheet.
    quick_keys = ("approve", "approve_botti", "skip_botti", "publish", "swap", "skip_slot", "own", "to_botson", "cancel_botti", "cancel", "restore")
    for group in (waiting, botti, *days.values()):
        for item in group:
            if "quick" in item:
                continue
            item["quick"] = [{**a, "label": _t(copy, f"page_quick_{a['key']}")}
                             for a in item.get("actions", []) if a["key"] in quick_keys]

    timeline = []
    for iso in sorted(days):
        items = sorted(days[iso], key=lambda i: (i.get("time") or "", i["ref"]))
        tones = {i.get("tone") for i in items}
        tone = next((t for t in ("wait", "empty", "bad", "set", "botti", "done") if t in tones), "off")
        try:
            day = date.fromisoformat(iso)
            names = list(copy.get("day_names") or [])
            letter = (_t(copy, "page_today") if day == today else _t(copy, "page_tomorrow")
                      if day == today + timedelta(days=1) else
                      names[(day.weekday() + 1) % 7] if len(names) == 7 else "")
            num = f"{day.day}.{day.month}"
        except ValueError:
            letter, num = "", iso
        timeline.append({"date": iso, "label": _day(copy, iso, today), "items": items,
                         "letter": letter, "num": num, "tone": tone})
    waiting.sort(key=lambda i: (i.get("date") or "", i.get("time") or ""))
    items = {i["ref"]: i for group in (waiting, botti, *[d["items"] for d in timeline]) for i in group}
    return {"waiting": waiting, "timeline": timeline, "botti": botti, "items": items}
