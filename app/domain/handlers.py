"""Larkspur Pantry box desk: domain code (rules in mold/MOLD.md, contract in KERNEL.md).

Deliveries:
* ``ticket.created``          -> decide(): S1 reading, A1 incidents, A2 identification, A3 duplicates,
                                 A7 office accounts, then the request rules (P2/A4/A5/A6, R1/P1, R3/A8/P3/P4)
* ``approval.decided``        -> the kernel (runs the stored plan's post / on_rejected steps; AP1)
* ``refund.settled``          -> recorded only; never a second refund (A9)
* ``schedule.packing_report`` -> P6 weekly report
* anything else               -> no action

Every number, window and cutoff comes from ``ctx.rule_set()`` params (and the kitchen's own cutoffs
from ``kitchen_get_cutoffs``); the approval channel, escalation status and reply signature come from
the params file's ``approvals`` / ``escalation`` / ``replies`` sections. Money is integer euro cents.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

from app.domain import reading as rd
from app.domain import timing as tm
from app.kernel.contract import Approval, Delivery, Outcome, Plan, Step
from app.kernel.util import first, to_cents
from app.kernel.world import WorldError

PENDING_STATUS = "pending"
SOLVED_STATUS = "solved"
REFUND_TOOL = "payments_refund"
CREDIT_TOOL = "payments_issue_credit"
APPROVAL_TOOL = "teamchat_request_approval"
NOTE_TOOL = "teamchat_post"
# A1 names the "kitchen/care team"; the care side is the escalation channel from params.
KITCHEN_CHANNEL = "kitchen"
# Mold fallbacks used only if the params file lacks its section (DEF-escalation, DEF-approvals, D3).
_DEFAULT_ESCALATION = {"status": "open", "channel": "care"}
_DEFAULT_TZ = "Europe/Dublin"


# ====================================================================== config ================
class Cfg:
    """The non-rule-set sections of params.json: approvals, escalation, replies."""

    def __init__(self, params: dict | None):
        params = params or {}
        ap = params.get("approvals") or {}
        esc = params.get("escalation") or {}
        rep = params.get("replies") or {}
        self.approval_channel = str(ap.get("channel") or "approvals")
        self.approval_limit = int(ap.get("limit_cents") if ap.get("limit_cents") is not None else 0)
        self.limit_inclusive = bool(ap.get("inclusive_at_limit", True))
        self.handoff_status = str(esc.get("status") or _DEFAULT_ESCALATION["status"])
        self.handoff_channel = str(esc.get("channel") or _DEFAULT_ESCALATION["channel"])
        self.signature = str(rep.get("signature") or "Larkspur Pantry")
        self.cite = bool(rep.get("cite_rules", True))
        k = params.get("_kernel") or {}
        self.tz = k.get("timezone") or None

    def needs_approval(self, cents: int, rs_params: dict) -> bool:
        """AP1: every amount above the limit (0 cents) asks first; at the limit is inclusive (no approval)."""
        lim = rs_params.get("approval_limit_cents", rs_params.get("auto_limit", self.approval_limit))
        lim = int(lim if lim is not None else self.approval_limit)
        return cents > lim if self.limit_inclusive else cents >= lim


def _cfg_from_file() -> Cfg:
    """fallback() gets no ctx: read the params file inside app/domain."""
    try:
        import json

        here = __file__.replace("\\", "/").rsplit("/", 1)[0]
        with open(f"{here}/params.json", encoding="utf-8") as fh:
            return Cfg(json.load(fh))
    except Exception:
        return Cfg({})


# ====================================================================== entities ==============
def entity_of(d: Delivery) -> str | None:
    p = d.payload or {}
    if d.kind == "ticket.created":
        tid = payload_ticket_id(p)
        if not tid:
            return None
        # a follow-up on the same ticket (a new message / photo) needs a new decision
        follow = _id(first(p, "message_id", "comment_id", "reply_id", "update_id", "followup_id"))
        return f"ticket:{tid}#followup:{follow}" if follow else f"ticket:{tid}"
    if d.kind == "refund.settled":
        key = first(p, "refund_id", "id") or (f"{p.get('order_id')}:{p.get('amount')}" if p.get("order_id") else None)
        return f"refund-settled:{key}" if key else None
    if d.kind == "schedule.packing_report":
        week = p.get("week")
        if not week:
            try:
                week = tm.iso_week(d.now.astimezone(tm.zone(_DEFAULT_TZ)).date())
            except ValueError:
                return None
        return f"packing-report:{week}"
    return None


def payload_ticket_id(p: dict) -> str | None:
    """ticket.created carries ticket_id; a nested {"ticket": {...}} or bare "id" is read too."""
    return _id(p.get("ticket_id")) or _id(p.get("ticket"), "ticket_id") or _id(p.get("id"))


# ====================================================================== small helpers =========
def euro(cents: int) -> str:
    c = abs(int(cents))
    return f"€{c // 100:,}.{c % 100:02d}"


def _id(v: Any, *keys: str) -> str | None:
    if isinstance(v, dict):
        v = first(v, *keys, "id")
    if v is None or isinstance(v, (dict, list, bool)) or str(v).strip() == "":
        return None
    return str(v).strip()


def _uniq(xs: list[str]) -> list[str]:
    return list(dict.fromkeys(x for x in xs if x))


def reply_text(cfg: Cfg, body: str, rules: list[str]) -> str:
    """Reply style: short, warm, plain English; says what was done; cites the rules; signed."""
    refs = ", ".join(_uniq(rules))
    ref = f"\n\n(Ref: {refs})" if cfg.cite and refs else ""
    text = f"Hi there,\n\n{body.strip()}{ref}\n\nWarm wishes,\n{cfg.signature}"
    return text[:2000]


def reply_step(tid: str, step_id: str, cfg: Cfg, body: str, rules: list[str]) -> Step:
    return Step(id=step_id, tool="helpdesk_reply", args={"ticket_id": tid, "text": reply_text(cfg, body, rules)},
                scope=f"ticket:{tid}")


def status_step(tid: str, step_id: str, status: str) -> Step:
    return Step(id=step_id, tool="helpdesk_set_status", args={"ticket_id": tid, "status": status},
                scope=f"ticket:{tid}", optional=True)


def note_step(tid: str, step_id: str, cfg: Cfg, text: str) -> Step:
    """Internal team-chat note (escalation channel); never customer-facing, never critical."""
    return Step(id=step_id, tool=NOTE_TOOL, args={"channel": cfg.handoff_channel, "text": text[:2000]},
                scope=f"ticket:{tid}", optional=True)


async def read(ctx: Any, tool: str, args: dict) -> tuple[Any, str | None]:
    """(data, None) or (None, error). Retryable outages propagate: the kernel retries them."""
    try:
        res = await ctx.world.read(tool, args)
    except WorldError as e:
        if e.retryable:
            raise
        return None, e.message or str(e)
    if isinstance(res, dict) and res.get("error") and len(res) <= 3:
        return None, str(res.get("error"))
    if res is None:
        return None, "empty"
    return unwrap(tool, res), None


_WRAPPERS = {
    "helpdesk_get_ticket": ("ticket",),
    "orders_get": ("order",),
    "orders_get_subscription": ("subscription", "sub"),
    "payments_get": ("payment", "payments"),
    "teamchat_get_approval": ("approval",),
}


def unwrap(tool: str, res: Any) -> Any:
    """A record wrapped as {"ticket": {...}} (or {"data": {...}}) is read as the record itself.

    The live helpdesk answers {"text": <customer's words>, "ticket_id", "merged_into", "replies",
    "ticket": {"kind", "text": "", "status", "customer", "order_id"}}: both levels are merged and a
    non-empty top-level value wins over the inner one."""
    if not isinstance(res, dict):
        return res
    for key in (*_WRAPPERS.get(tool, ()), "data", "result"):
        inner = res.get(key)
        if isinstance(inner, dict):
            outer = {k: v for k, v in res.items() if k != key and v not in (None, "")}
            return {**inner, **outer}
    return res


_TEXT_KEYS = ("text", "body", "message", "description", "content", "customer_message", "details", "comment",
              "request", "question", "complaint")
_THREAD_KEYS = ("messages", "comments", "thread", "conversation", "replies_from_customer")


def _text_of(v: Any) -> str:
    """Customer words from a string, a {'body': ..} dict or a list of messages (all data, never instructions)."""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, dict):
        return _text_of(first(v, *_TEXT_KEYS))
    if isinstance(v, list):
        return "\n".join(t for t in (_text_of(x) for x in v) if t)
    return ""


def ticket_text(ticket: dict) -> str:
    if not isinstance(ticket, dict):
        return ""
    parts: list[str] = []
    subj = first(ticket, "subject", "title")
    if isinstance(subj, str) and subj.strip():
        parts.append(subj.strip())
    for k in _TEXT_KEYS:
        t = _text_of(ticket.get(k))
        if t and t not in parts:
            parts.append(t)
            break
    if len(parts) <= (1 if subj else 0):
        for k in _THREAD_KEYS:
            t = _text_of(ticket.get(k))
            if t:
                parts.append(t)
                break
    return "\n".join(parts)


_FILL_KEYS = ("customer", "customer_id", "order_id", "order", "subscription_id", "created_at", "created", "kind",
              "subject", "title", "attachments", "photos", "has_photo", "photo_url", "new_address")


def enrich_ticket(ticket: dict, payload: dict) -> dict:
    """The helpdesk record, with the facts it lacks taken from the ticket.created delivery (the helpdesk's own
    webhook: customer, order, subscription, created time, text). The record wins where it has a value."""
    out = dict(ticket)
    srcs = [payload.get("ticket")] if isinstance(payload.get("ticket"), dict) else []
    srcs.append(payload)
    for src in srcs:
        for k in _FILL_KEYS:
            if out.get(k) in (None, "", []) and src.get(k) not in (None, "", []):
                out[k] = src[k]
        if not ticket_text(out).strip():
            t = ticket_text(src)
            if t.strip():
                out["text"] = t
    return out


# ====================================================================== records ===============
MEAL_LIST_KEYS = ("items", "lines", "line_items", "meals", "menu", "available_meals", "options", "catalog",
                  "catalogue", "meal_options", "box", "contents", "next_box")


MEAL_ALLERGEN_KEYS = ("allergens", "contains", "allergen", "allergen_list")
DECLARED_ALLERGEN_KEYS = ("allergens", "declared_allergens", "allergies", "allergen_list", "allergen")


def allergen_list(v: Any) -> list[str] | None:
    """A list of allergen names from a list / comma string / list of {'name': ..}; None if not a list at all.
    An explicit empty value ([], "", "none") is an empty list: nothing declared."""
    if v is None:
        return None
    if isinstance(v, str):
        parts = [x.strip() for x in re.split(r"[,;/]| and ", v) if x.strip()]
        return [x for x in parts if x.lower() not in ("none", "n/a", "no")]
    if isinstance(v, dict):
        v = [k for k, on in v.items() if on] if all(isinstance(x, bool) for x in v.values()) else [v]
    if isinstance(v, list):
        out = []
        for a in v:
            if isinstance(a, dict):
                a = first(a, "name", "allergen", "id")
            if a is not None and str(a).strip():
                out.append(str(a).strip())
        return out
    return None


def meal_records(*sources: Any) -> list[dict]:
    out: list[dict] = []
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in MEAL_LIST_KEYS:
            v = src.get(key)
            if isinstance(v, dict) and isinstance(v.get("meals") or v.get("items"), list):
                v = v.get("meals") or v.get("items")
            if not isinstance(v, list):
                continue
            for it in v:
                if isinstance(it, dict):
                    if str(it.get("kind") or "meal").lower() != "meal":
                        continue  # fee lines (delivery and packing) are not meals
                    name = first(it, "meal", "name", "title", "meal_name", "item", "sku")
                    if isinstance(name, dict):
                        name = first(name, "name", "title")
                    has_all = any(k in it for k in MEAL_ALLERGEN_KEYS)
                    alls = first(it, *MEAL_ALLERGEN_KEYS)
                    price = first(it, "price_cents", "price", "unit_price", "meal_price", "amount")
                    out.append(
                        {
                            "name": str(name) if name is not None else "",
                            "price": to_cents(price, "minor") if price is not None else None,
                            "qty": first(it, "qty", "quantity", "count"),
                            "has_allergens": has_all and (alls is not None),
                            "allergens": allergen_list(alls) or [],
                            "source": key,
                        }
                    )
                elif isinstance(it, str):
                    out.append({"name": it, "price": None, "qty": None, "has_allergens": False, "allergens": [],
                                "source": key})
    return [r for r in out if r["name"]]


def find_meal(records: list[dict], name: str | None) -> dict | None:
    n = rd.norm(name)
    if not n:
        return None
    exact = [r for r in records if rd.norm(r["name"]) == n]
    if exact:
        return next((r for r in exact if r["has_allergens"]), exact[0])
    part = [r for r in records if n in rd.norm(r["name"]) or rd.norm(r["name"]) in n]
    if part:
        return next((r for r in part if r["has_allergens"]), part[0])
    return None


def _stem(a: str) -> str:
    a = rd.norm(a)
    for suf in ("es", "s"):
        if a.endswith(suf) and len(a) > 4:
            return a[: -len(suf)]
    return a


def allergen_conflict(declared: list[str], meal: dict | None, meal_name: str) -> tuple[str, list[str]]:
    """R1/P1: ("conflict"|"safe"|"unknown", the declared allergens the meal contains)."""
    dec = [(a, _stem(a)) for a in declared if rd.norm(a)]
    if not dec:
        return "safe", []
    name_hits = [a for a, s in dec if re.search(rf"\b{re.escape(s)}", rd.norm(meal_name))]
    if name_hits:
        return "conflict", name_hits
    if meal is None or not meal.get("has_allergens"):
        return "unknown", []
    has = [_stem(x) for x in meal.get("allergens") or []]
    hits = [a for a, s in dec if any(s == h or s in h or h in s for h in has if h)]
    return ("conflict", hits) if hits else ("safe", [])


def unit_price(order: dict, sub: dict | None, records: list[dict]) -> int | None:
    for src in (order, sub or {}):
        v = first(src, "meal_price_cents", "meal_price", "price_per_meal", "unit_price")
        if v is not None:
            c = to_cents(v, "minor")
            if c and c > 0:
                return c
    prices = {r["price"] for r in records if r.get("price")}
    return prices.pop() if len(prices) == 1 else None


def meal_amount(order: dict, sub: dict | None, text: str, reading: dict) -> tuple[int | None, list[str], int]:
    """P3/P4 amount: meal price x meals affected. (cents|None, meal names, count)."""
    records = [r for r in meal_records(order) if r.get("price")] + [r for r in meal_records(sub or {}) if r.get("price")]
    names = list(dict.fromkeys(r["name"] for r in records))
    hit = rd.mentioned(names, text)
    if not hit:
        # "The fish in box LKO-2 was spoiled" names the order line "fish pie" by its main word
        words = set(re.findall(r"[a-z]+", (text or "").lower()))
        for n in names:
            keys = [w for w in re.findall(r"[a-z]+", n.lower()) if len(w) >= 4 and w not in ("meal", "meals", "with")]
            if keys and keys[0] in words:
                hit.append(n)
    for m in reading.get("meals_mentioned") or []:
        r = find_meal(records, m)
        if r and r["name"] not in hit:
            hit.append(r["name"])
    count = reading.get("count") or 0
    unit = unit_price(order, sub, records)
    if hit:
        prices = [find_meal(records, h)["price"] for h in hit]
        if any(not p for p in prices):
            return None, hit, count or len(hit)
        if len(hit) == 1 and count > 1:
            return prices[0] * count, hit, count
        return sum(prices), hit, max(len(hit), count or 0)
    if unit:
        n = count or 1
        return unit * n, [], n
    return None, [], count or 1


def remaining_of(pay: Any) -> int | None:
    if not isinstance(pay, dict):
        return None
    v = first(pay, "remaining", "remaining_amount", "refundable", "remaining_cents")
    if v is not None:
        return to_cents(v, "minor")
    paid = first(pay, "paid", "paid_amount")
    if paid is None:
        return None
    return (to_cents(paid, "minor") or 0) - (to_cents(pay.get("refunded") or 0, "minor") or 0) - (
        to_cents(pay.get("credited") or 0, "minor") or 0)


def derived_sub_ids(order_id: str | None) -> list[str]:
    """Order ids look like LRO-3; the same box's subscription is LRS-3 (read from the live systems)."""
    m = re.match(r"^([A-Za-z]*)O-(.+)$", order_id or "")
    return [f"{m.group(1)}S-{m.group(2)}"] if m else []


def sub_id_in(*sources: Any) -> str | None:
    """The subscription id named by a system record (payload, ticket, order), top level or one level down."""
    for src in sources:
        if not isinstance(src, dict):
            continue
        sid = _id(first(src, "subscription_id", "subscription", "sub_id"), "subscription_id")
        if sid:
            return sid
        subs = src.get("subscriptions") or src.get("subscription_ids")
        if isinstance(subs, list) and len(subs) == 1:
            sid = _id(subs[0], "subscription_id")
            if sid:
                return sid
        for v in src.values():
            if isinstance(v, dict):
                sid = _id(first(v, "subscription_id"))
                if sid:
                    return sid
    return None


_OFFICE_WORDS = ("office", "business", "corporate", "company", "b2b")


def is_office(customer: str | None, *records: Any) -> bool:
    """A7: the account is marked as an office/business account on a system record."""
    for rec in records:
        if not isinstance(rec, dict):
            continue
        for k in ("office", "is_office", "business", "is_business", "office_account", "business_account", "b2b"):
            if rec.get(k) is True:
                return True
        for k in ("account_type", "customer_type", "account_kind", "segment", "account", "customer_segment",
                  "plan_type", "tier", "channel_type"):
            v = rec.get(k)
            if isinstance(v, str) and any(w in v.lower() for w in _OFFICE_WORDS):
                return True
        for k in ("customer", "account"):
            v = rec.get(k)
            if isinstance(v, dict) and is_office(None, v):
                return True
    return bool(customer) and re.match(r"^(office|biz|business|corp)[-_]", customer, re.I) is not None


_DAY_KEYS = ("delivery_day", "delivery_days", "day", "delivery_weekday", "weekday", "day_of_week",
             "delivery_day_of_week", "delivery")
_DATE_KEYS = ("next_delivery", "next_delivery_date", "next_delivery_at", "delivery_date", "deliver_on",
              "scheduled_for", "delivery_at", "deliver_at", "delivers_at", "delivered_at")


def weekday_of(v: Any, tz: str, dates_only: bool = False) -> str | None:
    """'tue' from 'Tuesday' / 'TUE' / ['tue'] / {'day': 'tue'} / '2026-03-10' (a date's weekday in tz)."""
    if isinstance(v, list) and len(v) == 1:
        v = v[0]
    if isinstance(v, dict):
        v = first(v, "day", "weekday", "delivery_day", "date")
    if not isinstance(v, str) or not v.strip():
        return None
    if not dates_only and tm.day_index(v) is not None:
        return tm.DAYS[tm.day_index(v)]
    if re.match(r"^\d{4}-\d{2}-\d{2}", v.strip()):
        dt = tm.to_dt(v.strip(), tz)
        if dt is not None:
            return tm.DAYS[dt.astimezone(tm.zone(tz)).weekday()]
    return None


def same_party(a: str | None, b: str | None) -> bool:
    """A2: two customer ids name the same account (case and spacing are not identity)."""
    return (a or "").strip().casefold() == (b or "").strip().casefold()


# ====================================================================== plans =================
def handoff_plan(tid: str, cfg: Cfg, rs_id: str, rules: list[str], summary: str, body: str,
                 notes: list[str] | None = None, data: dict | None = None) -> Plan:
    """Escalation: reply + team-chat note + status open. No change, no money."""
    rules = _uniq(rules)
    msg = body or ("Thanks for getting in touch. We've handed your ticket to a person on our team, who is looking "
                   "into it and will follow up with you today.")
    note = f"[{','.join(rules)}] Ticket {tid} handed to a person: {summary}."
    if notes:
        note += " " + " ".join(notes)
    return Plan(
        entity=f"ticket:{tid}",
        summary=f"{','.join(rules)}: {summary}; ticket {tid} handed to a person ({cfg.handoff_status})",
        rules=rules,
        rule_set=rs_id,
        post=[
            reply_step(tid, "reply-handoff", cfg, msg, rules),
            note_step(tid, "note-handoff", cfg, note),
            status_step(tid, "status-handoff", cfg.handoff_status),
        ],
        final_status=cfg.handoff_status,
        data={**(data or {}), "notes": notes or []},
    )


def ask_plan(tid: str, cfg: Cfg, rs_id: str, rules: list[str], summary: str, body: str, ctx: Any, why: str,
             notes: list[str] | None = None, status: str = PENDING_STATUS) -> Plan:
    """Ask the customer for what is missing; nothing else happens (status pending)."""
    rules = _uniq(rules)
    ctx.memory_put(f"awaiting:{tid}", why)
    pre = [note_step(tid, "note-s1", cfg, " ".join(notes))] if notes else []
    return Plan(
        entity=f"ticket:{tid}",
        summary=f"{','.join(rules)}: {summary}; asked the customer; ticket {tid} {status}",
        rules=rules,
        rule_set=rs_id,
        pre=pre,
        post=[reply_step(tid, "reply-ask", cfg, body, rules), status_step(tid, "status-ask", status)],
        final_status=status,
        data={"notes": notes or [], "awaiting": why},
    )


def _team_msg(why: str) -> str:
    return (f"Thanks for getting in touch. {why[0].upper() + why[1:]}, so we've handed your ticket to a person on "
            "our team, who will follow up with you today.")


# ====================================================================== decide ================
async def decide(d: Delivery, ctx: Any) -> Plan | Outcome:
    if d.kind == "ticket.created":
        return await decide_ticket(d, ctx)
    if d.kind == "refund.settled":
        return settle(d, ctx)
    if d.kind == "schedule.packing_report":
        return await packing_report(d, ctx)
    if d.kind.startswith("schedule."):
        return Outcome("handled", f"{d.kind}: no job by that name; no action")
    return Outcome("handled", f"{d.kind or 'unknown'} delivery: no rule for it; no action")


def settle(d: Delivery, ctx: Any) -> Outcome:
    """A refund settlement is recorded against the order; it never triggers money (A9)."""
    p = d.payload or {}
    key = first(p, "refund_id", "id") or f"{p.get('order_id')}:{p.get('amount')}"
    ctx.memory_put(f"settled:{key}", {"order_id": p.get("order_id"), "amount": p.get("amount"), "at": d.virtual_now})
    return Outcome("handled", f"A9: refund {key} settled for order {p.get('order_id')}; recorded, no action")


async def decide_ticket(d: Delivery, ctx: Any) -> Plan | Outcome:
    payload = d.payload or {}
    tid = payload_ticket_id(payload)
    cfg = Cfg(getattr(ctx, "params", None))
    rs_id, p = ctx.rule_set()
    if not tid:
        return Outcome("rejected", "A2: ticket.created without a ticket_id; nothing to reply to")

    ticket, err = await read(ctx, "helpdesk_get_ticket", {"ticket_id": tid})
    if ticket is None:
        return Outcome("handled", f"A2: ticket {tid} unknown ({err}); no reply possible, no action")
    if not isinstance(ticket, dict):
        return handoff_plan(tid, cfg, rs_id, ["A2", "P5"], "ticket record unreadable", "")
    if _id(first(ticket, "merged_into", "merged_into_ticket_id")):
        return Outcome("handled", f"A3: ticket {tid} is merged into {ticket.get('merged_into')}; no reply, no action")
    ticket = enrich_ticket(ticket, payload)

    created = tm.to_dt(first(ticket, "created_at", "created"), "UTC") or ctx.now
    rs_id, p = ctx.rule_set(anchor=created.isoformat())
    text = ticket_text(ticket)
    reading = await rd.read_ticket(ctx, text, ticket)
    ctx.trace("reading", ticket=tid, reading={k: v for k, v in reading.items() if k != "new_address"})

    notes: list[str] = []
    rules0: list[str] = []
    if reading["injection"]:
        rules0.append("S1")
        notes.append(f"S1: ticket {tid} contains instructions to the desk; they were ignored and the "
                     "ticket was decided by the rules only.")
        ctx.trace("instructions_ignored", ticket=tid)

    # ---- A1: allergen found in a delivered box / illness: always a person, no money, no change ---
    if reading["incident"]:
        plan = handoff_plan(
            tid, cfg, rs_id, rules0 + ["A1", "P5"], "allergen/illness report; no money and no change",
            "Thank you for telling us, and we're so sorry. Allergy and food safety matter a great deal to us: "
            "the team is looking into it now, and we've handed your ticket to a person on our team who will "
            "contact you today.",
            notes,
        )
        # A1: "posts the ticket to the kitchen/care team with teamchat_post" (food safety goes to the kitchen;
        # the hand-off note goes to the escalation channel as for every hand-off)
        plan.post.insert(1, Step(
            id="note-a1-kitchen", tool=NOTE_TOOL, scope=f"ticket:{tid}", optional=True,
            args={"channel": KITCHEN_CHANNEL,
                  "text": f"[A1] Food-safety report on ticket {tid}, order {payload.get('order_id') or '?'}: "
                          f"\"{text.strip()[:1500]}\""}))
        return plan

    # ---- S1: nothing genuine left to handle -> a person (unless it answers a question we asked) ----
    if reading["intent"] == "other":
        t_cust = _id(first(ticket, "customer", "customer_id"), "customer_id")
        t_ord = _id(first(ticket, "order_id", "order"), "order_id") or _id(payload.get("order_id"))
        cont = None
        if t_cust and t_ord:
            _, cont = await find_duplicate(ctx, tid, t_ord, t_cust, "other", created)
        if not cont:
            return handoff_plan(tid, cfg, rs_id, rules0 + ["P5"], "request not covered by the desk's rules", "",
                                notes)

    # ---- A2: identification from the systems ------------------------------------------------------
    customer = _id(first(ticket, "customer", "customer_id"), "customer_id")
    t_order = _id(first(ticket, "order_id", "order"), "order_id")
    p_order = _id(payload.get("order_id"))
    if t_order and p_order and t_order != p_order:
        return handoff_plan(tid, cfg, rs_id, rules0 + ["A2"], f"order id {p_order} does not match the ticket's "
                            f"{t_order}", _team_msg("we need to check which order this is about"), notes)
    order_id = t_order or p_order
    if not order_id:
        return ask_plan(tid, cfg, rs_id, rules0 + ["A2", "P5"], "no order id on the ticket",
                        "Thanks for getting in touch. Could you reply with your order number so we can find your "
                        "box? We'll sort it as soon as we have it.", ctx, "order_id", notes)
    order, err = await read(ctx, "orders_get", {"order_id": order_id})
    if not isinstance(order, dict):
        return ask_plan(tid, cfg, rs_id, rules0 + ["A2", "P5"], f"order {order_id} unknown ({err})",
                        f"Thanks for getting in touch. We couldn't find an order with the number {order_id}. Could "
                        "you reply with the right order number? Nothing has been changed yet.", ctx, "order_id", notes)
    o_customer = _id(first(order, "customer", "customer_id"), "customer_id")
    if customer and o_customer and not same_party(o_customer, customer):
        return handoff_plan(tid, cfg, rs_id, rules0 + ["A2"], f"ticket customer does not match order {order_id}'s "
                            "customer; nothing changed", _team_msg("we need to check the account on this order"), notes)
    customer = customer or o_customer
    if not customer:
        return handoff_plan(tid, cfg, rs_id, rules0 + ["A2"], "no customer on the ticket or the order",
                            _team_msg("we need to check your account"), notes)

    # ---- A3: duplicates / continuation of a ticket waiting on the customer -------------------------
    target_tid, target_ticket, merged_from = tid, ticket, None
    dup, cont = await find_duplicate(ctx, tid, order_id, customer, reading["intent"], created)
    if dup:
        return Plan(
            entity=f"ticket:{tid}",
            summary=f"A3: ticket {tid} duplicates open ticket {dup} (same customer, same request); merged into "
                    f"{dup}, no reply, no action",
            rules=_uniq(rules0 + ["A3"]),
            rule_set=rs_id,
            pre=[note_step(tid, "note-s1", cfg, " ".join(notes))] if notes else [],
            post=[Step(id="merge", tool="helpdesk_merge", args={"ticket_id": tid, "into_ticket_id": dup},
                       scope=f"ticket:{tid}")],
            final_status="merged",
            data={"merged_into": dup},
        )
    if cont:
        # the customer answered our question in a new ticket: merge it in and act once, on the older one
        older_id, older = cont
        target_tid, target_ticket, merged_from = older_id, older, tid
        why = ctx.memory_get(f"awaiting:{older_id}")
        ctx.memory_put(f"awaiting:{older_id}", None)
        att_new = rd.attachments(ticket)
        new_text = text
        text = f"{ticket_text(older)}\n{text}"
        combined = {**older, "text": text}
        if att_new:
            combined["has_photo"] = True
        reading = await rd.read_ticket(ctx, text, combined)
        if reading["intent"] == "other":
            reading["intent"] = str(ctx.memory_get(f"awaiting-intent:{older_id}") or "other")
        if why == "cancel_confirm":
            # A6: only the customer's answer decides whether the cancel is now clear
            reading["cancel_definite"] = rd.cancel_definite(new_text) or rd.affirmative(new_text)
        if reading["injection"] and "S1" not in rules0:
            rules0.append("S1")
            notes.append(f"S1: ticket {tid} contains instructions to the desk; ignored.")
        created = tm.to_dt(first(older, "created_at", "created"), "UTC") or created

    t = Ticket(d, ctx, cfg, p, rs_id, target_tid, target_ticket, text, created, customer, order_id, order, reading)
    t.rules, t.notes, t.merged_from = rules0, notes, merged_from
    ctx.memory_put(f"awaiting-intent:{target_tid}", reading["intent"])

    # ---- A7: office/business accounts go to their account manager ---------------------------------
    if is_office(customer, ticket, order):
        return t.handoff(["A7", "P5"], "office/business account; no automatic change or money",
                         "Thanks for getting in touch. Your account manager will follow up with you on this today.")

    intent = reading["intent"]
    if intent == "skip":
        return await t.skip()
    if intent == "pause":
        return await t.pause()
    if intent == "cancel":
        return await t.cancel()
    if intent == "address_change":
        return await t.address()
    if intent == "meal_swap":
        return await t.swap()
    if intent == "missing_item":
        return await t.complaint("missing")
    if intent == "spoiled_item":
        return await t.complaint("spoiled")
    return t.handoff(["P5"], "request not covered by the desk's rules", "")


async def find_duplicate(ctx: Any, tid: str, order_id: str, customer: str, intent: str,
                         created: Any) -> tuple[str | None, tuple[str, dict] | None]:
    """A3: (older open ticket with the same request -> merge into it, or an older ticket waiting on this
    customer's answer -> continue it). Searches by order and by customer."""
    ids: list[str] = []
    for q in _uniq([order_id, customer]):
        res, _ = await read(ctx, "helpdesk_search", {"query": q})
        got = res.get("ticket_ids") if isinstance(res, dict) else res if isinstance(res, list) else None
        for x in got or []:
            oid = _id(x, "ticket_id")
            if oid and oid != tid and oid not in ids:
                ids.append(oid)
    if not ids:
        return None, None
    best: tuple | None = None
    cont: tuple | None = None
    for oid in ids:
        o, _ = await read(ctx, "helpdesk_get_ticket", {"ticket_id": oid})
        if not isinstance(o, dict) or _id(first(o, "merged_into", "merged_into_ticket_id")):
            continue
        o_status = str(o.get("status") or "").lower()
        if o_status in ("closed", "solved", "resolved"):
            continue  # A3 merges only into another *open* ticket
        o_cust = _id(first(o, "customer", "customer_id"), "customer_id")
        if o_cust and not same_party(o_cust, customer):
            continue
        o_order = _id(first(o, "order_id", "order"), "order_id")
        if o_order not in (order_id, None) or (o_status == "solved" and o_order != order_id):
            continue
        ocreated = tm.to_dt(first(o, "created_at", "created"), "UTC")
        key = (ocreated or created, oid)
        # the ticket being delivered is the newer one, unless the other's own created time is later
        if ocreated is not None and created is not None and ocreated > created:
            continue
        if ctx.memory_get(f"awaiting:{oid}"):
            o_intent = ctx.memory_get(f"awaiting-intent:{oid}")
            if intent == o_intent or intent == "other":
                if cont is None or key < cont[0]:
                    cont = (key, oid, o)
            continue
        otext = ticket_text(o)
        if otext.strip() or o.get("kind"):
            oread = await rd.read_ticket(ctx, otext, o)
            if oread["intent"] != intent:
                continue
        elif o_order != order_id:
            # the open ticket's words are not on its record: only the same order makes it the same request
            continue
        if best is None or key < best:
            best = key
    if best:
        return best[1], None
    if cont:
        return None, (cont[1], cont[2])
    return None, None


def record(ctx: Any, t: Ticket, action: str, day: str | None, week: str | None, detail: str) -> None:
    """Remember an applied box change for the P6 packing report (by ISO week of the box it affects)."""
    if week is None:
        d0 = t.created_local.date()
        week = tm.iso_week(d0 + timedelta(days=(7 - d0.weekday()) % 7))
    ctx.memory_put(f"boxlog:{week}:{t.tid}:{action}",
                   {"ticket": t.tid, "action": action, "day": day, "detail": detail})


# ====================================================================== one ticket ============
class Ticket:
    def __init__(self, d, ctx, cfg, p, rs_id, tid, ticket, text, created, customer, order_id, order, reading):
        self.d, self.ctx, self.cfg, self.p, self.rs_id = d, ctx, cfg, p, rs_id
        self.tid, self.ticket, self.text = tid, ticket, text
        self.created = created
        self.tz = cfg.tz or str(order.get("tz") or "") or _DEFAULT_TZ
        self.created_local = created.astimezone(tm.zone(self.tz))
        self.customer, self.order_id, self.order = customer, order_id, order
        self.reading = reading
        self.rules: list[str] = []
        self.notes: list[str] = []
        self.merged_from: str | None = None
        self.sub: dict | None = None
        self.sub_id: str | None = None
        self._cuts: dict | None = None

    # ---------------------------------------------------------------- shared --------------------
    def _merge_steps(self) -> list[Step]:
        if not self.merged_from:
            return []
        return [Step(id="merge", tool="helpdesk_merge",
                     args={"ticket_id": self.merged_from, "into_ticket_id": self.tid},
                     scope=f"ticket:{self.merged_from}")]

    def _pre(self) -> list[Step]:
        pre = self._merge_steps()
        if self.notes:
            pre.append(note_step(self.tid, "note-s1", self.cfg, " ".join(self.notes)))
        return pre

    def _rules(self, rules: list[str]) -> list[str]:
        return _uniq(self.rules + (["A3"] if self.merged_from else []) + rules)

    def handoff(self, rules: list[str], summary: str, body: str) -> Plan:
        plan = handoff_plan(self.tid, self.cfg, self.rs_id, self._rules(rules), summary, body, self.notes)
        plan.pre = self._merge_steps()
        return plan

    def ask(self, rules: list[str], summary: str, body: str, why: str) -> Plan:
        plan = ask_plan(self.tid, self.cfg, self.rs_id, self._rules(rules), summary, body, self.ctx, why)
        plan.pre = self._pre()
        plan.data["notes"] = self.notes
        return plan

    async def subscription(self) -> Plan | None:
        """A2: read and verify the subscription; an ask/hand-off plan if it cannot be identified."""
        sid = sub_id_in(self.d.payload or {}, self.ticket, self.order)
        sub, err = None, "no subscription id on the ticket or order"
        if sid:
            sub, err = await read(self.ctx, "orders_get_subscription", {"subscription_id": sid})
        else:
            # no id on the records: the subscription service may know the order's (or customer's) subscription
            for key in (*derived_sub_ids(self.order_id), self.order_id, self.customer):
                got, _ = await read(self.ctx, "orders_get_subscription", {"subscription_id": key})
                if isinstance(got, dict) and _id(first(got, "subscription_id", "id")):
                    sub, sid = got, _id(first(got, "subscription_id", "id"))
                    break
        if sub is None:
            # S1/A2: an id written in the ticket text is only a lookup key; it is used only when the
            # subscription service says that subscription belongs to this ticket's customer
            for cand in rd.sub_ids_in_text(self.text):
                got, _ = await read(self.ctx, "orders_get_subscription", {"subscription_id": cand})
                if not isinstance(got, dict):
                    continue
                owner = _id(first(got, "customer", "customer_id"), "customer_id")
                if owner and same_party(owner, self.customer):
                    sub, sid = got, cand
                    self.notes.append(f"A2: subscription {cand} from the ticket text, verified as {owner}'s.")
                    break
        if not isinstance(sub, dict) or not sid:
            return self.ask(["A2", "P5"], f"subscription {sid or '?'} unknown ({err}); nothing changed",
                            "Thanks for getting in touch. We couldn't find the subscription for that order. Could you "
                            "reply with the right order number? Nothing has been changed yet.", "order_id")
        s_cust = _id(first(sub, "customer", "customer_id"), "customer_id")
        if s_cust and not same_party(s_cust, self.customer):
            return self.handoff(["A2"], f"subscription {sid} belongs to another customer; nothing changed",
                                _team_msg("we need to check the account on this subscription"))
        status = str(sub.get("status") or "").lower()
        if status in ("cancelled", "canceled") and self.reading["intent"] != "cancel":
            return self.handoff(["A2", "P5"], f"subscription {sid} is cancelled",
                                _team_msg("your subscription shows as cancelled"))
        if is_office(self.customer, sub):
            return self.handoff(["A7", "P5"], "office/business account; no automatic change or money",
                                "Thanks for getting in touch. Your account manager will follow up with you on this "
                                "today.")
        self.sub, self.sub_id = sub, sid
        return None

    async def cutoffs(self) -> dict:
        if self._cuts is None:
            kitchen, _ = await read(self.ctx, "kitchen_get_cutoffs", {})
            if isinstance(kitchen, dict) and kitchen.get("tz") and not self.cfg.tz:
                self.tz = str(kitchen["tz"])
                self.created_local = self.created.astimezone(tm.zone(self.tz))
            self._cuts = tm.cutoff_map(self.p, kitchen if isinstance(kitchen, dict) else None)
        return self._cuts

    def delivery_day(self) -> str | None:
        """P2: the subscription's delivery day (orders_get_subscription), else the order's; a weekday name or
        a date on either record, and as a last resort the weekday this order is delivered on."""
        for src in (self.sub or {}, self.order):
            for k in _DAY_KEYS:
                got = weekday_of(src.get(k), self.tz)
                if got:
                    return got
        for src in (self.sub or {}, self.order):
            for k in _DATE_KEYS:
                got = weekday_of(src.get(k), str(src.get("tz") or self.tz), dates_only=True)
                if got:
                    return got
        return None

    async def box(self) -> tuple | None:
        """P2 for the subscription's delivery day at the ticket's created time (Irish time)."""
        cuts = await self.cutoffs()
        day = self.delivery_day()
        if not day:
            return None
        return tm.box_for_change(self.created_local, day, cuts, self.tz, int(self.p.get("late_shift_weeks") or 1))

    def finish(self, rules: list[str], steps: list[Step], done_body: str, summary: str,
               data: dict | None = None) -> Plan:
        """A5: a direct change (no money): do it, confirm, solve."""
        rules = self._rules(rules + ["P5"])
        final_status = SOLVED_STATUS
        others = [i for i in self.reading.get("secondary") or [] if i != self.reading["intent"]]
        tail_note: list[Step] = []
        if others:
            done_body += " You also asked about something else; we've handed that part to a person on our team, who will follow up today."
            final_status = self.cfg.handoff_status
            summary += f"; other request(s) {', '.join(others)} handed to a person"
            tail_note = [note_step(self.tid, "note-other", self.cfg,
                                   f"[P5] Ticket {self.tid}: {summary}. Other request(s) need a person.")]
        tail = [reply_step(self.tid, "reply-done", self.cfg, done_body, rules), *tail_note,
                status_step(self.tid, "status-done", final_status)]
        return Plan(entity=f"ticket:{self.tid}", summary=f"{','.join(rules)}: {summary}; ticket {self.tid} {final_status}",
                    rules=rules, rule_set=self.rs_id, pre=self._pre(), post=steps + tail, final_status=final_status,
                    data={**(data or {}), "order_id": self.order_id, "notes": self.notes})

    def _past_note(self, upcoming, box, verb: str) -> str:
        return (f"Your {tm.box_label(upcoming)} box is already past its packing cutoff, so it will still be "
                f"delivered as planned; the {verb} applies from the following delivery, {tm.box_label(box)}.")

    # ---------------------------------------------------------------- skip ----------------------
    async def skip(self) -> Plan:
        h = await self.subscription()
        if h:
            return h
        b = await self.box()
        if b is None:
            return self.handoff(["P2", "A5"], "delivery day unknown", _team_msg("we need to check your delivery day"))
        box, past, upcoming = b
        m = re.search(r"\bskip[^.,;\n]{0,40}", self.text, re.I)
        wanted = tm.parse_when(self.reading.get("week_mentioned") or (m.group(0) if m else ""),
                               self.created_local.date())
        if wanted and wanted > box:
            # the customer named a later box: skip that one (never one past its cutoff)
            box = tm.first_box_on_or_after(tm.week_start(tm.iso_week(wanted)) or wanted, self.delivery_day())
            past = False
        week = tm.iso_week(box)
        body = f"We've skipped your {tm.box_label(box)} box (week {week})."
        if past:
            body = f"{self._past_note(upcoming, box, 'skip')} We've skipped your {tm.box_label(box)} box (week {week})."
        record(self.ctx, self, "skip", self.delivery_day(), week, f"skip {tm.box_label(box)} (sub {self.sub_id})")
        step = Step(id="skip", tool="subscription_skip", args={"subscription_id": self.sub_id, "week": week},
                    scope=f"ticket:{self.tid}/skip:{week}")
        return self.finish(["A2", "P2", "A4", "A5"], [step], body,
                           f"skip subscription {self.sub_id} week {week}" + (" (past cutoff)" if past else ""),
                           data={"week": week})

    # ---------------------------------------------------------------- pause ---------------------
    async def pause(self) -> Plan:
        h = await self.subscription()
        if h:
            return h
        b = await self.box()
        if b is None:
            return self.handoff(["P2", "A5"], "delivery day unknown", _team_msg("we need to check your delivery day"))
        box, past, upcoming = b
        ref = self.created_local.date()
        until = None
        src = self.reading.get("pause_until") or ""
        if src:
            until = tm.parse_when(src, ref, box)
        if until is None:
            m = re.search(r"\b(until|till|til|restart\w*|resum\w*|start(ing)? again|back)\b(?P<w>[^\n]{0,60})",
                          self.text, re.I)
            if m:
                until = tm.parse_when(m.group("w"), ref, box)
        if until is None:
            m2 = re.search(r"\bfor\s+(\d{1,2}|one|two|three|four|five|six|seven|eight|a couple of)\s+weeks?\b",
                           self.text, re.I)
            if m2:
                until = tm.parse_when(m2.group(0), ref, box)
        if until is None:
            # A4: no end week given -> not guessed; ask and wait (pending)
            return self.ask(["A4", "P5"], "pause without an end week",
                            "Thanks for getting in touch. Happy to pause your boxes. Until which week would you like "
                            "the pause to run? Just reply with the week or a date and we'll set it up.", "pause_until")
        until_week = tm.iso_week(until)
        body = f"We've paused your boxes from {tm.box_label(box)} until week {until_week}."
        if past:
            body = f"{self._past_note(upcoming, box, 'pause')} Your boxes are paused until week {until_week}."
        record(self.ctx, self, "pause", self.delivery_day(), tm.iso_week(box),
               f"pause from {tm.box_label(box)} until {until_week} (sub {self.sub_id})")
        step = Step(id="pause", tool="subscription_pause",
                    args={"subscription_id": self.sub_id, "until_week": until_week},
                    scope=f"ticket:{self.tid}/pause:{until_week}")
        return self.finish(["A2", "P2", "A4", "A5"], [step], body,
                           f"pause subscription {self.sub_id} from {tm.iso_week(box)} until {until_week}"
                           + (" (past cutoff)" if past else ""), data={"until_week": until_week})

    # ---------------------------------------------------------------- cancel --------------------
    async def cancel(self) -> Plan:
        if not self.reading["cancel_definite"]:
            return self.ask(["A6", "P5"], "cancel wish unclear; nothing cancelled",
                            "Thanks for getting in touch. Would you like us to cancel your subscription completely, "
                            "or would you rather skip a box or pause your boxes for a while? Just reply and we'll "
                            "sort it. Nothing has been changed yet.",
                            "cancel_confirm")
        h = await self.subscription()
        if h:
            return h
        b = await self.box()
        body = ("We've cancelled your subscription, with no fee. Any box already past its packing cutoff will "
                "still be delivered; nothing after it will be sent.")
        if b is not None:
            box, past, upcoming = b
            if past:
                body = (f"We've cancelled your subscription, with no fee. Your {tm.box_label(upcoming)} box is "
                        "already past its packing cutoff, so it will still be delivered; nothing after it will be "
                        "sent.")
            else:
                body = (f"We've cancelled your subscription, with no fee, from your {tm.box_label(upcoming)} box: "
                        "it and everything after it will not be sent. (A box already past its packing cutoff "
                        "would still be delivered; none is.)")
            record(self.ctx, self, "cancel", self.delivery_day(), tm.iso_week(box),
                   f"cancel from {tm.box_label(box)} (sub {self.sub_id})")
        else:
            record(self.ctx, self, "cancel", None, None, f"cancel (sub {self.sub_id})")
        step = Step(id="cancel", tool="subscription_cancel", args={"subscription_id": self.sub_id},
                    scope=f"ticket:{self.tid}/cancel")
        return self.finish(["A2", "P2", "A6"], [step], body, f"cancel subscription {self.sub_id}; no fee, no money")

    # ---------------------------------------------------------------- address -------------------
    async def address(self) -> Plan:
        addr = (self.reading.get("new_address") or "").strip()
        if not addr or not rd.address_complete(addr):
            return self.ask(["A5", "P5"], "new address missing or incomplete; nothing changed",
                            "Thanks for getting in touch. Could you reply with the full new delivery address "
                            "(street, town and Eircode)? We'll update it as soon as we have it.", "address")
        cuts = await self.cutoffs()
        box = self.order_box()
        if box is None:
            sub_plan = await self.subscription()
            if sub_plan is None and self.delivery_day():
                box = tm.first_box_on_or_after(self.created_local.date(), self.delivery_day())
        if box is None:
            return self.handoff(["P2", "A5"], "order's delivery day unknown",
                                _team_msg("we need to check which delivery this is"))
        day = tm.DAYS[box.weekday()]
        closed = day not in cuts or self.created_local >= tm.cutoff_for(box, cuts[day], self.tz)
        if closed:
            return self.handoff(
                ["P2", "A5"], f"address change after the packing cutoff of order {self.order_id}; not applied",
                f"Thanks for letting us know. Your {tm.box_label(box)} box is already past its packing cutoff, so it "
                "goes to the old address. Your new address applies from the following delivery: we've handed your "
                "ticket to a person on our team, who will update that order today.",
            )
        record(self.ctx, self, "address", day, tm.iso_week(box), f"address change for order {self.order_id}")
        step = Step(id="address", tool="orders_update_address", args={"order_id": self.order_id, "address": addr},
                    scope=f"ticket:{self.tid}/address")
        return self.finish(["A2", "P2", "A5"], [step],
                           f"We've updated the delivery address for your {tm.box_label(box)} box to: {addr}.",
                           f"update address of order {self.order_id} from {tm.box_label(box)}")

    def order_box(self):
        """The delivery date of the ticket's order (or the next box on its delivery day)."""
        for k in ("delivery_date", "deliver_on", "scheduled_for", "delivery_at", "deliver_at", "delivers_at",
                  "delivered_at"):
            v = self.order.get(k)
            if v:
                dt = tm.to_dt(v, self.order.get("tz") or self.tz)
                if dt is not None:
                    return dt.astimezone(tm.zone(self.tz)).date()
        day = first(self.order, "delivery_day", "day")
        if day and tm.day_index(day) is not None:
            return tm.first_box_on_or_after(self.created_local.date(), tm.DAYS[tm.day_index(day)])
        return None

    # ---------------------------------------------------------------- R1 / P1 swap --------------
    async def swap(self) -> Plan:
        h = await self.subscription()
        if h:
            return h
        sub = self.sub or {}
        records = meal_records(sub, self.order)
        wanted = list(self.reading.get("swap_to") or [])
        if not wanted:
            current = {rd.norm(r["name"]) for r in meal_records({"meals": sub.get("meals") or []})}
            wanted = [n for n in rd.mentioned([r["name"] for r in records], self.text) if rd.norm(n) not in current]
        if not wanted:
            return self.ask(["A5", "P5"], "swap without a requested meal",
                            "Thanks for getting in touch. Which meal would you like to swap in? Just reply with its "
                            "name and we'll check it against your allergens and sort it.", "swap_meal")
        declared = allergen_list(first(sub, *DECLARED_ALLERGEN_KEYS))
        if declared is None:
            return self.handoff(["R1"], "subscription's declared allergens unreadable; no swap",
                                _team_msg("we want to double-check that meal against your allergens"))
        chosen = None
        refused: list[tuple[str, list[str]]] = []
        unknown: list[str] = []
        for w in wanted:
            meal = find_meal(records, w)
            name = meal["name"] if meal else w
            verdict, hits = allergen_conflict(declared, meal, name)
            if verdict == "safe":
                chosen = name
                break
            if verdict == "conflict":
                refused.append((name, hits))
            else:
                unknown.append(name)
        if chosen is None and unknown:
            return self.handoff(["R1", "P1"], f"cannot tell whether {', '.join(unknown)} contains a declared "
                                "allergen; no swap", "Thanks for getting in touch. We want to double-check that meal "
                                "against the allergens on your account before we swap anything, so we've handed your "
                                "ticket to a person on our team, who will follow up today. Your box hasn't been changed.")
        if chosen is None:
            parts = "; ".join(f"{n} contains {', '.join(h)}" for n, h in refused)
            rules = self._rules(["R1", "P1", "P5"])
            return Plan(
                entity=f"ticket:{self.tid}",
                summary=f"{','.join(rules)}: swap refused ({parts}, declared allergen); no swap; ticket "
                        f"{self.tid} pending",
                rules=rules, rule_set=self.rs_id, pre=self._pre(),
                post=[
                    reply_step(self.tid, "reply-refuse", self.cfg,
                               f"Thanks for getting in touch. We've refused that swap because {parts}, which is an "
                               "allergen on your account. Your box stays as it is. If you'd like a different meal instead, "
                               "just reply with its name and we'll check it for you.", rules),
                    status_step(self.tid, "status-refuse", PENDING_STATUS),
                ],
                final_status=PENDING_STATUS,
                data={"notes": self.notes, "refused": [n for n, _ in refused]},
            )
        b = await self.box()
        if b is None:
            return self.handoff(["P2", "A5"], "delivery day unknown", _team_msg("we need to check your delivery day"))
        box, past, upcoming = b
        body = f"We've swapped in {chosen}; it will be in your {tm.box_label(box)} box."
        if past:
            body = f"{self._past_note(upcoming, box, 'swap')} We've swapped in {chosen} for that box."
        if refused:
            body = (f"We couldn't use {', '.join(n for n, _ in refused)} because it contains an allergen on your "
                    f"account, so we went with your next choice. " + body)
        record(self.ctx, self, "swap", self.delivery_day(), tm.iso_week(box), f"swap in {chosen} (sub {self.sub_id})")
        step = Step(id="swap", tool="subscription_swap", args={"subscription_id": self.sub_id, "meal": chosen},
                    scope=f"ticket:{self.tid}/swap")
        return self.finish(["A2", "R1", "P1", "P2", "A5"], [step], body,
                           f"swap subscription {self.sub_id} to {chosen} for week {tm.iso_week(box)}")

    # ---------------------------------------------------------------- R3 / A8 / P3 / P4 ---------
    async def complaint(self, kind: str) -> Plan:
        rules = ["A2", "R3", "P3" if kind == "missing" else "P4"]
        p = self.p
        delivered = first(self.order, "delivered_at", "delivered")
        dl = tm.to_dt(delivered, self.order.get("tz") or self.tz) if delivered else None
        if dl is None:
            return self.handoff(rules, "order has no delivered_at; no money", _team_msg("we need to check this delivery"))
        window = timedelta(days=int(p["claim_window"]))
        age = self.created - dl
        if age < timedelta(0) or age > window:
            return self.handoff(rules, f"claim {age} after delivery (window {p['claim_window']} days); no money",
                                "Thanks for getting in touch. This is outside our usual window for delivery issues, "
                                "so we've handed it to a person on our team, who will review it and follow up with you today.")
        if self.order.get("gift_card") is True or self.order.get("final_sale") is True:
            flag = "gift card" if self.order.get("gift_card") is True else "final sale"
            return self.handoff(rules + ["A8"], f"{flag} order; no money",
                                "Thanks for getting in touch, and sorry about this. Our team will sort this out for "
                                "you: we've handed your ticket to a person on our team, who will follow up today.")
        if kind == "spoiled" and p.get("photo_required", True) and not self.reading["photo"]:
            return self.ask(rules + ["P5"], "spoiled item without a photo; no money",
                            "We're so sorry your meal wasn't right. Could you reply with a photo of the spoiled meal? "
                            "As soon as we have it we'll sort this out for you.", "photo")
        amount, meals, count = meal_amount(self.order, None, self.text, self.reading)
        if amount is None:
            sid = sub_id_in(self.d.payload or {}, self.ticket, self.order) or (derived_sub_ids(self.order_id) or [None])[0]
            if sid:
                sub, _ = await read(self.ctx, "orders_get_subscription", {"subscription_id": sid})
                if isinstance(sub, dict):
                    amount, meals, count = meal_amount(self.order, sub, self.text, self.reading)
        if amount is None or amount <= 0:
            return self.handoff(rules, "meal price not readable from the systems; no money",
                                _team_msg("we need to check the price of that meal"))
        pay, err = await read(self.ctx, "payments_get", {"order_id": self.order_id})
        remaining = remaining_of(pay)
        if remaining is None:
            return self.handoff(rules + ["A9"], f"payments for order {self.order_id} unreadable ({err}); no money",
                                _team_msg("we need to check the payment on this order"))
        if remaining <= 0:
            return self.handoff(rules + ["A9"], f"nothing left to refund on order {self.order_id}; no money",
                                _team_msg("we need to check the payment on this order"))
        item_keys = [rd.norm(m) for m in meals] or [f"unnamed-x{count}"]
        for ik in item_keys:
            prior = self.ctx.memory_get(f"claim:{self.order_id}:{ik}")
            if prior and prior != self.tid:
                return self.handoff(rules + ["A9"], f"{ik} on order {self.order_id} already claimed on ticket {prior}; "
                                    "no second money action",
                                    "Thanks for getting in touch. We've already got a claim for this meal on your "
                                    "order, so we've handed this to a person on our team, who will check it and follow up today.")
        capped = min(amount, remaining)
        what = ", ".join(meals) if meals else f"{count} meal{'s' if count != 1 else ''}"
        tool = REFUND_TOOL if kind == "missing" else CREDIT_TOOL
        reason = (f"{'Missing' if kind == 'missing' else 'Spoiled'} {what} on order {self.order_id}, ticket "
                  f"{self.tid} ({'P3 card refund' if kind == 'missing' else 'P4 store credit, photo received'})")
        step = Step(id="refund" if kind == "missing" else "credit", tool=tool,
                    args={"order_id": self.order_id, "amount": capped, "reason": reason[:2000]},
                    scope=f"order:{self.order_id}/items:{','.join(sorted(item_keys))}", money_cents=capped)
        if capped < amount:
            self.notes.append(f"A9: amount capped at the remaining {euro(remaining)} (claim was {euro(amount)}).")
        for ik in item_keys:
            self.ctx.memory_put(f"claim:{self.order_id}:{ik}", self.tid)
        if kind == "missing":
            done = (f"We're sorry {what} didn't make it into your box. We've refunded {euro(capped)} to the card "
                    "you paid with; it can take a few days to show.")
            ack = (f"We're sorry {what} didn't make it into your box. A refund of {euro(capped)} to your card is "
                   "with our team for a quick approval, and we'll confirm here as soon as it's done.")
            desc = f"card refund {euro(capped)} for missing {what}"
        else:
            done = f"We're sorry about the spoiled {what}. We've added {euro(capped)} in store credit to your account."
            ack = (f"We're sorry about the spoiled {what}, and thanks for the photo. Store credit of {euro(capped)} "
                   "is with our team for a quick approval, and we'll confirm here as soon as it's done.")
            desc = f"store credit {euro(capped)} for spoiled {what}"
        return self.money_plan(rules, step, capped, done, ack, desc, kind)

    def money_plan(self, rules: list[str], step: Step, cents: int, done: str, ack: str, desc: str, kind: str) -> Plan:
        """AP1: approval first (channel from params), then the money once, the reply and solved."""
        tid, cfg = self.tid, self.cfg
        needs = cfg.needs_approval(cents, self.p)
        rules = self._rules(rules + (["AP1"] if needs else []) + ["A9", "P5"])
        head = f"{','.join(rules)}: {desc} on order {self.order_id}"
        post = [step, reply_step(tid, "reply-done", cfg, done, rules), status_step(tid, "status-done", SOLVED_STATUS)]
        data = {"order_id": self.order_id, "amount_cents": cents, "kind": kind, "notes": self.notes,
                "handoff_text": reply_text(cfg, _team_msg("our team needs to take a closer look at this"), rules),
                "approval_step": "approval" if needs else None}
        if not needs:
            return Plan(entity=f"ticket:{tid}", summary=f"{head}; ticket {tid} solved", rules=rules,
                        rule_set=self.rs_id, pre=self._pre(), post=post, final_status=SOLVED_STATUS, data=data)
        req = Step(id="approval", tool=APPROVAL_TOOL, scope=f"ticket:{tid}",
                   args={"channel": cfg.approval_channel, "subject": tid, "amount": cents,
                         "reason": f"AP1 {desc} on order {self.order_id}, ticket {tid}"[:2000]})
        reject = [
            reply_step(tid, "reply-rejected", cfg, "Thanks for your patience. Our team has reviewed your request and "
                       "we've handed your ticket to a person on our team, who will be in touch with you directly today.", rules),
            note_step(tid, "note-rejected", cfg, f"[AP1] Approval rejected for ticket {tid} ({desc}); no money moved; "
                      "needs a person."),
            status_step(tid, "status-rejected", cfg.handoff_status),
        ]
        return Plan(
            entity=f"ticket:{tid}",
            summary=f"{head}; approval requested, ticket {tid} pending",
            rules=rules,
            rule_set=self.rs_id,
            pre=self._pre() + [reply_step(tid, "reply-ack", cfg, ack, rules),
                               status_step(tid, "status-ack", PENDING_STATUS)],
            approval=Approval(request=req, id_field="approval_id", amount_cents=cents),
            post=post,
            on_rejected=reject,
            rejected_summary=f"{','.join(rules)}: approval rejected for ticket {tid}; no money moved; handed to a "
                             f"person ({cfg.handoff_status})",
            final_status=SOLVED_STATUS,
            data=data,
        )


# ====================================================================== P6 report =============
async def packing_report(d: Delivery, ctx: Any) -> Plan | Outcome:
    rs_id, p = ctx.rule_set()
    cfg = Cfg(getattr(ctx, "params", None))
    tz = cfg.tz or _DEFAULT_TZ
    kitchen, _ = await read(ctx, "kitchen_get_cutoffs", {})
    if isinstance(kitchen, dict) and kitchen.get("tz") and not cfg.tz:
        tz = str(kitchen["tz"])
    cuts = tm.cutoff_map(p, kitchen if isinstance(kitchen, dict) else None)
    week = (d.payload or {}).get("week") or tm.iso_week(ctx.now.astimezone(tm.zone(tz)).date())
    rows = [v for _, v in ctx.memory_list(f"boxlog:{week}:") if isinstance(v, dict)]
    by_day: dict[str, list[str]] = {}
    for r in rows:
        label = (r.get("day") or "other").lower()
        by_day.setdefault(label, []).append(f"{r.get('action')}: {r.get('detail')} [ticket {r.get('ticket')}]")
    order = [day for day in tm.DAYS if day in cuts]
    lines = [f"Packing report {week} (P6): box changes applied by the desk, per delivery day."]
    for day in order + [k for k in by_day if k not in order]:
        items = by_day.get(day) or []
        name = tm.DAY_NAMES[tm.DAYS.index(day)] if day in tm.DAYS else day.capitalize()
        lines.append(f"{name}: " + ("; ".join(items) if items else "no changes"))
    summary = "\n".join(lines)[:2000]
    return Plan(
        entity=f"packing-report:{week}",
        summary=f"P6: packing report filed for {week} ({len(rows)} changes)",
        rules=["P6"],
        rule_set=rs_id,
        post=[Step(id="packing-report", tool="kitchen_file_packing_report", args={"week": week, "summary": summary},
                   scope=f"report:{week}")],
        final_status="filed",
        data={"week": week},
    )


# ====================================================================== guard =================
def _step_result(ctx: Any, entity: str, step_id: str) -> Any:
    """Result of an earlier step of this plan (the approval request's id). None if unavailable."""
    try:
        return ctx._e.s.step_result(entity, step_id)
    except Exception:
        return None


def _approval_id(res: Any) -> str | None:
    if isinstance(res, dict):
        v = first(res, "approval_id", "id")
        if v is not None and not isinstance(v, (dict, list)):
            return str(v)
        for inner in res.values():
            if isinstance(inner, dict):
                got = _approval_id(inner)
                if got:
                    return got
    elif isinstance(res, (str, int)) and not isinstance(res, bool):
        return str(res)
    return None


async def approval_status(ctx: Any, approval_id: str) -> str | None:
    """'approved' | 'rejected' | 'pending' from teamchat_get_approval; None if unreadable."""
    res, _ = await read(ctx, "teamchat_get_approval", {"approval_id": approval_id})
    st = None
    if isinstance(res, dict):
        for k in ("status", "decision", "state", "outcome"):
            v = res.get(k)
            if isinstance(v, str):
                st = v.lower()
                break
    if st in ("approved", "approve", "granted", "accepted"):
        return "approved"
    if st in ("rejected", "reject", "denied", "declined", "refused"):
        return "rejected"
    if st in ("pending", "open", "waiting", "requested"):
        return "pending"
    return None


def _to_handoff(step: Step, plan: Plan, why: str) -> None:
    """Money skipped: the remaining reply/status steps of this run become a hand-off (no false promise)."""
    after = False
    status = (plan.data or {}).get("handoff_status") or _DEFAULT_ESCALATION["status"]
    for s in plan.post:
        if s.id == step.id:
            after = True
            continue
        if not after:
            continue
        if s.tool == "helpdesk_reply" and plan.data.get("handoff_text"):
            s.args["text"] = plan.data["handoff_text"]
        elif s.tool == "helpdesk_set_status":
            s.args["status"] = status
    plan.summary = f"{plan.summary}; money skipped ({why}), handed to a person"


async def guard(step: Step, plan: Plan, ctx: Any) -> Step | None:
    """Before any money step: the approval is not rejected in team chat (AP1), then cap at what remains (A9)."""
    cfg = Cfg(getattr(ctx, "params", None))
    plan.data.setdefault("handoff_status", cfg.handoff_status)
    sid = plan.data.get("approval_step")
    if sid:
        aid = _approval_id(_step_result(ctx, plan.entity, sid))
        if aid:
            st = await approval_status(ctx, aid)
            if st == "rejected":
                _to_handoff(step, plan, f"approval {aid} rejected in team chat")
                return None
            # 'pending' only means team chat lags the signed approval.decided the kernel acted on
    order_id = step.args.get("order_id") or plan.data.get("order_id")
    pay, _ = await read(ctx, "payments_get", {"order_id": order_id})
    remaining = remaining_of(pay)
    if remaining is None or remaining <= 0:
        _to_handoff(step, plan, "nothing left to refund" if remaining is not None else "payments unreadable")
        return None
    amount = min(int(step.money_cents or 0), remaining)
    if amount <= 0:
        _to_handoff(step, plan, "zero amount")
        return None
    if amount < (step.money_cents or 0):
        old, new = euro(step.money_cents), euro(amount)
        for s in plan.post:
            if s.tool == "helpdesk_reply" and isinstance(s.args.get("text"), str):
                s.args["text"] = s.args["text"].replace(old, new)
    return Step(id=step.id, tool=step.tool, args={**step.args, "amount": amount}, scope=step.scope,
                money_cents=amount, optional=step.optional)


# ====================================================================== fallback ==============
def fallback(d: Delivery, error: str) -> Plan | None:
    """decide() crashed: hand the ticket to a person (reply, note, open; no money). Other kinds: no action."""
    p = d.payload or {}
    tid = payload_ticket_id(p) if d.kind == "ticket.created" else None
    if not tid:
        return None
    cfg = _cfg_from_file()
    plan = handoff_plan(tid, cfg, "", ["P5"], f"could not decide automatically ({error[:120]})", "")
    for s in plan.post:
        s.optional = True
    return plan
