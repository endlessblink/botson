"""What the phone app's settings and games screens show, and the two changes they make.

Every change merges into settings.yaml: a key the phone does not show is never dropped.
"""

from __future__ import annotations

from datetime import date
from typing import Any

# The settings.yaml feature that really turns a game on and off.
# Trivia and emoji nights run only when planned, and a planned game runs whatever their feature
# says, so they get no switch here.
GAME_SWITCH = {"free_games": "free_games"}
PLANNED_GAMES = ("trivia_round", "emoji_puzzle")
# These jobs never look at the group: "test" would post to the community all the same.
NO_TEST_GROUP = {"roundup", "events"}
STATES = ("off", "test", "main")


def choices(key: str) -> list[str]:
    return [s for s in STATES if s != "test" or key not in NO_TEST_GROUP]


def _shown_state(key: str, raw: Any) -> str:
    state = feature_state(raw)
    return state if state in choices(key) else "main"


def feature_state(raw: Any) -> str:
    """off / test / main, read the way bot.utils.config.is_feature_enabled reads it."""
    if not isinstance(raw, dict):
        return "main" if raw else "off"
    if not raw.get("enabled"):
        return "off"
    groups = raw.get("groups") or []
    return "main" if not groups or "main" in groups else "test"


def set_feature(settings: dict, key: str, state: str, allowed: set[str]) -> dict:
    if key not in allowed or state not in choices(key):
        raise ValueError(f"unknown feature or state: {key}={state}")
    features = dict(settings.get("features") or {})
    old = features.get(key)
    groups = list((old.get("groups") if isinstance(old, dict) else None) or [])
    if state == "main":
        groups = ["main"] + (["test"] if "test" in groups else [])
    elif state == "test":
        groups = ["test"]
    features[key] = {**(old if isinstance(old, dict) else {}), "enabled": state != "off", "groups": groups}
    return {**settings, "features": features}


def set_points(settings: dict, values: dict, allowed: set[str]) -> dict:
    clean = {}
    for key, value in values.items():
        if key not in allowed or isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 1000:
            raise ValueError(f"bad points value: {key}={value!r}")
        clean[key] = value
    return {**settings, "gamification": {**(settings.get("gamification") or {}), **clean}}


def build(*, settings: dict, copy: dict, routings: list[dict], topics: list[dict], messages: list[dict],
          stock: dict[str, int], today: date) -> dict[str, Any]:
    features = settings.get("features") or {}
    points = settings.get("gamification") or {}
    routed = {r["handler"]: r for r in routings}
    games = []
    for key, text in (copy.get("games") or {}).items():
        upcoming = [m for m in messages if m.get("message_type") == key and m.get("status") == "scheduled"]
        time = str(((settings.get("schedule") or {}).get(key) or {}).get("time") or "")
        games.append({
            "key": key, "feature": GAME_SWITCH.get(key), "name": text.get("name") or key,
            "stock": str(text.get("stock") or "").replace("{n}", str(stock.get(key, 0))),
            "note": str(text.get("note") or "").replace("{time}", time),
            "state": feature_state(features.get(GAME_SWITCH.get(key))),
            "planned": key in PLANNED_GAMES, "next": upcoming[0] if upcoming else None,
        })
    quiet = [q for q in settings.get("holiday_blackouts") or [] if isinstance(q, dict) and q.get("date")]
    return {
        "features": [{"key": k, "label": v, "state": _shown_state(k, features.get(k)), "choices": choices(k)}
                     for k, v in (copy.get("features") or {}).items()],
        "channels": [{"key": k, "label": v, "topic": routed[k].get("play_topic_id"),
                      "teasers": routed[k].get("teaser_topic_ids") or []}
                     for k, v in (copy.get("channels") or {}).items() if k in routed],
        "topics": [{"id": int(t["topic_id"]), "name": t.get("verified_name") or t.get("category_key")} for t in topics],
        "points": [{"key": k, "label": v, "value": int(points.get(k) or 0)}
                   for k, v in (copy.get("points") or {}).items()],
        # Past days stay in the file but there is nothing left to decide about them.
        "quiet": sorted(quiet, key=lambda q: str(q["date"])),
        "quiet_from": today.isoformat(),
        "games": games,
    }
