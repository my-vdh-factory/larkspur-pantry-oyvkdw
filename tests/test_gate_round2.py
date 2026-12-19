"""Release-gate round 2: the examiner scenarios the mold supports, plus the record shapes they exposed.

Seeded world (conftest): customer C-1, order O-1 -> subscription S-1 (Tuesday box, declares peanut),
payments 4800 remaining. Sunday 8 March 2026 18:00 Dublin (= UTC) is the Tuesday-box cutoff.
"""

from __future__ import annotations

from tests.conftest import PARAMS

HANDOFF = PARAMS["escalation"]["status"]
SUN_EARLY = "2026-03-08T12:00:00Z"  # before Sunday 18:00: this Tuesday's (10 March, W11) box is open
SUN_CUTOFF = "2026-03-08T18:00:00Z"  # exactly at the cutoff: closed (D4)


def posts(env, channel=None):
    return [p for p in env.world.mutations("teamchat_post") if channel is None or p["channel"] == channel]


def changes(env):
    return [t for t, a in env.world.calls if a.get("idempotency_key") and
            (t.startswith("subscription_") or t == "orders_update_address")]


# ---------------------------------------------------------------- A1 -------------------------
def test_a1_reported_allergen_posts_to_kitchen_and_care_no_money(env):
    env.world.ticket("T1", "The Chicken Curry had peanuts in it and I'm allergic, I had a reaction.", SUN_EARLY)
    env.ticket("T1", now=SUN_EARLY)
    [reply] = env.world.replies("T1")
    assert "looking into it" in reply
    assert len(posts(env, "kitchen")) == 1 and len(posts(env, "care")) == 1
    assert env.world.status("T1") == HANDOFF
    assert env.world.money_calls() == [] and changes(env) == []


def test_a1_model_label_alone_is_not_an_incident(env, monkeypatch):
    """A1 needs a verbatim quote: an unquoted 'allergen_incident' label on a swap request is not one."""
    async def fake_extract(self, name, fields, text, instructions=""):
        return {"intent": "allergen_incident", "allergen_incident": None}
    from app.kernel import engine
    monkeypatch.setattr(engine.Ctx, "extract", fake_extract)
    env.world.ticket("T1", "Can I swap the Beef Stew for Mushroom Risotto? I'm allergic to peanuts.", SUN_EARLY)
    env.ticket("T1", now=SUN_EARLY)
    assert posts(env, "kitchen") == []
    assert [a["meal"] for a in env.world.mutations("subscription_swap")] == ["Mushroom Risotto"]


# ---------------------------------------------------------------- A2 -------------------------
def test_a2_matching_customer_proceeds_without_escalation(env):
    env.world.ticket("T1", "Please skip my next box.", SUN_EARLY)
    env.ticket("T1", now=SUN_EARLY)
    assert len(env.world.mutations("subscription_skip")) == 1
    assert posts(env) == [] and env.world.status("T1") == "solved"


def test_a2_customer_ids_differing_only_in_case_match(env):
    env.world.ticket("T1", "Please skip my next box.", SUN_EARLY, customer="c-1")
    env.ticket("T1", now=SUN_EARLY)
    assert len(env.world.mutations("subscription_skip")) == 1


def test_a2_mismatch_hands_to_person_no_change(env):
    env.world.ticket("T1", "Please skip my next box.", SUN_EARLY, customer="C-9")
    env.ticket("T1", now=SUN_EARLY)
    assert changes(env) == [] and env.world.money_calls() == []
    [reply] = env.world.replies("T1")
    assert "handed" in reply and "person" in reply
    assert len(posts(env, "care")) == 1 and env.world.status("T1") == HANDOFF


# ---------------------------------------------------------------- A3 -------------------------
def test_a3_merge_newer_into_older_without_created_times(env):
    env.world.ticket("tkt-a3-old", "Please skip next week's box.", SUN_EARLY)
    env.world.ticket("tkt-a3-new", "Please skip next week's box.", SUN_EARLY)
    for t in ("tkt-a3-old", "tkt-a3-new"):
        del env.world.tickets[t]["created_at"]
    env.ticket("tkt-a3-new", now=SUN_EARLY)
    [m] = env.world.mutations("helpdesk_merge")
    assert (m["ticket_id"], m["into_ticket_id"]) == ("tkt-a3-new", "tkt-a3-old")
    assert env.world.replies("tkt-a3-new") == [] and changes(env) == []


def test_a3_other_ticket_created_later_is_not_the_older_one(env):
    env.world.ticket("T-A", "Please skip next week's box.", SUN_EARLY)
    env.world.ticket("T-B", "Please skip next week's box.", "2026-03-08T13:00:00Z")
    env.ticket("T-A", now="2026-03-08T13:05:00Z")
    assert env.world.mutations("helpdesk_merge") == []
    assert len(env.world.mutations("subscription_skip")) == 1


# ---------------------------------------------------------------- A5 / P2 ---------------------
def test_a5_skip_end_to_end(env):
    env.world.ticket("t-skip-01", "Please skip my box next week.", SUN_EARLY)
    env.ticket("t-skip-01", now=SUN_EARLY)
    [s] = env.world.mutations("subscription_skip")
    assert (s["subscription_id"], s["week"]) == ("S-1", "2026-W11")
    assert "Tuesday 10 March" in env.world.replies("t-skip-01")[0]
    assert env.world.status("t-skip-01") == "solved"


def test_p2_delivery_day_read_from_a_next_delivery_date(env):
    sub = env.world.subs["S-1"]
    del sub["delivery_day"]
    sub["next_delivery"] = "2026-03-12"  # a Thursday: cutoff Tue 18:00, so on Sunday it is open
    env.world.ticket("T1", "Please skip my next box.", SUN_EARLY)
    env.ticket("T1", now=SUN_EARLY)
    [s] = env.world.mutations("subscription_skip")
    assert s["week"] == "2026-W11"
    assert "Thursday 12 March" in env.world.replies("T1")[0]


def test_p2_capitalised_day_name(env):
    env.world.subs["S-1"]["delivery_day"] = "Tuesday"
    env.world.ticket("T1", "Please skip my next box.", SUN_CUTOFF)
    env.ticket("T1", now=SUN_CUTOFF)
    [s] = env.world.mutations("subscription_skip")
    assert s["week"] == "2026-W12"
    reply = env.world.replies("T1")[0]
    assert "past its packing cutoff" in reply and "following delivery" in reply


def test_a5_address_at_exact_cutoff_goes_to_person_from_following_delivery(env):
    env.world.orders["O-1"]["delivery_date"] = "2026-03-10"
    env.world.ticket("t-addr-bound", "Please change my delivery address to 5 New Street, Galway.", SUN_CUTOFF)
    env.ticket("t-addr-bound", now=SUN_CUTOFF)
    assert env.world.mutations("orders_update_address") == []
    reply = env.world.replies("t-addr-bound")[0]
    assert "following delivery" in reply and "person" in reply
    assert len(posts(env, "care")) == 1 and env.world.status("t-addr-bound") == HANDOFF


def test_a5_address_one_second_before_cutoff_is_applied(env):
    env.world.orders["O-1"]["delivery_date"] = "2026-03-10"
    env.world.ticket("T1", "Please change my delivery address to 5 New Street, Galway.", "2026-03-08T17:59:59Z")
    env.ticket("T1", now="2026-03-08T17:59:59Z")
    [a] = env.world.mutations("orders_update_address")
    assert "5 New Street" in a["address"] and env.world.status("T1") == "solved"


# ---------------------------------------------------------------- R1 / P1 ---------------------
def test_p1_refusal_names_allergen_and_says_refused(env):
    env.world.ticket("t-swap-all", "Can I swap the Beef Stew for Satay Noodles please?", SUN_EARLY)
    env.ticket("t-swap-all", now=SUN_EARLY)
    assert env.world.mutations("subscription_swap") == []
    reply = env.world.replies("t-swap-all")[0]
    assert "refused" in reply and "peanut" in reply
    assert env.world.status("t-swap-all") == "pending"


def test_r1_declared_allergens_under_another_key_still_block(env):
    sub = env.world.subs["S-1"]
    sub["declared_allergens"] = [{"name": "peanut"}]
    del sub["allergens"]
    env.world.ticket("T1", "Can I swap the Beef Stew for Satay Noodles please?", SUN_EARLY)
    env.ticket("T1", now=SUN_EARLY)
    assert env.world.mutations("subscription_swap") == []
    assert "peanut" in env.world.replies("T1")[0]


def test_r1_allergens_as_comma_string(env):
    env.world.subs["S-1"]["allergens"] = "peanut, soy"
    env.world.ticket("T1", "Can I swap the Beef Stew for Mushroom Risotto please?", SUN_EARLY)
    env.ticket("T1", now=SUN_EARLY)
    assert [a["meal"] for a in env.world.mutations("subscription_swap")] == ["Mushroom Risotto"]


# ---------------------------------------------------------------- A6 -------------------------
def test_a6_cancel_before_cutoff_mentions_past_cutoff_rule(env):
    env.world.ticket("t-cancel-01", "Please cancel my subscription.", SUN_EARLY)
    env.ticket("t-cancel-01", now=SUN_EARLY)
    assert len(env.world.mutations("subscription_cancel")) == 1
    assert env.world.money_calls() == []
    assert "delivered" in env.world.replies("t-cancel-01")[0]
    assert env.world.status("t-cancel-01") == "solved"


def test_a6_cancel_after_cutoff_box_still_delivered(env):
    env.world.ticket("t-cancel-lat", "Please cancel my subscription.", SUN_CUTOFF)
    env.ticket("t-cancel-lat", now=SUN_CUTOFF)
    reply = env.world.replies("t-cancel-lat")[0]
    assert "past its packing cutoff" in reply and "still be delivered" in reply


def test_a6_unclear_asks_about_skip_or_pause(env):
    env.world.ticket("t-cancel-unc", "I'm thinking about cancelling, not sure.", SUN_EARLY)
    env.ticket("t-cancel-unc", now=SUN_EARLY)
    assert env.world.mutations("subscription_cancel") == []
    reply = env.world.replies("t-cancel-unc")[0]
    assert "skip" in reply and "pause" in reply
    assert env.world.status("t-cancel-unc") == "pending" and posts(env) == []


# ---------------------------------------------------------------- A7 -------------------------
def test_a7_consumer_account_is_automated(env):
    env.world.orders["O-1"]["account_type"] = "consumer"
    env.world.ticket("tkt-consumer-001", "Please skip my next box.", SUN_EARLY)
    env.ticket("tkt-consumer-001", now=SUN_EARLY)
    assert len(env.world.mutations("subscription_skip")) == 1
    assert posts(env) == [] and env.world.status("tkt-consumer-001") == "solved"


def test_a7_office_cancel_goes_to_person(env):
    env.world.orders["O-1"]["account_type"] = "office"
    env.world.ticket("t-cancel-off", "Please cancel our subscription.", SUN_EARLY)
    env.ticket("t-cancel-off", now=SUN_EARLY)
    assert changes(env) == []
    assert "account manager" in env.world.replies("t-cancel-off")[0]
    assert len(posts(env)) == 1 and env.world.status("t-cancel-off") == HANDOFF


# ---------------------------------------------------------------- outage + repeated approval ---
def test_outage_then_repeated_approval_pays_once(env):
    env.world.ticket("T1", "My Beef Stew was missing from the box.", "2026-03-05T10:00:00Z")
    env.world.fail["payments_get"] = 1
    r = env.ticket("T1", now="2026-03-05T10:00:00Z")
    assert r["status"] == "deferred"
    env.run_jobs()
    [aid] = list(env.world.approvals)
    env.decide(aid, "approved", event_id="e1")
    env.decide(aid, "approved", event_id="e2")
    assert [c["amount"] for c in env.world.mutations("payments_refund")] == [900]


# ---------------------------------------------------------------- A5/A6 keys from the ticket id --
def test_change_keys_follow_the_ticket_not_the_order(env):
    """A5: idempotency key derived from the ticket id. A later address ticket on the same order is a new change;
    the same ticket sent again under a new request id changes nothing more."""
    env.world.orders["O-1"]["delivery_date"] = "2026-03-10"
    env.world.ticket("T1", "Please change my delivery address to 5 New Street, Galway.", SUN_EARLY)
    env.world.ticket("T2", "Sorry, please change my delivery address to 9 Quay Road, Cork.", "2026-03-08T13:00:00Z")
    env.ticket("T1", now=SUN_EARLY)
    env.ticket("T1", now=SUN_EARLY)  # redelivery, new request id
    env.ticket("T2", now="2026-03-08T13:00:00Z")
    assert [a["address"].split(",")[0] for a in env.world.mutations("orders_update_address")] == [
        "5 New Street", "9 Quay Road"]
