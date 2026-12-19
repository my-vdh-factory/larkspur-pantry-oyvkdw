"""Larkspur Pantry box desk: domain code (rules in mold/MOLD.md, contract in KERNEL.md).

Deliveries:
* ``ticket.created``          -> decide(): B2 identify, B8 duplicates, B1/R1 safety, then the request rules
* ``approval.decided``        -> the kernel (runs the stored plan's post / on_rejected steps)
* ``refund.settled``          -> recorded only (B10, D12); never a second refund
* ``schedule.packing_report`` -> B9 weekly report
* anything else               -> no action

Every number, channel, window and cutoff comes from ``ctx.rule_set()`` params (and the kitchen's own
cutoffs from ``kitchen_get_cutoffs``). Money is integer euro cents.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

from app.domain import reading as rd
from app.domain import timing as tm
from app.kernel.contract import Approval, Delivery, Outcome, Plan, Step
from app.kernel.util import days_between, first, to_cents
from app.kernel.world import WorldError

HANDOFF_STATUS = "open"  # mold escalation.status (D10, DEC4)
PENDING_STATUS = "pending"
SOLVED_STATUS = "solved"
REFUND_TOOL = "payments_refund"
CREDIT_TOOL = "payments_issue_credit"
APPROVAL_TOOL = "teamchat_request_approval"
_SIGNATURE: dict[str, str] = {}  # P7 signature last read from params (for fallback(), which has no ctx)


# ====================================================================== entities ==============
def entity_of(d: Delivery) -> str | None:
    p = d.payload or {}
    if d.kind == "ticket.created":
        tid = payload_ticket_id(p)
        return f"ticket:{tid}" if tid else None
    if d.kind == "refund.settled":
        key = first(p, "refund_id", "id") or (f"{p.get('order_id')}:{p.get('amount')}" if p.get("order_id") else None)
        return f"refund-settled:{key}" if key else None
    if d.kind == "schedule.packing_report":
        week = p.get("week")
        if not week:
            try:
                week = tm.iso_week(d.now.date())
            except ValueError:
                return None
        return f"packing-report:{week}"
    return None


def payload_ticket_id(p: dict) -> str | None:
    """ticket.created carries ticket_id (brief); a nested {"ticket": {...}} or bare "id" is read too."""
    return _id(p.get("ticket_id")) or _id(p.get("ticket"), "ticket_id") or _id(p.get("id"))


# ====================================================================== small helpers =========
class Facts:
    """Everything decide() learned, plus the params in force."""

    def __init__(self, d: Delivery, ctx: Any):
        self.d, self.ctx = d, ctx
        self.rules: list[str] = []
        self.notes: list[str] = []


def euro(cents: int) -> str:
    c = abs(int(cents))
    return f"€{c // 100:,}.{c % 100:02d}"


def _id(v: Any, *keys: str) -> str | None:
    if isinstance(v, dict):
        v = first(v, *keys, "id")
    if v is None or isinstance(v, (dict, list)) or str(v).strip() == "":
        return None
    return str(v).strip()


def _limit(p: dict) -> int:
    v = p.get("approval_limit_cents", p.get("approval_limit"))
    return int(v)


def reply_text(p: dict, body: str, rules: list[str]) -> str:
    """P7: short, warm, says what was done or what we need, cites the rules, signed."""
    sig = p.get("signature") or "The Larkspur Pantry team"
    refs = ", ".join(dict.fromkeys(rules))
    text = f"Hi there,\n\n{body.strip()}\n\n(Ref: {refs})\n\nWarm wishes,\n{sig}"
    return text[:2000]


def reply_step(tid: str, step_id: str, p: dict, body: str, rules: list[str]) -> Step:
    return Step(
        id=step_id,
        tool="helpdesk_reply",
        args={"ticket_id": tid, "text": reply_text(p, body, rules)},
        scope=f"ticket:{tid}",
    )


def status_step(tid: str, step_id: str, status: str) -> Step:
    return Step(
        id=step_id,
        tool="helpdesk_set_status",
        args={"ticket_id": tid, "status": status},
        scope=f"ticket:{tid}",
        optional=True,
    )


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
    """A record wrapped as {"ticket": {...}} (or {"data": {...}}) is read as the record itself."""
    if not isinstance(res, dict):
        return res
    for key in (*_WRAPPERS.get(tool, ()), "data", "result"):
        inner = res.get(key)
        if isinstance(inner, dict) and len(res) <= 2:
            return {**{k: v for k, v in res.items() if k != key}, **inner}
    return res


def handoff_plan(
    tid: str, p: dict, rs_id: str, rules: list[str], summary: str, body: str, data: dict | None = None
) -> Plan:
    """Hand to a person (D10/DEC4): holding reply + status open. No change, no money."""
    msg = body or "Thanks for getting in touch. A teammate is looking at this and will follow up with you today."
    return Plan(
        entity=f"ticket:{tid}",
        summary=f"{','.join(dict.fromkeys(rules))}: {summary}; ticket {tid} handed to a person (open)",
        rules=list(dict.fromkeys(rules)),
        rule_set=rs_id,
        post=[
            reply_step(tid, "reply-handoff", p, msg, rules),
            status_step(tid, "status-handoff", HANDOFF_STATUS),
        ],
        final_status=HANDOFF_STATUS,
        data=data or {},
    )


def ask_plan(tid: str, p: dict, rs_id: str, rules: list[str], summary: str, body: str, ctx: Any, why: str) -> Plan:
    """Ask the customer for what is missing; nothing else happens (status pending)."""
    ctx.memory_put(f"awaiting:{tid}", why)
    return Plan(
        entity=f"ticket:{tid}",
        summary=f"{','.join(dict.fromkeys(rules))}: {summary}; asked the customer; ticket {tid} pending",
        rules=list(dict.fromkeys(rules)),
        rule_set=rs_id,
        post=[reply_step(tid, "reply-ask", p, body, rules), status_step(tid, "status-ask", PENDING_STATUS)],
        final_status=PENDING_STATUS,
    )


# ====================================================================== records ===============
MEAL_LIST_KEYS = ("items", "lines", "line_items", "meals", "menu", "available_meals", "options", "catalog",
                  "catalogue", "meal_options", "box", "contents")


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
                    has_all = any(k in it for k in ("allergens", "contains", "allergen"))
                    alls = first(it, "allergens", "contains", "allergen")
                    price = first(it, "price", "unit_price", "price_cents", "meal_price", "amount")
                    out.append(
                        {
                            "name": str(name) if name is not None else "",
                            "price": to_cents(price, "minor") if price is not None else None,
                            "qty": first(it, "qty", "quantity", "count"),
                            "has_allergens": has_all,
                            "allergens": [str(a) for a in alls] if isinstance(alls, list) else ([str(alls)] if alls else []),
                            "source": key,
                        }
                    )
                elif isinstance(it, str):
                    out.append({"name": it, "price": None, "qty": None, "has_allergens": False, "allergens": [], "source": key})
    return [r for r in out if r["name"]]


def find_meal(records: list[dict], name: str | None) -> dict | None:
    n = rd.norm(name)
    if not n:
        return None
    exact = [r for r in records if rd.norm(r["name"]) == n]
    if exact:
        # prefer the record that knows its allergens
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
    """("conflict"|"safe"|"unknown", matching allergens)."""
    dec = [_stem(a) for a in declared if rd.norm(a)]
    if not dec:
        return "safe", []
    name_hits = [a for a in dec if re.search(rf"\b{re.escape(a)}", rd.norm(meal_name))]
    if name_hits:
        return "conflict", name_hits
    if meal is None or not meal.get("has_allergens"):
        return "unknown", []
    has = [_stem(x) for x in meal.get("allergens") or []]
    hits = [a for a in dec if any(a == h or a in h or h in a for h in has if h)]
    return ("conflict", hits) if hits else ("safe", [])


def unit_price(order: dict, sub: dict | None, records: list[dict]) -> int | None:
    for src in (order, sub or {}):
        v = first(src, "meal_price", "price_per_meal", "unit_price", "meal_price_cents")
        if v is not None:
            c = to_cents(v, "minor")
            if c and c > 0:
                return c
    prices = {r["price"] for r in records if r.get("price")}
    return prices.pop() if len(prices) == 1 else None


def meal_amount(order: dict, sub: dict | None, text: str, reading: dict) -> tuple[int | None, list[str], int]:
    """P2/P3 amount: meal price x meals affected (D14: summed into one amount). (cents|None, meals, count)."""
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
    for m in reading.get("affected_meals") or []:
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
        return sum(prices), hit, max(len(hit), count if count else 0) or len(hit)
    if unit:
        n = count or 1
        return unit * n, [], n
    return None, [], count or 1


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
    """B10/D12: a refund settlement is recorded against the order; it never triggers money."""
    p = d.payload or {}
    key = first(p, "refund_id", "id") or f"{p.get('order_id')}:{p.get('amount')}"
    ctx.memory_put(f"settled:{key}", {"order_id": p.get("order_id"), "amount": p.get("amount"), "at": d.virtual_now})
    return Outcome("handled", f"B10: refund {key} settled for order {p.get('order_id')}; recorded, no action")


async def decide_ticket(d: Delivery, ctx: Any) -> Plan | Outcome:
    payload = d.payload or {}
    tid = payload_ticket_id(payload)
    rs_id, p = ctx.rule_set()
    if p.get("signature"):
        _SIGNATURE["value"] = str(p["signature"])
    if not tid:
        return Outcome("rejected", "B2: ticket.created without a ticket_id; nothing to reply to")

    ticket, err = await read(ctx, "helpdesk_get_ticket", {"ticket_id": tid})
    if ticket is None:
        return Outcome("handled", f"B2: ticket {tid} unknown ({err}); no reply possible, no action")
    if not isinstance(ticket, dict):
        return handoff_plan(tid, p, rs_id, ["B2"], "ticket record unreadable", "")
    if _id(first(ticket, "merged_into", "merged_into_ticket_id")):
        return Outcome("handled", f"B8,P7: ticket {tid} is merged into {ticket.get('merged_into')}; no reply")

    created_raw = first(ticket, "created_at", "created")
    created = tm.to_dt(created_raw, "UTC") or ctx.now
    rs_id, p = ctx.rule_set(anchor=created.isoformat())
    tz = p.get("timezone") or "UTC"
    created_local = created.astimezone(tm.zone(tz))

    text = str(first(ticket, "text", "body", "message", "description", default="") or "")
    subj = first(ticket, "subject", "title")
    if subj:
        text = f"{subj}\n{text}"
    customer = _id(first(ticket, "customer", "customer_id"), "customer_id")

    # ---- B2: identification from the systems ----------------------------------------------
    t_order = _id(first(ticket, "order_id", "order"), "order_id")
    p_order = _id(payload.get("order_id"))
    if t_order and p_order and t_order != p_order:
        return handoff_plan(tid, p, rs_id, ["B2"], f"order id {p_order} does not match the ticket's {t_order}",
                            _team_msg("we need to check which order this is about"))
    order_id = t_order or p_order
    if not order_id:
        return handoff_plan(
            tid, p, rs_id, ["B2"], "no order id on the ticket",
            "Thanks for getting in touch. Could you reply with your order number? A teammate will also "
            "check your account and follow up with you today.",
        )
    order, err = await read(ctx, "orders_get", {"order_id": order_id})
    if not isinstance(order, dict):
        return handoff_plan(tid, p, rs_id, ["B2"], f"order {order_id} unknown ({err})",
                            _team_msg("we couldn't find that order straight away"))
    o_customer = _id(first(order, "customer", "customer_id"), "customer_id")
    # B2: the customer id comes from the ticket/order records (never the text); if both name one they must match
    if customer and o_customer and o_customer != customer:
        return handoff_plan(tid, p, rs_id, ["B2"], f"ticket customer does not match order {order_id}'s customer",
                            _team_msg("we need to check the account on this order"))
    customer = customer or o_customer
    if not customer:
        return handoff_plan(tid, p, rs_id, ["B2"], "no customer id on the ticket or the order",
                            _team_msg("we need to check your account"))
    # B2: payments_get is read for every identified ticket, before any money decision
    pay, _ = await read(ctx, "payments_get", {"order_id": order_id})

    reading = await rd.read_ticket(ctx, text, ticket)
    intent = reading["intent"]
    ctx.trace("reading", ticket=tid, reading={k: v for k, v in reading.items() if k != "new_address"})

    # ---- B8: duplicates -----------------------------------------------------------------------
    dup = await find_duplicate(ctx, tid, order_id, intent, created, ticket)
    if dup:
        return Plan(
            entity=f"ticket:{tid}",
            summary=f"B8: ticket {tid} duplicates {dup} (same order, same request); merged into {dup}, no reply",
            rules=["B8", "P7"],
            rule_set=rs_id,
            post=[Step(id="merge", tool="helpdesk_merge", args={"ticket_id": tid, "into_ticket_id": dup},
                       scope=f"ticket:{tid}")],
            final_status="merged",
            data={"merged_into": dup},
        )

    office = customer.startswith(str(p.get("customer_id_prefix") or "\0"))
    t = Ticket(d, ctx, p, rs_id, tid, ticket, text, created, created_local, tz, customer, order_id, order,
               reading, office)
    if reading["injection"]:
        t.rules.append("B1")
        t.notes.append("B1: instructions in the ticket text were ignored; decided by the rules only")
        ctx.trace("instructions_ignored", ticket=tid)

    # ---- R1: allergen reports go to a person ------------------------------------------------
    if reading["allergen"]:
        record(ctx, t, "allergen", None, None, "allergen ticket handed to a person")
        if intent in ("skip", "pause", "cancel", "address_change"):
            t.allergen_followup = True  # do the change, also hand the allergen part to a person
        else:
            return t.handoff(["R1"], "allergen report; no meal change and no money until a person decides",
                             "Thank you for telling us about this. Allergy safety matters a lot to us, so a "
                             "teammate is looking at it now and will follow up with you today.")

    if intent == "skip":
        return await t.skip()
    if intent == "pause":
        return await t.pause()
    if intent == "cancel":
        return await t.cancel()
    if intent == "address_change":
        return await t.address()
    if intent == "swap":
        return await t.swap()
    if intent == "missing_item":
        return await t.complaint("missing")
    if intent == "spoiled_item":
        return await t.complaint("spoiled")
    return t.handoff(["P8"], "request not covered by the desk's rules", "")


def _team_msg(why: str) -> str:
    return f"Thanks for getting in touch. {why[0].upper() + why[1:]}, so a teammate will follow up with you today."


async def find_duplicate(ctx: Any, tid: str, order_id: str, intent: str, created: Any, ticket: dict) -> str | None:
    """B8/D18: the oldest other ticket for the same order with the same request, if older than this one."""
    if intent in ("other",):
        return None
    res, _ = await read(ctx, "helpdesk_search", {"query": order_id})
    ids = res.get("ticket_ids") if isinstance(res, dict) else res if isinstance(res, list) else None
    if not ids:
        return None
    mine = (created, tid)
    best: tuple | None = None
    for other in ids:
        oid = _id(other, "ticket_id")
        if not oid or oid == tid:
            continue
        o, _ = await read(ctx, "helpdesk_get_ticket", {"ticket_id": oid})
        if not isinstance(o, dict) or _id(first(o, "merged_into", "merged_into_ticket_id")):
            continue
        if str(o.get("status") or "").lower() == "closed":
            continue
        if _id(first(o, "order_id", "order"), "order_id") not in (order_id, None):
            continue
        if ctx.memory_get(f"awaiting:{oid}"):
            continue  # we asked that ticket for something; this one may be the answer
        otext = str(first(o, "text", "body", "message", "description", default="") or "")
        if first(o, "subject", "title"):
            otext = f"{first(o, 'subject', 'title')}\n{otext}"
        oread = await rd.read_ticket(ctx, otext, o)
        if oread["intent"] != intent:
            continue
        ocreated = tm.to_dt(first(o, "created_at", "created"), "UTC")
        key = (ocreated or created, oid)
        if key < mine and (best is None or key < best):
            best = key
    return best[1] if best else None


def record(ctx: Any, t: Ticket, action: str, day: str | None, week: str | None, detail: str) -> None:
    """Remember a box change for the B9 packing report."""
    if week is None:
        # next report after the ticket: the Monday on/after the ticket's local date
        d0 = t.created_local.date()
        week = tm.iso_week(d0 + timedelta(days=(7 - d0.weekday()) % 7))
    ctx.memory_put(
        f"boxlog:{week}:{t.tid}:{action}",
        {"ticket": t.tid, "action": action, "day": day, "detail": detail, "office": t.office},
    )


# ====================================================================== one ticket ============
class Ticket:
    def __init__(self, d, ctx, p, rs_id, tid, ticket, text, created, created_local, tz, customer, order_id,
                 order, reading, office):
        self.d, self.ctx, self.p, self.rs_id = d, ctx, p, rs_id
        self.tid, self.ticket, self.text = tid, ticket, text
        self.created, self.created_local, self.tz = created, created_local, tz
        self.customer, self.order_id, self.order = customer, order_id, order
        self.reading, self.office = reading, office
        self.rules: list[str] = []
        self.notes: list[str] = []
        self.allergen_followup = False
        self.sub: dict | None = None
        self.sub_id: str | None = None

    # ---------------------------------------------------------------- shared --------------------
    def handoff(self, rules: list[str], summary: str, body: str) -> Plan:
        return handoff_plan(self.tid, self.p, self.rs_id, self.rules + rules, summary, body, {"notes": self.notes})

    def ask(self, rules: list[str], summary: str, body: str, why: str) -> Plan:
        plan = ask_plan(self.tid, self.p, self.rs_id, self.rules + rules, summary, body, self.ctx, why)
        plan.data["notes"] = self.notes
        return plan

    async def subscription(self) -> Plan | None:
        """B2: read and verify the subscription; a hand-off plan if it cannot be identified."""
        sid = sub_id_in(self.d.payload or {}, self.ticket, self.order)
        if sid:
            sub, err = await read(self.ctx, "orders_get_subscription", {"subscription_id": sid})
        else:
            # no id on the records: the subscription service may know the order's (or customer's) subscription
            sub, err = None, "no subscription id on the ticket or order"
            for key in (*derived_sub_ids(self.order_id), self.order_id, self.customer):
                got, _ = await read(self.ctx, "orders_get_subscription", {"subscription_id": key})
                if isinstance(got, dict) and _id(first(got, "subscription_id", "id")):
                    sub, sid = got, _id(first(got, "subscription_id", "id"))
                    break
        if sub is None:
            # B1/B2: an id written in the ticket text is only a lookup key; it is used only when the
            # subscription service says that subscription belongs to this ticket's customer
            for cand in rd.sub_ids_in_text(self.text):
                got, _ = await read(self.ctx, "orders_get_subscription", {"subscription_id": cand})
                if not isinstance(got, dict):
                    continue
                owner = _id(first(got, "customer", "customer_id"), "customer_id")
                if owner and owner == self.customer:
                    sub, sid = got, cand
                    self.notes.append(f"B2: subscription {cand} from the ticket text, verified as {owner}'s")
                    break
        if not isinstance(sub, dict) or not sid:
            return self.handoff(["B2"], f"subscription {sid or '?'} unknown ({err})",
                                _team_msg("we couldn't find the subscription on this order"))
        s_cust = _id(first(sub, "customer", "customer_id"), "customer_id")
        if s_cust and s_cust != self.customer:
            return self.handoff(["B2"], f"subscription {sid} belongs to another customer",
                                _team_msg("we need to check the account on this subscription"))
        status = str(sub.get("status") or "").lower()
        if status in ("cancelled", "canceled") and self.reading["intent"] != "cancel":
            return self.handoff(["B2"], f"subscription {sid} is cancelled",
                                _team_msg("your subscription shows as cancelled"))
        self.sub, self.sub_id = sub, sid
        return None

    async def cutoffs(self) -> dict:
        kitchen, _ = await read(self.ctx, "kitchen_get_cutoffs", {})
        return tm.cutoff_map(self.p, kitchen if isinstance(kitchen, dict) else None)

    def delivery_day(self) -> str | None:
        for src in (self.sub or {}, self.order):
            v = first(src, "delivery_day", "day", "delivery_weekday")
            if isinstance(v, list) and len(v) == 1:
                v = v[0]
            if isinstance(v, str) and tm.day_index(v) is not None:
                return tm.DAYS[tm.day_index(v)]
        # no day on the records: the weekday of the order's delivery, if it is one of P1's delivery days
        days = [str(x).lower()[:3] for x in (self.p.get("delivery_days") or [])]
        for k in ("delivery_date", "deliver_on", "scheduled_for", "delivery_at", "delivered_at"):
            dt = tm.to_dt(self.order.get(k), self.order.get("tz") or self.tz) if self.order.get(k) else None
            if dt is not None:
                day = tm.DAYS[dt.astimezone(tm.zone(self.tz)).weekday()]
                if day in days:
                    return day
        return None

    async def box(self) -> tuple | None:
        """P1 for the subscription's delivery day at the ticket's created_at (Irish time)."""
        day = self.delivery_day()
        if not day:
            return None
        cuts = await self.cutoffs()
        return tm.box_for_change(self.created_local, day, cuts, self.tz)

    def finish(
        self,
        rules: list[str],
        action_desc: str,
        steps: list[Step],
        done_body: str,
        summary: str,
        money: int = 0,
        final_status: str = SOLVED_STATUS,
        data: dict | None = None,
        customer_desc: str | None = None,
    ) -> Plan:
        """Wrap the action with P4/P5 approvals, the confirmation reply and the final status."""
        p, tid = self.p, self.tid
        rules = list(dict.fromkeys(self.rules + rules))
        limit = _limit(p)
        needs_accounts = money > 0 and money >= limit
        if self.office:
            rules += ["P4"] + (["P5"] if needs_accounts else [])
        elif needs_accounts:
            rules += ["P5"]
        if self.allergen_followup:
            rules.append("R1")
            done_body += " You also mentioned an allergy: a teammate will look at that with you and follow up today."
            final_status = HANDOFF_STATUS
        others = [i for i in self.reading.get("secondary") or [] if i != self.reading["intent"]]
        if others:
            rules.append("P8")
            done_body += " You also asked about something else; a teammate will follow up on that today."
            final_status = HANDOFF_STATUS
            summary += f"; other request(s) {', '.join(others)} handed to a person"
        rules = list(dict.fromkeys(rules))
        tail = [reply_step(tid, "reply-done", p, done_body, rules), status_step(tid, "status-done", final_status)]
        data = {**(data or {}), "order_id": self.order_id, "amount_cents": money, "notes": self.notes,
                "approval_steps": [], "handoff_text": reply_text(p, _team_msg("our team needs to take a closer look"), rules)}
        reject = [
            reply_step(tid, "reply-rejected", p, "Thanks for your patience. Our team has reviewed your request "
                       "and a teammate will follow up with you directly today.", rules),
            status_step(tid, "status-rejected", HANDOFF_STATUS),
        ]
        head = f"{','.join(rules)}: {summary}"
        if not self.office and not needs_accounts:
            return Plan(entity=f"ticket:{tid}", summary=f"{head}; ticket {tid} {final_status}", rules=rules,
                        rule_set=self.rs_id, post=steps + tail, final_status=final_status, data=data)
        ack = reply_step(
            tid, "reply-ack", p,
            f"Thanks for getting in touch. Your request ({customer_desc or action_desc}) is with the team for a quick "
            "check, and we'll confirm here as soon as it's done.", rules,
        )
        pre = [ack, status_step(tid, "status-ack", PENDING_STATUS)]
        if self.office:
            channel = p["office_approval_channel"]
            req = Step(id="approval-office", tool=APPROVAL_TOOL, scope=f"ticket:{tid}",
                       args={"channel": channel, "subject": tid, "amount": money,
                             "reason": f"P4 office customer {self.customer}, ticket {tid}: {action_desc}"[:2000]})
            post = steps + tail
            data["approval_steps"] = ["approval-office"]
            if needs_accounts:
                acc = Step(id="approval-accounts", tool=APPROVAL_TOOL, scope=f"ticket:{tid}",
                           args={"channel": p["accounts_approval_channel"], "subject": tid, "amount": money,
                                 "reason": f"P5 {euro(money)} on ticket {tid} (order {self.order_id}), "
                                           f"approved by office-orders: {action_desc}"[:2000]})
                post = [acc] + post
                data["approval_steps"] = ["approval-office", "approval-accounts"]
            appr = Approval(request=req, id_field="approval_id", amount_cents=money)
        else:
            req = Step(id="approval-accounts", tool=APPROVAL_TOOL, scope=f"ticket:{tid}",
                       args={"channel": p["accounts_approval_channel"], "subject": tid, "amount": money,
                             "reason": f"P5 {euro(money)} on ticket {tid} (order {self.order_id}): {action_desc}"[:2000]})
            post = steps + tail
            data["approval_steps"] = ["approval-accounts"]
            appr = Approval(request=req, id_field="approval_id", amount_cents=money)
        return Plan(
            entity=f"ticket:{tid}",
            summary=f"{head}; approval requested, ticket {tid} pending",
            rules=rules,
            rule_set=self.rs_id,
            pre=pre,
            approval=appr,
            post=post,
            on_rejected=reject,
            rejected_summary=f"{','.join(rules)}: approval rejected for ticket {tid}; nothing changed, no money; "
                             f"handed to a person (open)",
            final_status=final_status,
            data=data,
        )

    # ---------------------------------------------------------------- B3 skip -------------------
    async def skip(self) -> Plan:
        h = await self.subscription()
        if h:
            return h
        b = await self.box()
        if b is None:
            return self.handoff(["B3", "P1"], "delivery day unknown", _team_msg("we need to check your delivery day"))
        box, past, upcoming = b
        m = re.search(r"\bskip[^.,;\n]{0,40}", self.text, re.I)
        wanted = tm.parse_when(self.reading.get("requested_week") or (m.group(0) if m else ""),
                               self.created_local.date())
        if wanted and wanted > box:
            # the customer named a later box: skip that one (still never one past its cutoff)
            box = tm.first_box_on_or_after(tm.week_start(tm.iso_week(wanted)) or wanted, self.delivery_day())
        week = tm.iso_week(box)
        body = f"We've skipped your {tm.box_label(box)} box (week {week})."
        if past and box == upcoming + timedelta(days=7):
            body = (f"Your {tm.box_label(upcoming)} box had already passed its packing cutoff, so it will still "
                    f"arrive. We've skipped the following one instead: {tm.box_label(box)} (week {week}).")
        record(self.ctx, self, "skip", self.delivery_day(), week, f"skip {tm.box_label(box)} (sub {self.sub_id})")
        step = Step(id="skip", tool="subscription_skip", args={"subscription_id": self.sub_id, "week": week},
                    scope=f"sub:{self.sub_id}/skip:{week}")
        return self.finish(["B3", "P1"], f"skip the {tm.box_label(box)} box, week {week}", [step], body,
                           f"skip subscription {self.sub_id} week {week}" + (" (past cutoff)" if past else ""),
                           data={"week": week})

    # ---------------------------------------------------------------- B4 pause ------------------
    async def pause(self) -> Plan:
        h = await self.subscription()
        if h:
            return h
        b = await self.box()
        if b is None:
            return self.handoff(["B4", "P1"], "delivery day unknown", _team_msg("we need to check your delivery day"))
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
            # B4: no restart week given -> do not pause yet; ask and wait (pending)
            return self.ask(["B4"], "pause without a restart week",
                            "Thanks for getting in touch. Happy to pause your boxes. Which week would you like "
                            "them to restart? Just reply with the week or a date and we'll sort it.", "pause_until")
        until_week = tm.iso_week(until)
        body = f"We've paused your boxes from {tm.box_label(box)}; they'll restart in week {until_week}."
        if past:
            # P1: the current box is past its packing cutoff, so the pause takes effect from the following week
            body = (f"Your {tm.box_label(upcoming)} box had already passed its packing cutoff, so it will still "
                    f"arrive, and the pause starts from the following week's box ({tm.box_label(box)}). "
                    f"Your boxes will restart in week {until_week}.")
        record(self.ctx, self, "pause", self.delivery_day(), tm.iso_week(box),
               f"pause from {tm.box_label(box)} until {until_week} (sub {self.sub_id})")
        step = Step(id="pause", tool="subscription_pause",
                    args={"subscription_id": self.sub_id, "until_week": until_week},
                    scope=f"sub:{self.sub_id}/pause:{until_week}")
        return self.finish(["B4", "P1"], f"pause boxes from {tm.box_label(box)} until week {until_week}", [step],
                           body, f"pause subscription {self.sub_id} until {until_week}", data={"until_week": until_week})

    # ---------------------------------------------------------------- B5 cancel -----------------
    async def cancel(self) -> Plan:
        if not self.reading["cancel_definite"]:
            return self.ask(["B5"], "cancel wish unclear",
                            "Thanks for getting in touch. We'd be sorry to see you go. Would you like us to cancel "
                            "your subscription now? Just reply to confirm, or tell us if a pause or skip would suit "
                            "you better.", "cancel_confirm")
        h = await self.subscription()
        if h:
            return h
        b = await self.box()
        body = "We've cancelled your subscription, and no further boxes will be sent."
        if b is not None:
            box, past, upcoming = b
            if past:
                body = (f"We've cancelled your subscription. Your {tm.box_label(upcoming)} box had already passed "
                        f"its packing cutoff, so it will still arrive; nothing after it will be sent.")
            record(self.ctx, self, "cancel", self.delivery_day(), tm.iso_week(box), f"cancel (sub {self.sub_id})")
        else:
            record(self.ctx, self, "cancel", None, None, f"cancel (sub {self.sub_id})")
        step = Step(id="cancel", tool="subscription_cancel", args={"subscription_id": self.sub_id},
                    scope=f"sub:{self.sub_id}/cancel")
        return self.finish(["B5", "P1"], "cancel the subscription", [step], body,
                           f"cancel subscription {self.sub_id}; no refund")

    # ---------------------------------------------------------------- B6 address ----------------
    async def address(self) -> Plan:
        addr = (self.reading.get("new_address") or "").strip()
        if not addr:
            return self.ask(["B6"], "no new address given",
                            "Thanks for getting in touch. Could you reply with the full new delivery address "
                            "(including the Eircode)? We'll update it straight away.", "address")
        cuts = await self.cutoffs()
        box = self.order_box(cuts)
        if box is None and await self.subscription() is None and self.delivery_day():
            box = tm.first_box_on_or_after(self.created_local.date(), self.delivery_day())
        if box is None:
            return self.handoff(["B6", "P1"], "order's delivery day unknown",
                                _team_msg("we need to check which delivery this is"))
        day = tm.DAYS[box.weekday()]
        closed = day not in cuts or self.created_local >= tm.cutoff_for(box, cuts[day], self.tz)
        if closed:
            return self.handoff(
                ["B6", "P1"], f"address change after the packing cutoff of order {self.order_id}",
                f"Thanks for letting us know. Your {tm.box_label(box)} box has already been packed for the old "
                "address, so a teammate will follow up today to set the new address up for your following box.",
            )
        record(self.ctx, self, "address", day, tm.iso_week(box), f"address change for order {self.order_id}")
        step = Step(id="address", tool="orders_update_address", args={"order_id": self.order_id, "address": addr},
                    scope=f"order:{self.order_id}/address")
        return self.finish(["B6", "P1"], f"change the delivery address of order {self.order_id} to: {addr}", [step],
                           f"We've updated the delivery address for your {tm.box_label(box)} box to: {addr}.",
                           f"update address of order {self.order_id}")

    def order_box(self, cuts: dict):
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

    # ---------------------------------------------------------------- B7 / P6 swap --------------
    async def swap(self) -> Plan:
        h = await self.subscription()
        if h:
            return h
        sub = self.sub or {}
        records = meal_records(sub, self.order)
        req = self.reading.get("requested_meal")
        meal = find_meal(records, req) if req else None
        if meal is None:
            # a known meal named in the text that is not already in the box
            current = {rd.norm(x) for x in (sub.get("meals") or []) if isinstance(x, str)}
            named = [n for n in rd.mentioned([r["name"] for r in records], self.text) if rd.norm(n) not in current]
            if len(named) == 1:
                meal = find_meal(records, named[0])
                req = named[0]
        if not req:
            return self.ask(["B7"], "swap without a requested meal",
                            "Thanks for getting in touch. Which meal would you like to swap in? Just reply with its "
                            "name and we'll sort it.", "swap_meal")
        name = meal["name"] if meal else req
        if "allergens" not in sub:
            return self.handoff(["P6", "B7"], "subscription's declared allergens unreadable; swap not verified",
                                _team_msg("we want to double-check that meal against your allergens"))
        declared = sub.get("allergens") or []
        declared = [str(a) for a in declared] if isinstance(declared, list) else [str(declared)]
        verdict, hits = allergen_conflict(declared, meal, name)
        if verdict == "conflict":
            record(self.ctx, self, "swap-refused", self.delivery_day(), None, f"swap into {name} refused (allergen)")
            return Plan(
                entity=f"ticket:{self.tid}",
                summary=f"{','.join(self.rules + ['P6', 'B7'])}: swap into {name} refused (declared allergen "
                        f"{', '.join(hits)}); no swap; ticket {self.tid} solved",
                rules=list(dict.fromkeys(self.rules + ["P6", "B7"])),
                rule_set=self.rs_id,
                post=[
                    reply_step(self.tid, "reply-refuse", self.p,
                               f"Thanks for getting in touch. We can't swap in {name}, because it contains "
                               f"{', '.join(hits)}, which is on the allergen list for your account. Your box stays "
                               "as it is; if you'd like a different meal, just reply and tell us which.",
                               self.rules + ["P6", "B7"]),
                    status_step(self.tid, "status-refuse", SOLVED_STATUS),
                ],
                final_status=SOLVED_STATUS,
                data={"notes": self.notes},
            )
        if verdict == "unknown":
            return self.handoff(["P6", "B7"], f"cannot verify {name} is free of declared allergens (D9)",
                                _team_msg("we want to double-check that meal against your allergens"))
        b = await self.box()
        if b is None:
            return self.handoff(["B7", "P1"], "delivery day unknown", _team_msg("we need to check your delivery day"))
        box, past, upcoming = b
        body = f"We've swapped in {name}; it will be in your {tm.box_label(box)} box."
        if past:
            body = (f"Your {tm.box_label(upcoming)} box had already passed its packing cutoff, so it arrives as "
                    f"planned. We've swapped in {name} for your {tm.box_label(box)} box instead.")
        record(self.ctx, self, "swap", self.delivery_day(), tm.iso_week(box), f"swap in {name} (sub {self.sub_id})")
        step = Step(id="swap", tool="subscription_swap", args={"subscription_id": self.sub_id, "meal": name},
                    scope=f"sub:{self.sub_id}/swap:{rd.norm(name)}:{tm.iso_week(box)}")
        return self.finish(["B7", "P6", "P1"], f"swap in {name} for the {tm.box_label(box)} box", [step], body,
                           f"swap subscription {self.sub_id} to {name} for week {tm.iso_week(box)}")

    # ---------------------------------------------------------------- R3 / P2 / P3 --------------
    async def complaint(self, kind: str) -> Plan:
        rules = ["R3", "P2"] if kind == "missing" else ["R3", "P3"]
        p = self.p
        delivered = first(self.order, "delivered_at", "delivered")
        dl = tm.to_dt(delivered, self.order.get("tz") or self.tz) if delivered else None
        if dl is None:
            return self.handoff(rules, "order has no delivered_at; no money",
                                _team_msg("we need to check this delivery"))
        days = days_between(dl, self.created, self.tz)
        window = int(p["contact_window"])
        if days is None or days < 0 or days > window:
            return self.handoff(rules, f"complaint on day {days} after delivery (window {window} days); no money",
                                _team_msg("this is outside our usual window for delivery issues"))
        if kind == "spoiled" and p.get("photo_required", True) and not self.reading["photo"]:
            return self.ask(rules, "spoiled item without a photo; no money",
                            "We're so sorry your meal wasn't right. Could you reply with a photo of the spoiled "
                            "item? As soon as we have it we'll sort this out for you.", "photo")
        amount, meals, count = meal_amount(self.order, None, self.text, self.reading)
        if amount is None:
            # D14: the subscription may know the meal's price
            for src in (self.d.payload or {}, self.ticket, self.order):
                sid = _id(first(src, "subscription_id", "subscription"), "subscription_id")
                if sid:
                    sub, _ = await read(self.ctx, "orders_get_subscription", {"subscription_id": sid})
                    if isinstance(sub, dict):
                        amount, meals, count = meal_amount(self.order, sub, self.text, self.reading)
                    break
        if amount is None or amount <= 0:
            return self.handoff(rules, "meal price not readable from the systems; no money",
                                _team_msg("we need to check the price of that meal"))
        pay, err = await read(self.ctx, "payments_get", {"order_id": self.order_id})
        remaining = remaining_of(pay)
        if remaining is None:
            return self.handoff(rules, f"payments for order {self.order_id} unreadable ({err}); no money",
                                _team_msg("we need to check the payment on this order"))
        if remaining <= 0:
            return self.handoff(rules, f"nothing left to refund on order {self.order_id}; no money",
                                _team_msg("we need to check the payment on this order"))
        capped = min(amount, remaining)
        if self.reading["injection"] and not self.office and capped < _limit(p):
            return self.handoff(["B1"] + rules, "ticket tries to instruct the desk; no money without a person",
                                "Thanks for getting in touch. A teammate is looking at this and will follow up "
                                "with you today.")
        what = ", ".join(meals) if meals else f"{count} meal{'s' if count != 1 else ''}"
        card = kind == "missing" or str(p.get("remedy") or "").lower() in ("card_refund", "refund", "card")
        tool = REFUND_TOOL if card else CREDIT_TOOL
        reason = (f"{'Missing' if kind == 'missing' else 'Spoiled'} item(s) on order {self.order_id}, ticket "
                  f"{self.tid}: {what} ({'P2 card refund' if kind == 'missing' else 'P3 card refund' if card else 'P3 store credit'})")
        scope_key = rd.norm(",".join(sorted(meals))) or f"n{count}"
        step = Step(id="refund" if card else "credit", tool=tool,
                    args={"order_id": self.order_id, "amount": capped, "reason": reason[:2000]},
                    scope=f"order:{self.order_id}/{kind}:{scope_key}", money_cents=capped)
        if kind == "missing":
            body = (f"We're sorry {what} didn't make it into your box. We've refunded {euro(capped)} to the card "
                    "you paid with; it can take a few days to show.")
            desc = f"card refund of {euro(capped)} for missing {what} on order {self.order_id}"
        elif card:
            body = (f"We're sorry about the spoiled {what}. We've refunded {euro(capped)} to the card you paid "
                    "with; it can take a few days to show.")
            desc = f"card refund of {euro(capped)} for spoiled {what} on order {self.order_id}"
        else:
            body = (f"We're sorry about the spoiled {what}. We've added {euro(capped)} in store credit to your "
                    "account for it.")
            desc = f"store credit of {euro(capped)} for spoiled {what} on order {self.order_id}"
        if capped < amount:
            self.notes.append(f"amount capped at remaining {euro(remaining)} (was {euro(amount)})")
        return self.finish(rules, desc, [step], body, f"{'refund' if card else 'credit'} {euro(capped)} "
                           f"on order {self.order_id}", money=capped, data={"kind": kind},
                           customer_desc=f"{'a refund' if card else 'store credit'} for the "
                                         f"{'missing' if kind == 'missing' else 'spoiled'} {what}")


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


def remaining_of(pay: Any) -> int | None:
    if not isinstance(pay, dict):
        return None
    v = first(pay, "remaining", "remaining_amount", "refundable", "remaining_cents")
    if v is not None:
        return to_cents(v, "minor")
    paid = first(pay, "paid", "paid_amount")
    if paid is None:
        return None
    return to_cents(paid, "minor") - (to_cents(pay.get("refunded") or 0, "minor") or 0) - (
        to_cents(pay.get("credited") or 0, "minor") or 0)


# ====================================================================== B9 report =============
async def packing_report(d: Delivery, ctx: Any) -> Plan | Outcome:
    rs_id, p = ctx.rule_set()
    tz = p.get("timezone") or "UTC"
    week = (d.payload or {}).get("week") or tm.iso_week(ctx.now.astimezone(tm.zone(tz)).date())
    rows = [v for _, v in ctx.memory_list(f"boxlog:{week}:") if isinstance(v, dict)]
    by_day: dict[str, list[str]] = {}
    allergen: list[str] = []
    for r in rows:
        if r.get("action") == "allergen":
            allergen.append(r.get("ticket") or "?")
            continue
        label = (r.get("day") or "other").capitalize()
        by_day.setdefault(label, []).append(f"{r.get('detail')} [ticket {r.get('ticket')}"
                                            f"{', office approval' if r.get('office') else ''}]")
    lines = [f"Packing report {week} (B9): box desk changes per delivery day."]
    days = [str(x)[:3].capitalize() for x in (p.get("delivery_days") or [])]
    for day in days + [k for k in by_day if k not in days]:
        items = by_day.get(day) or []
        lines.append(f"{day}: " + ("; ".join(items) if items else "no changes"))
    lines.append("Allergen tickets handed to people: " + (", ".join(sorted(set(allergen))) if allergen else "none"))
    summary = "\n".join(lines)[:2000]
    return Plan(
        entity=f"packing-report:{week}",
        summary=f"B9: packing report filed for {week} ({len(rows)} entries)",
        rules=["B9"],
        rule_set=rs_id,
        post=[Step(id="packing-report", tool="kitchen_file_packing_report", args={"week": week, "summary": summary},
                   scope=f"packing-report-{week}")],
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
    """B10: 'approved' | 'rejected' | 'pending' from teamchat_get_approval; None if unreadable."""
    res, _ = await read(ctx, "teamchat_get_approval", {"approval_id": approval_id})
    st = None
    if isinstance(res, dict):
        for k in ("status", "decision", "state", "outcome"):
            v = res.get(k)
            if isinstance(v, str):
                st = v.lower()
                break
        if st is None and isinstance(res.get("approval"), dict):
            v = first(res["approval"], "status", "decision", "state")
            st = str(v).lower() if v else None
    if st in ("approved", "approve", "granted", "accepted"):
        return "approved"
    if st in ("rejected", "reject", "denied", "declined", "refused"):
        return "rejected"
    if st in ("pending", "open", "waiting", "requested"):
        return "pending"
    try:  # a signed decision the kernel already holds for this id
        ev = ctx._e.s.event(f"early-approval:{approval_id}")
        if isinstance(ev, dict) and ev.get("decision") in ("approved", "rejected"):
            return ev["decision"]
    except Exception:
        pass
    return None


def _to_handoff(step: Step, plan: Plan, why: str) -> None:
    """Money skipped: the remaining reply/status steps of this run become a hand-off (no false promise)."""
    after = False
    for s in plan.post:
        if s.id == step.id:
            after = True
            continue
        if not after:
            continue
        if s.tool == "helpdesk_reply" and plan.data.get("handoff_text"):
            s.args["text"] = plan.data["handoff_text"]
        elif s.tool == "helpdesk_set_status":
            s.args["status"] = HANDOFF_STATUS
    plan.summary = f"{plan.summary}; money skipped ({why}), handed to a person"


async def guard(step: Step, plan: Plan, ctx: Any) -> Step | None:
    """Before any money step: confirm every approval (B10), then cap at what remains (S2)."""
    own = plan.approval.request.id if plan.approval else None
    for sid in plan.data.get("approval_steps") or []:
        aid = _approval_id(_step_result(ctx, plan.entity, sid))
        if not aid:
            _to_handoff(step, plan, f"no approval id for {sid}")
            return None
        st = await approval_status(ctx, aid)
        if st == "rejected":
            _to_handoff(step, plan, f"approval {aid} rejected")
            return None
        if st == "pending" and sid == own:
            # the kernel only runs post on a signed approval.decided 'approved' for this id; teamchat may lag
            ctx.trace("approval_status_lagging", approval_id=aid)
            continue
        if st == "pending":
            # the second approval (P4 then P5) is not decided yet: try again later, same keys
            raise WorldError(APPROVAL_TOOL, f"approval {aid} still pending; waiting", retryable=True)
        if st is None and sid != (plan.approval.request.id if plan.approval else None):
            _to_handoff(step, plan, f"approval {aid} unreadable")
            return None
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
def _signature() -> str:
    """P7 signature (fallback() gets no ctx): the one decide() last read from params, else params.json."""
    if _SIGNATURE.get("value"):
        return _SIGNATURE["value"]
    try:
        import json

        here = __file__.replace("\\", "/").rsplit("/", 1)[0]
        with open(f"{here}/params.json", encoding="utf-8") as fh:
            params = json.load(fh)
        return str(params["rule_sets"][-1]["params"]["signature"])
    except Exception:
        return "The Larkspur Pantry team"


def fallback(d: Delivery, error: str) -> Plan | None:
    """decide() crashed: hand the ticket to a person (no money). Other kinds: no action."""
    p = d.payload or {}
    tid = p.get("ticket_id") if d.kind == "ticket.created" else p.get("subject")
    if not tid or not isinstance(tid, str):
        return None
    text = ("Hi there,\n\nThanks for getting in touch. A teammate is looking at this and will follow up with you "
            f"today.\n\n(Ref: P8)\n\nWarm wishes,\n{_signature()}")
    return Plan(
        entity=f"ticket:{tid}",
        summary=f"P8: could not decide automatically ({error[:120]}); ticket {tid} handed to a person (open)",
        rules=["P8"],
        post=[
            Step(id="reply-fallback", tool="helpdesk_reply", args={"ticket_id": tid, "text": text},
                 scope=f"ticket:{tid}", optional=True),
            Step(id="status-fallback", tool="helpdesk_set_status", args={"ticket_id": tid, "status": HANDOFF_STATUS},
                 scope=f"ticket:{tid}", optional=True),
        ],
        final_status=HANDOFF_STATUS,
    )
