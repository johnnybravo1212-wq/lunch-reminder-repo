"""
LunchDrive client for PepeEats.

There is no API key for us. After the Google SSO login, LunchDrive's web app
authenticates with a Yii "remember me" cookie (plus a PHPSESSID, which it
re-creates from the remember-me cookie on its own). The same cookie is accepted
by the official /api/v1 endpoints (reading) and by the endpoint the web order
form posts to (writing), so the bot reuses the owner's browser session.

Environment:
  LUNCHDRIVE_COOKIE        "<remember-me cookie name>=<value>" copied from the browser
                           (DevTools > Network > any lunchdrive.cz/api request > Request
                           Headers > cookie; PHPSESSID is not needed). Keep it in Secret
                           Manager, never in the repo, and treat it like a password.
  LUNCHDRIVE_PROVIDER_ID   restaurant (provider) id
  LUNCHDRIVE_ACCOUNT_ID    firm account id the orders are billed to
  LUNCHDRIVE_USER_ID       the owner's LunchDrive user id
  LUNCHDRIVE_MENU_LABELS   menu labels the bot works with, default "A,B,C,D" (the mains)

Deadlines are set per dish by the provider (e.g. 2 days ahead at 12:00, weekends at 8:00)
and are Prague wall-clock times.

API docs: https://lunchdrive.cz/docs/api (spec: https://lunchdrive.cz/public/openapi.yaml)
"""
import logging
import os
from datetime import datetime

import requests

log = logging.getLogger(__name__)

BASE_URL = "https://lunchdrive.cz"
TIMEOUT = 10

COOKIE = os.environ.get("LUNCHDRIVE_COOKIE", "").strip()
PROVIDER_ID = os.environ.get("LUNCHDRIVE_PROVIDER_ID", "").strip()
ACCOUNT_ID = os.environ.get("LUNCHDRIVE_ACCOUNT_ID", "").strip()
USER_ID = os.environ.get("LUNCHDRIVE_USER_ID", "").strip()
MENU_LABELS = [l.strip() for l in os.environ.get("LUNCHDRIVE_MENU_LABELS", "A,B,C,D").split(",") if l.strip()]


class LunchDriveError(Exception):
    """A LunchDrive call failed."""


class LunchDriveAuthError(LunchDriveError):
    """The session cookie is missing, expired or not accepted."""


def is_configured():
    return all([COOKIE, PROVIDER_ID, ACCOUNT_ID, USER_ID])


def _session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (PepeEats)",
        "Accept": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        # A raw header, so requests never mixes it with cookies set by responses.
        "Cookie": COOKIE,
    })
    return s


def _json(resp):
    if resp.status_code in (401, 403):
        raise LunchDriveAuthError(f"HTTP {resp.status_code} from {resp.url}")
    if resp.status_code >= 400:
        raise LunchDriveError(f"HTTP {resp.status_code} from {resp.url}")
    try:
        return resp.json()  # the API sends JSON with a text/html content type
    except ValueError:
        # An HTML page (the login page) instead of JSON means the session is gone.
        raise LunchDriveAuthError(f"non-JSON answer from {resp.url}, session expired?")


def _get(path, params):
    with _session() as s:
        return _json(s.get(BASE_URL + path, params=params, timeout=TIMEOUT))


def _day(d):
    return d.strftime("%Y-%m-%d")


def _truthy(value):
    return str(value if value is not None else "").strip() not in ("", "0", "false", "False", "None")


def _qty(value):
    """userData.ordered: '' (not ordered) or the ordered quantity ('1')."""
    s = str(value if value is not None else "").strip()
    if s.isdigit():
        return int(s)
    return 1 if _truthy(s) else 0


def _parse_deadline(value):
    """'1.12.2026 12:00' (lunch/view) or '2026-11-30 12:00:00' (orders) -> naive Prague datetime."""
    if not value:
        return None
    for fmt in ("%d.%m.%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(str(value).strip(), fmt)
        except ValueError:
            continue
    log.warning("Unknown LunchDrive deadline format: %r", value)
    return None


def get_lunch_deadline(lunch_id):
    """Order deadline of one dish, or None when it has none."""
    data = _get("/api/v1/lunch/view", {"id": lunch_id})
    return _parse_deadline(data.get("deadline")) if isinstance(data, dict) else None


def get_days(day_from, day_to, labels=None, with_deadlines=True):
    """
    The provider's menu per day, as the owner's account sees it:
    [{date, deadline, can_order, ordered, dishes: [{lunch_id, label, name, price,
      can_order, can_unorder, ordered, qty, deny_reason}]}]
    Only days that have dishes with the wanted labels (mains by default, labels=[] = everything:
    soups, desserts, snacks, drinks). `deadline` is the deadline of the first orderable dish
    (None when nothing can be ordered that day or with_deadlines=False, which saves one request
    per day); `ordered` is True when the owner already ordered one of these dishes that day.
    """
    labels = MENU_LABELS if labels is None else labels
    data = _get("/api/v1/lunch/list", {"provider": PROVIDER_ID, "from": _day(day_from), "to": _day(day_to),
                                       "foruser": USER_ID})
    complete = data.get("complete") if isinstance(data, dict) else None
    if not isinstance(complete, dict):  # PHP sends an empty map as []
        complete = {}

    days = []
    for day_str in sorted(complete):
        dishes = []
        for item in complete[day_str] or []:
            label = (item.get("label") or "").strip()
            if labels and label not in labels:
                continue
            user_data = item.get("userData") or {}
            qty = _qty(user_data.get("ordered"))
            dishes.append({
                "lunch_id": int(item["id"]),
                "label": label,
                "name": (item.get("name") or "").strip(),
                "price": float(item.get("price") or 0),
                "can_order": _truthy(user_data.get("canOrder")),
                "can_unorder": _truthy(user_data.get("canUnOrder")),
                "ordered": qty > 0,
                "qty": qty,
                "deny_reason": user_data.get("denyOrderReason") or "",
            })
        if not dishes:
            continue
        orderable = [d for d in dishes if d["can_order"]]
        days.append({
            "date": datetime.strptime(day_str, "%Y-%m-%d").date(),
            "deadline": get_lunch_deadline(orderable[0]["lunch_id"]) if orderable and with_deadlines else None,
            "can_order": bool(orderable),
            "ordered": any(d["ordered"] for d in dishes),
            "dishes": dishes,
        })
    return days


def get_my_orders(day_from, day_to=None):
    """The owner's orders in a date range, as LunchDrive returns them (lunchDate, lunchId, label, name, price, price_user, ...)."""
    data = _get("/api/v1/order/userOrders", {"user": USER_ID, "from": _day(day_from), "to": _day(day_to or day_from)})
    return data if isinstance(data, list) else []


def is_changeable(dish):
    """Can the bot add this dish, keep it, or (when ordered) remove it? Others are locked (past the deadline)."""
    return dish["can_order"] and (not dish["ordered"] or dish["can_unorder"])


def _post_orders(orders):
    """
    One placeUserBulkOrder request, the same one the web order form sends (js/order.js doSendOrder):
    orders = {date: {lunch_id: qty}}, qty 0 removes the dish.
    """
    form = {"provider": PROVIDER_ID, "account": ACCOUNT_ID, "pre_order_id": ""}
    for day, items in orders.items():
        for lunch_id, qty in items.items():
            key = f"orders[{_day(day)}][orders][{lunch_id}]"
            form[f"{key}[qty]"] = str(qty)
            form[f"{key}[box]"] = "0"
            form[f"{key}[id]"] = str(lunch_id)
    with _session() as s:
        data = _json(s.post(BASE_URL + "/api/order/placeUserBulkOrder", data=form, timeout=TIMEOUT))
    if not isinstance(data, dict):
        raise LunchDriveError(f"unexpected answer: {data!r}")
    return bool(data.get("ok")), data.get("msg") or ""


def place_order(changes):
    """
    Change the owner's order, all days in one request: changes = {date: {lunch_id: qty}}, qty 0
    removes a dish. Like the web form, each touched day is sent whole (the changeable dishes
    already ordered plus the changes; locked dishes are left out), so nothing else that day is
    lost. Then checks the result against the owner's orders.
    Returns (ok, message, orders): orders are the owner's orders on the touched days afterwards
    (get_my_orders rows), empty when LunchDrive refused the order.
    """
    changes = {day: items for day, items in changes.items() if items}
    if not changes:
        return True, "", []
    first, last = min(changes), max(changes)
    current = {d["date"]: {x["lunch_id"]: x["qty"] for x in d["dishes"] if x["qty"] and is_changeable(x)}
               for d in get_days(first, last, labels=[], with_deadlines=False)}
    full = {day: {**current.get(day, {}), **{int(k): int(v) for k, v in items.items()}}
            for day, items in changes.items()}

    ok, msg = _post_orders(full)
    if not ok:
        return False, msg, []

    touched = {_day(day) for day in changes}
    orders = [o for o in get_my_orders(first, last) if o.get("lunchDate") in touched]
    have = {(o.get("lunchDate"), str(o.get("lunchId"))) for o in orders}
    wrong = [(_day(day), lid) for day, items in changes.items() for lid, qty in items.items()
             if ((_day(day), str(lid)) in have) != (int(qty) > 0)]
    if wrong:
        log.warning("LunchDrive said ok, but these items differ from the order: %s (msg %r)", wrong, msg)
        return False, (f"LunchDrive odpověděl OK, ale {len(wrong)} položek se neprojevilo. "
                       f"Zkontroluj objednávku na webu. ({msg})"), orders
    return True, msg, orders


def order(day, lunch_id):
    """Order one dish for the owner (keeps the rest of that day's order). Returns (ok, message)."""
    ok, msg, _ = place_order({day: {lunch_id: 1}})
    return ok, msg


def cancel(day, lunch_id):
    """Remove one dish from the owner's order (keeps the rest of that day's order). Returns (ok, message)."""
    ok, msg, _ = place_order({day: {lunch_id: 0}})
    return ok, msg
