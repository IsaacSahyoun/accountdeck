"""Normalise provider usage payloads without guessing missing limits.

Unknown stays ``None`` (never 0), every numeric entry survives in ``raw_windows`` for the
"Raw usage" view, and credits are reported, never consumed.
"""
from __future__ import annotations

import datetime as dt
import math
import re
import time

SESSION_MINUTES = 300
WEEKLY_MINUTES = 10080
PRIMARY_KINDS = frozenset({"session", "weekly", "model"})
KIND_ORDER = {"session": 0, "weekly": 1, "model": 2, "other": 3}
NON_WINDOW_KEYS = frozenset({"extra_usage", "spend", "limits"})
_LEGACY_MODEL = re.compile(r"seven_day_(opus|sonnet|haiku|fable)")
_OTHER_KEYS = {
    "seven_day_oauth_apps": ("Connected apps weekly", "Apps"),
    "seven_day_cowork": ("Cowork weekly", "Cowork"),
    "cowork": ("Cowork weekly", "Cowork"),
    "seven_day_routines": ("Routines weekly", "Routines"),
}


def number(value):
    return value if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value) else None


def timestamp(value):
    """Unix seconds as a float from seconds, milliseconds or an ISO-8601 string (UTC unless it
    names an offset); ``None`` otherwise."""
    if number(value) is not None:
        return value / 1000 if value > 100000000000 else float(value)
    if isinstance(value, str):
        try:
            moment = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        # Provider times are UTC: a string without an offset is read as UTC, never as local time.
        return (moment if moment.tzinfo else moment.replace(tzinfo=dt.timezone.utc)).timestamp()
    return None


def title(value):
    return str(value).replace("_", " ").replace("-", " ").strip().capitalize()


def scalars(value, depth=0):
    if depth > 4:
        return None
    if isinstance(value, dict):
        return {str(k): scalars(v, depth + 1) for k, v in value.items()
                if isinstance(v, (dict, list, int, float, str, bool)) or v is None}
    if isinstance(value, list):
        return [scalars(x, depth + 1) for x in value[:30]]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def classify_key(key, value):
    """``(kind, label, short, model, primary)`` for a top-level Claude usage key, or ``None``
    when the entry carries no numeric percentage (null codenames, credit blocks, lists)."""
    if key in NON_WINDOW_KEYS or not isinstance(value, dict) or _percent(value) is None:
        return None
    kind, label, short, model, _minutes = _describe(key)
    return kind, label, short, model, kind in PRIMARY_KINDS


def _fable_name(model):
    """True for a model name of the Fable family: "Fable" in Claude's named key, and its list can add a version
    ("Fable 5.1"). Letter case does not count."""
    return str(model or "").strip().casefold().startswith("fable")


def is_fable(window):
    """True for the Fable weekly limit: a model's limit whose model starts with "Fable", the test the page
    uses."""
    return window.get("kind") == "model" and _fable_name(window.get("model"))


def saved_reading(provider, reading):
    """A reading as the store saved it, made current. Until the next read that saved reading is all the app
    knows of the account, so it is put right here, where every saved reading is read. The saved data stays
    as it is.
    - The 2.0.0 build saved a Claude account's 5-hour limit as a window. It is no limit any more
      (`claude_usage`) and is left out.
    - An older build saved a model's limit from Claude's list beside the same limit from its named key. The
      named key's is left out, as `claude_usage` leaves it out now (`_one_per_model`).
    - Older builds saved the Fable limit under the name "Fable 5.1". It gets the name this build gives it
      (`model_label`)."""
    if provider != "claude_cli" or not isinstance(reading, dict) or not isinstance(reading.get("windows"), list):
        return reading
    kept = [w for w in reading["windows"] if not (isinstance(w, dict) and w.get("kind") == "session")]
    kept = [_named_now(w) for w in _one_per_model(kept, _from_keys(reading.get("raw_windows")))]
    same = len(kept) == len(reading["windows"]) and all(a is b for a, b in zip(kept, reading["windows"]))
    return reading if same else dict(reading, windows=kept)


def _named_now(window):
    """A saved Fable limit under this build's name for it, and any other window as it is."""
    if not (isinstance(window, dict) and is_fable(window)):
        return window
    short = model_label(window.get("model"))
    names = {"label": f"{short} weekly", "short": short}
    return window if all(window.get(key) == value for key, value in names.items()) else dict(window, **names)


def same_model(one, other):
    """True when two names are one model's. Every name of the Fable family is one model here: Claude's named
    key says "Fable" where its list can say "Fable 5.1" (`model_label`). Letter case does not count."""
    def key(name):
        return model_label(str(name or "").strip()).casefold()
    return bool(key(one)) and key(one) == key(other)


def _one_per_model(windows, from_keys):
    """The windows without a named key's model limit that Claude's list gives too. `from_keys` holds the ids
    of the windows that came from a named key (`_from_keys`). A Fable entry in the list and the key
    `seven_day_fable` are one limit (`same_model`), and the list's entry is the one that counts, as the
    list's weekly entry replaces `seven_day`. Each keeps its own id. The app stores a limit's samples under
    its id, and the forecast reads them as one series: samples of the key's number followed by samples of
    the list's number would look like a limit that jumped. Two list entries of one model are two limits,
    whatever they call the model, and both stay."""
    def model(window):
        return isinstance(window, dict) and window.get("kind") == "model"
    listed = [w.get("model") for w in windows if model(w) and w.get("id") not in from_keys]
    return [w for w in windows if not (model(w) and w.get("id") in from_keys
                                       and any(same_model(w.get("model"), name) for name in listed))]


def _from_keys(raw):
    """The ids of the limits that came from a named key of Claude's answer, read from a reading's
    `raw_windows`. That list has every number of the answer under the place it came from: a named key under
    its own name, which is its limit's id too, and a list entry under "limits[n].kind.model". A list
    numeric entry that has a named key's id took that key's place (`claude_usage`), so that id is the list's. This
    build and the 2.0.0 build save `raw_windows` with every reading. A reading without it names no key,
    and `_one_per_model` then leaves every limit in."""
    entries = [entry for entry in raw or () if isinstance(entry, dict) and isinstance(entry.get("key"), str)]
    keys = [entry["key"] for entry in entries]
    listed = {entry.get("limit_id") or "seven_day_" + entry["key"].rpartition(".")[2]
              for entry in entries if entry["key"].startswith("limits[") and number(entry.get("used")) is not None}
    return {key for key in keys if not key.startswith("limits[")} - listed


def claude_usage(data, *, now=None):
    """Claude's limits are weekly. It dropped its 5-hour limit, so a number an answer still carries for one
    stays in ``raw_windows`` and becomes no window: nothing shows it, counts it or switches on it. A reading
    saved before that goes through `saved_reading`."""
    windows, raw, structured = [], [], set()
    for key, value in data.items():
        described = classify_key(key, value)
        if described is None and (key.startswith("seven_day") or key == "five_hour" or key in _OTHER_KEYS):
            described = classify_key(key, {"utilization": 0})
        if described is None:
            continue
        kind, label, short, model, _primary = described
        value = value if isinstance(value, dict) else {}
        used, reset = _percent(value), timestamp(value.get("resets_at"))
        raw.append({"key": key, "used": used, "reset": reset})
        if used is None or kind == "session":
            continue
        windows.append(_window(key, kind, label, short, model, _describe(key)[4], used, reset,
                               scope=model if kind == "model" else key if kind == "other" else None))
    for index, limit in enumerate(data.get("limits") or []):
        if not isinstance(limit, dict):
            continue
        used = _float(limit.get("percent", limit.get("utilization")))
        reset = timestamp(limit.get("resets_at"))
        wid, raw_key, (kind, label, short, model, minutes) = _limit_shape(index, limit)
        raw.append({"key": raw_key, "limit_id": wid, "kind": kind, "model": model, "used": used, "reset": reset})
        if used is None or kind == "session":
            continue
        scope = model if kind == "model" else wid if kind == "other" else None
        if wid in structured:
            wid = _unique(wid, windows)
        else:
            # The structured entry replaces its legacy alias, even when the asynchronously
            # updated percentages differ slightly.
            windows = [w for w in windows if w["id"] != wid]
            structured.add(wid)
        severity = limit.get("severity")
        active = limit.get("is_active")
        windows.append(_window(wid, kind, label, short, model, minutes, used, reset,
                               group=_text(limit.get("group")), scope=scope,
                               severity_hint=severity if isinstance(severity, str) else None,
                               is_active=active if isinstance(active, bool) else None))
    normalized = _one_per_model(windows, _from_keys(raw))
    shown = _shown(normalized)
    unstarted = [w for w in normalized if w not in shown]
    return {"checked": time.time() if now is None else now, "windows": shown, "unstarted_windows": unstarted,
            "raw_windows": raw, "credits": _claude_credits(data), "reset_credits": [], "tokens": None}


def codex_usage(data, tokens=None, *, now=None):
    windows, raw, credits = [], [], []
    buckets = data.get("rateLimitsByLimitId") if isinstance(data.get("rateLimitsByLimitId"), dict) else {}
    default = data.get("rateLimits") if isinstance(data.get("rateLimits"), dict) else None
    if not buckets and default is not None:
        buckets = {default.get("limitId") or "codex": default}
    main = default.get("limitId") if default is not None else None
    if main not in buckets:
        main = "codex" if "codex" in buckets else None
    for key, bucket in buckets.items():
        if not isinstance(bucket, dict):
            continue
        group = _text(bucket.get("limitName")) or key
        name = _text(bucket.get("limitName")) or ("Codex" if key == "codex" else title(key))
        own = []
        for slot in ("primary", "secondary"):
            value = bucket.get(slot)
            if not isinstance(value, dict):
                continue
            used, reset = _float(value.get("usedPercent")), timestamp(value.get("resetsAt"))
            minutes = number(value.get("windowDurationMins"))
            minutes = minutes if minutes is not None and minutes > 0 else None
            wid = f"{key}:{slot}"      # v1 ids, so history and alert latches carry over
            raw.append({"key": wid, "used": used, "reset": reset})
            span, short = _span_label(minutes, slot), _span_short(minutes, slot)
            if key == main:
                # The default bucket always gates: primary → session, secondary → weekly,
                # unless the reported duration says otherwise.
                weekly = minutes == WEEKLY_MINUTES or (minutes != SESSION_MINUTES and slot == "secondary")
                kind, label, model = ("weekly" if weekly else "session"), span, None
            else:
                kind = "model" if used is not None else "other"
                label, short = f"{name} {span[0].lower()}{span[1:]}", f"{name} {short}"
                model = name if kind == "model" else None
            own.append(_window(wid, kind, label, short, model, minutes, used, reset,
                               group=group, scope=None if key == main else group))
        reached = _text(bucket.get("rateLimitReachedType"))
        # ordinaryUsageAllowed=false is authoritative for the default bucket even without a reached type.
        blocked = reached or ("not_allowed" if key == main and data.get("ordinaryUsageAllowed") is False else None)
        if blocked:
            full = [w for w in own if w["used"] is not None and w["used"] >= 100]
            for window in full or own:
                window["blocked"] = blocked
        windows.extend(own)
        credit = bucket.get("credits")
        if isinstance(credit, dict):
            credits.append({"label": f"{name} credits", "balance": credit.get("balance"),
                            "unlimited": credit.get("unlimited"), "hasCredits": credit.get("hasCredits")})
        individual = bucket.get("individualLimit")
        if isinstance(individual, dict):
            # Extra allowances are preserved as details, never flattened into a false percentage.
            credits.append({"label": f"{name} allowance", "details": scalars(individual)})
    resets = data.get("rateLimitResetCredits")
    if resets is not None:
        credits.append({"label": "Limit reset credits", "details": scalars(resets) if isinstance(resets, dict) else resets})
    allowed = data.get("ordinaryUsageAllowed")
    return {"checked": time.time() if now is None else now, "windows": _shown(windows), "raw_windows": raw,
            "credits": credits, "reset_credits": reset_credits(resets),
            "ordinaryUsageAllowed": allowed if isinstance(allowed, bool) else None,
            "tokens": scalars((tokens or {}).get("summary") or {}) or None}


def muse_usage(data, *, now=None):
    """`muse usage --json` (schemaVersion 1): `allowance.window` is Muse's rolling 5-hour-class block and
    `allowance.weekly` its weekly one, each {usedPercent, resetsAtMs, windowDurationMins?}; usedPercent may
    pass 100. The window's length comes from windowDurationMins (weekly: 7 days when absent). Muse dates its
    own answer in `asOfMs`: a cached answer is as old as Muse says, so the reading is dated then, not `now`."""
    allowance = data.get("allowance") if isinstance(data.get("allowance"), dict) else {}
    windows, raw = [], []
    for key, slot, kind in (("window", "primary", "session"), ("weekly", "secondary", "weekly")):
        value = allowance.get(key)
        if not isinstance(value, dict):
            continue
        used, reset = _float(value.get("usedPercent")), timestamp(value.get("resetsAtMs"))
        minutes = number(value.get("windowDurationMins"))
        # Muse states no length for its weekly allowance; "weekly" is the length.
        minutes = minutes if minutes is not None and minutes > 0 else WEEKLY_MINUTES if key == "weekly" else None
        wid = f"muse:{key}"
        raw.append({"key": wid, "used": used, "reset": reset})
        windows.append(_window(wid, kind, _span_label(minutes, slot), _span_short(minutes, slot), None, minutes,
                               used, reset))
    reason = _text(data.get("reason")) or _text(allowance.get("reason"))
    if reason:
        # Muse names why it is holding back (usage_limited, budget_limited): only a full window is blocked.
        for window in windows:
            if window["used"] is not None and window["used"] >= 100:
                window["blocked"] = reason
    now = time.time() if now is None else now
    as_of = timestamp(data.get("asOfMs"))
    return {"checked": as_of if as_of is not None and 0 < as_of < now else now, "windows": _shown(windows),
            "raw_windows": raw, "credits": [], "reset_credits": [], "tokens": None}


MUSE_NO_USAGE = "server_sent_no_usage"


def muse_idle_usage(*, now):
    """The reading in Muse's "no usage data" answer: `allowance` null and `reason` MUSE_NO_USAGE, with exit
    code 0 (Muse 1.4.20, 2026-11-16). Muse gives it from the end of an account's 5-hour block until the next
    message, so that block has not started. The answer says nothing of the week. `unreported` names the weekly
    window for `fill_unreported`, which takes it from the reading before."""
    windows = [_window("muse:window", "session", _span_label(None, "primary"), _span_short(None, "primary"), None,
                       None, 0.0, None),
               _window("muse:weekly", "weekly", _span_label(WEEKLY_MINUTES, "secondary"),
                       _span_short(WEEKLY_MINUTES, "secondary"), None, WEEKLY_MINUTES, None, None)]
    return {"checked": now, "windows": _shown(windows),
            "raw_windows": [{"key": w["id"], "used": w["used"], "reset": w["reset"]} for w in windows],
            "credits": [], "reset_credits": [], "tokens": None, "unreported": ["muse:weekly"]}


def fill_unreported(usage, previous):
    """`usage` with each window its answer could not report (`unreported`) as `previous`, the reading before
    it, had it. Such an answer comes only while nothing is being used, so a week still running stands where
    that reading left it, short at most of what was used between that reading and the end of its 5-hour block.
    A week whose reset has passed since has not started. With no reading before, the window stays unknown.
    A reading that names no such window comes back as it is."""
    names = usage.get("unreported")
    if not names:
        return usage
    before = {w.get("id"): w for w in previous.get("windows") or () if isinstance(w, dict)} \
        if isinstance(previous, dict) else {}
    windows = []
    for window in usage["windows"]:
        old = before.get(window["id"]) if window["id"] in names else None
        if old is not None and number(old.get("used")) is not None:
            ended = number(old.get("reset")) is not None and old["reset"] <= usage["checked"]
            used, reset, blocked = (0.0, None, None) if ended else (float(old["used"]), old.get("reset"), old.get("blocked"))
            window = {**_window(window["id"], window["kind"], window["label"], window["short"], window["model"],
                                window["minutes"], used, reset), "blocked": blocked}
        windows.append(window)
    raw = {r["key"]: r for r in usage["raw_windows"]}
    raw.update({w["id"]: {"key": w["id"], "used": w["used"], "reset": w["reset"]} for w in windows if w["id"] in names})
    return {**{key: value for key, value in usage.items() if key != "unreported"},
            "windows": windows, "raw_windows": list(raw.values())}


_AGY_BUCKETS = {
    "gemini-5h": ("session", "5-hour", "5h", None, SESSION_MINUTES),
    "gemini-weekly": ("weekly", "Weekly", "7d", None, WEEKLY_MINUTES),
    "3p-5h": ("model", "Claude & GPT 5-hour", "3P 5h", "Claude & GPT", SESSION_MINUTES),
    "3p-weekly": ("model", "Claude & GPT weekly", "3P 7d", "Claude & GPT", WEEKLY_MINUTES),
}


def _agy_shape(bid, span_name, group_name, used):
    if bid in _AGY_BUCKETS:
        return _AGY_BUCKETS[bid]
    minutes = (SESSION_MINUTES if span_name == "5h" or bid.endswith("-5h")
               else WEEKLY_MINUTES if span_name == "weekly" or bid.endswith("-weekly") else None)
    name = group_name or title(bid)
    kind = "model" if used is not None else "other"
    if minutes is None:
        trimmed = bid.lower().removeprefix(group_name.lower() + "-") if group_name else bid
        own = title(trimmed) or title(bid)
        label = f"{group_name} {own}" if group_name and own.lower() != group_name.lower() else (group_name or own)
        return (kind, label, label, name if kind == "model" else None, None)
    slot = "secondary" if minutes == WEEKLY_MINUTES else "primary"
    span_lbl, span_short = _span_label(minutes, slot), _span_short(minutes, slot)
    return (kind, f"{name} {span_lbl[0].lower()}{span_lbl[1:]}", f"{name} {span_short}",
            name if kind == "model" else None, minutes)


def antigravity_usage(data, *, now=None):
    """`agy --print /usage --output-format json`: `command.data.groups[].buckets[]`, each with
    `id`, `window` ("5h" | "weekly"), `remaining_fraction` (0..1), `reset_time` (ISO-8601),
    and optional `disabled`. Sentinel epoch reset times (`<= 0`) mean the window has not started."""
    command = data.get("command") if isinstance(data, dict) else None
    inner = command.get("data") if isinstance(command, dict) and isinstance(command.get("data"), dict) else data
    groups = inner.get("groups") if isinstance(inner, dict) and isinstance(inner.get("groups"), list) else []
    windows, raw = [], []
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_name = _text(group.get("name")) or ""
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            bid = _text(bucket.get("id"))
            if not bid:
                continue
            remaining = _float(bucket.get("remaining_fraction"))
            used = None if remaining is None else round(max(0.0, min(100.0, (1.0 - remaining) * 100.0)), 2)
            reset = timestamp(bucket.get("reset_time"))
            if reset is not None and reset <= 0:
                reset = None
            wid = f"antigravity:{bid}"
            disabled = bucket.get("disabled") is True
            raw.append({"key": wid, "used": None if disabled else used, "reset": reset,
                        **({"disabled": True} if disabled else {})})
            if disabled:
                continue
            kind, label, short, model, minutes = _agy_shape(bid, _text(bucket.get("window")) or "", group_name, used)
            scope = None if kind in ("session", "weekly") else (model or group_name or bid)
            windows.append(_window(wid, kind, label, short, model, minutes, used, reset,
                                   group=group_name or None, scope=scope))
    now = time.time() if now is None else now
    return {"checked": now, "windows": _shown(windows), "raw_windows": raw,
            "credits": [], "reset_credits": [], "tokens": None}


def antigravity_plan(doc):
    """Short plan label from an Antigravity StoredToken (`user_tier`), e.g. 'Google AI Pro' -> 'Pro'."""
    tier = _text(doc.get("user_tier")) if isinstance(doc, dict) else None
    if not tier:
        return ""
    for prefix in ("Google AI ", "Google One AI ", "Antigravity "):
        if tier.lower().startswith(prefix.lower()):
            tier = tier[len(prefix):].strip()
    return tier or ""


def muse_plan(data):
    """A short plan name from `muse usage --json`'s tier ("Muse Code Max Usage" → "Max"); "" when absent."""
    allowance = data.get("allowance") if isinstance(data, dict) and isinstance(data.get("allowance"), dict) else {}
    tier = _text(allowance.get("tier")) or ""
    short = re.sub(r"^muse code\s+", "", tier, flags=re.IGNORECASE)
    short = re.sub(r"\s+usage$", "", short, flags=re.IGNORECASE).strip()
    return (short or tier)[:40]


def reset_credits(resets):
    """Available Codex limit-reset credits grouped by expiry: ``[{"count","expires","title"}]``.
    Credits counted by ``availableCount`` but not listed become one row without an expiry."""
    if not isinstance(resets, dict):
        return []
    listed = [c for c in resets.get("credits") or []
              if isinstance(c, dict) and c.get("status") in (None, "available")]
    groups = {}
    for credit in listed:
        key = (timestamp(credit.get("expiresAt")), _text(credit.get("title")))
        groups[key] = groups.get(key, 0) + 1
    rows = [{"count": count, "expires": expires, "title": label} for (expires, label), count in groups.items()]
    rows.sort(key=lambda row: (row["expires"] is None, row["expires"] or 0))
    available = number(resets.get("availableCount"))
    if available is not None and int(available) > len(listed):
        rows.append({"count": int(available) - len(listed), "expires": None, "title": None})
    return rows


def _window(wid, kind, label, short, model, minutes, used, reset, *, group=None, scope=None,
            severity_hint=None, is_active=None):
    return {"id": wid, "kind": kind, "label": label, "short": short, "model": model,
            "used": used, "known": used is not None, "reset": reset, "minutes": minutes,
            # A window at 0 % without a reset time has not started (it starts with the next message).
            "started": not (used == 0 and reset is None), "blocked": None,
            "group": group, "scope": scope, "primary": kind in PRIMARY_KINDS,
            "severity_hint": severity_hint, "is_active": is_active}


def _shown(windows):
    """Primary windows always; others only when used > 0 or a reset exists (D2)."""
    kept = [w for w in windows if w["primary"] or (w["used"] or 0) > 0 or w["reset"] is not None]
    return sorted(kept, key=lambda w: (KIND_ORDER[w["kind"]], w["label"].casefold()))


def model_label(model):
    """How a per-model limit is named. Claude has one Fable limit, and it is named "Fable" whatever version
    Claude's answer puts in the model's name. `is_fable` uses the same test, so the limit the app acts on and
    the limit it calls Fable are the same one. The window keeps Claude's own name for the model in `model`."""
    return "Fable" if _fable_name(model) else model


def _describe(key):
    if key == "five_hour":
        return "session", "5-hour", "5h", None, SESSION_MINUTES
    if key == "seven_day":
        return "weekly", "Weekly", "7d", None, WEEKLY_MINUTES
    legacy = _LEGACY_MODEL.fullmatch(key)
    if legacy:
        model = legacy.group(1).capitalize()
        return "model", f"{model_label(model)} weekly", model_label(model), model, WEEKLY_MINUTES
    if key in _OTHER_KEYS:
        label, short = _OTHER_KEYS[key]
        return "other", label, short, None, WEEKLY_MINUTES
    return "other", title(key), "Other", None, None


def _limit_shape(index, limit):
    """(window id, raw key, (kind, label, short, model, minutes)) for one ``limits[]`` entry."""
    kind = _text(limit.get("kind")) or _text(limit.get("type"))
    scope = limit.get("scope") if isinstance(limit.get("scope"), dict) else {}
    model = scope.get("model") if isinstance(scope.get("model"), dict) else {}
    model_name = _text(model.get("display_name")) or _text(model.get("id"))
    surface = _text(scope.get("surface"))
    base = f"limits[{index}].{kind or 'unknown'}"
    if kind == "session":
        return "five_hour", base, _describe("five_hour")
    if kind == "weekly_all":
        return "seven_day", base, _describe("seven_day")
    if kind == "weekly_scoped" and model_name:
        slug = _slug(model_name)
        label = model_label(model_name)
        return f"seven_day_{slug}", f"{base}.{slug}", ("model", f"{label} weekly", label, model_name, WEEKLY_MINUTES)
    if kind == "weekly_scoped" and surface:
        key = f"seven_day_{_slug(surface)}"
        shape = _describe(key) if key in _OTHER_KEYS else ("other", f"{title(surface)} weekly", title(surface), None, WEEKLY_MINUTES)
        return key, f"{base}.{_slug(surface)}", shape
    label = _text(limit.get("display_name")) or _text(limit.get("name")) or title(kind or f"limit {index + 1}")
    return _slug(_text(limit.get("id")) or kind or f"limit_{index + 1}"), base, ("other", label, "Other", None, None)


def _span_label(minutes, slot):
    if minutes is None:
        return "5-hour" if slot == "primary" else "Weekly"
    if minutes == SESSION_MINUTES:
        return "5-hour"
    if minutes == WEEKLY_MINUTES:
        return "Weekly"
    if minutes == 1440:
        return "Daily"
    if minutes % 1440 == 0:
        return f"{minutes // 1440:g}-day"
    if minutes % 60 == 0:
        return f"{minutes // 60:g}-hour"
    return f"{minutes:g}-minute"


def _span_short(minutes, slot):
    if minutes is None:
        return "5h" if slot == "primary" else "7d"
    if minutes == WEEKLY_MINUTES:
        return "7d"
    if minutes % 1440 == 0:
        return f"{minutes // 1440:g}d"
    if minutes % 60 == 0:
        return f"{minutes // 60:g}h"
    return f"{minutes:g}m"


def _claude_credits(data):
    credits = []
    spend, extra = data.get("spend"), data.get("extra_usage")
    if isinstance(spend, dict):
        amounts = [spend.get(k) if isinstance(spend.get(k), dict) else None for k in ("used", "limit", "balance")]
        money = next((a for a in amounts if a is not None), {})
        credits.append({"label": "Usage credits", "enabled": spend.get("enabled"),
                        "used": _minor(amounts[0]), "limit": _minor(amounts[1]), "balance": _minor(amounts[2]),
                        "unit": "minor currency units", "exponent": _exponent(money.get("exponent")),
                        "currency": _text(money.get("currency")) or "USD", "percent": number(spend.get("percent"))})
    elif isinstance(extra, dict):
        credits.append({"label": "Usage credits", "enabled": extra.get("is_enabled"),
                        "used": number(extra.get("used_credits")), "limit": number(extra.get("monthly_limit")),
                        "balance": number(extra.get("balance")), "unit": "minor currency units",
                        "exponent": _exponent(extra.get("decimal_places")),
                        "currency": _text(extra.get("currency")) or "USD", "percent": number(extra.get("utilization")),
                        "reset": timestamp(extra.get("resets_at"))})
    if isinstance(spend, dict):
        for key, label in (("cap", "Usage credit cap"), ("auto_reload", "Automatic credit reload")):
            if spend.get(key) is not None:
                credits.append({"label": label, "details": scalars(spend[key])})
    if isinstance(extra, dict):
        for key, label in (("daily", "Daily credit allowance"), ("weekly", "Weekly credit allowance")):
            if extra.get(key) is not None:
                credits.append({"label": label, "details": scalars(extra[key])})
    return credits


def _percent(value):
    return _float(value.get("utilization", value.get("percent")))


def _float(value):
    value = number(value)
    return None if value is None else float(value)


def _minor(amount):
    return number(amount.get("amount_minor")) if isinstance(amount, dict) else None


def _exponent(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 6 else 2


def _text(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def _slug(value):
    return re.sub(r"[^a-z0-9]+", "_", str(value).lower()).strip("_") or "unknown"


def _unique(wid, windows):
    taken = {w["id"] for w in windows}
    suffix = 2
    while f"{wid}_{suffix}" in taken:
        suffix += 1
    return f"{wid}_{suffix}"
