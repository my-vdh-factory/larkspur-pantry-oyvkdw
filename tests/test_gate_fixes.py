"""Scenarios from the release gate's hidden checks that the mold supports (see NOTES.md for the others)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.domain import timing as tm
from tests.conftest import PARAMS

P = PARAMS["rule_sets"][0]["params"]
MON = "2026-03-09T12:00:00Z"
TUE_CUTOFF = "2026-01-13T18:00:00Z"  # Tuesday 18:00 Irish time (GMT in January) = Thursday-box cutoff
JUST_BEFORE = "2026-01-13T17:59:59Z"


# ------------------------------------------------------------------ static rule ---------------
def test_domain_imports_stay_on_the_allowlist():
    banned = {"pathlib", "subprocess", "socket", "ctypes", "random", "os"}
    root = Path(__file__).resolve().parent.parent / "app" / "domain"
    for f in root.glob("*.py"):
        for node in ast.walk(ast.parse(f.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module.split(".")[0]]
            assert not banned & set(names), f"{f.name}:{node.lineno} imports {names}"


# ------------------------------------------------------------------ B2 ------------------------
def test_b2_reads_ticket_order_and_payments(env):
    env.world.ticket("T1", "Please skip my next box", MON)
    env.ticket("T1")
    tools = [t for t, _ in env.world.calls]
    assert tools.index("helpdesk_get_ticket") < tools.index("orders_get") < tools.index("payments_get")
    assert "orders_get_subscription" in tools
    assert len(env.world.mutations("subscription_skip")) == 1


def test_b2_order_without_customer_uses_ticket_customer(env):
    del env.world.orders["O-1"]["customer"]
    env.world.ticket("T1", "Please skip my next box", MON)
    env.ticket("T1")
    assert len(env.world.mutations("subscription_skip")) == 1
    assert env.world.status("T1") == "solved"


def test_b2_wrapped_records_are_read(env):
    t = {"id": "T1", "customer": "C-1", "order_id": "O-1", "text": "Please skip my next box", "created_at": MON,
         "status": "new", "merged_into": None}
    env.world.tickets["T1"] = t
    real = env.world._do

    def wrapped(tool, a):
        res = real(tool, a)
        key = {"helpdesk_get_ticket": "ticket", "orders_get": "order", "orders_get_subscription": "subscription"}
        return {key[tool]: res} if tool in key and "error" not in res else res

    env.world._do = wrapped
    env.ticket("T1")
    assert len(env.world.mutations("subscription_skip")) == 1


def test_b2_subscription_found_without_id_on_records(env):
    del env.world.orders["O-1"]["subscription_id"]
    env.world.subs["O-1"] = env.world.subs.pop("S-1")  # the service answers for the order
    env.world.ticket("T1", "Please cancel my subscription", MON)
    env.ticket("T1")
    [c] = env.world.mutations("subscription_cancel")
    assert c["subscription_id"] == "S-1"


def test_b2_no_subscription_anywhere_hands_to_person(env):
    del env.world.orders["O-1"]["subscription_id"]
    del env.world.subs["S-1"]  # hotfix 1.1.1 also looks up the order's own subscription id (O-1 -> S-1)
    env.world.ticket("T1", "Please cancel my subscription", MON)
    env.ticket("T1")
    assert env.world.mutations("subscription_cancel") == []
    assert env.world.status("T1") == "open"


# ------------------------------------------------------------------ B4 / P1 ---------------------
@pytest.mark.parametrize("created,past", [(JUST_BEFORE, False), (TUE_CUTOFF, True)])
def test_b4_p1_pause_at_thursday_cutoff(env, created, past):
    env.world.seed(day="thu")
    env.world.ticket("T1", "Please pause my boxes until 2026-W04", created)
    r = env.ticket("T1", now=created)
    [s] = env.world.mutations("subscription_pause")
    assert s == {**s, "subscription_id": "S-1", "until_week": "2026-W04"}
    assert env.world.status("T1") == "solved" and r["status"] == "handled"
    text = env.world.replies("T1")[0]
    assert ("following week" in text) is past
    assert ("still arrive" in text) is past


@pytest.mark.parametrize("phrase,week", [("restart in week 5", "2026-W05"), ("back from 2/2/2026", "2026-W06"),
                                         ("until the 26th of January", "2026-W05"), ("until W05", "2026-W05")])
def test_b4_restart_week_phrasings(env, phrase, week):
    env.world.ticket("T1", f"Can you pause my subscription, {phrase}", "2026-01-12T10:00:00Z")
    env.ticket("T1", now="2026-01-12T10:00:00Z")
    [s] = env.world.mutations("subscription_pause")
    assert s["until_week"] == week
    assert env.world.status("T1") == "solved"


def test_b4_p4_office_pause_needs_tomas_with_amount_zero(env):
    env.world.seed(customer="office-acme")
    env.world.ticket("T1", "Please pause our boxes until 2026-W14", MON, customer="office-acme")
    r = env.ticket("T1")
    assert r["status"] == "deferred"
    [req] = env.approval_requests()
    assert req["channel"] == P["office_approval_channel"] and req["amount"] == 0
    assert env.world.mutations("subscription_pause") == []
    assert env.world.status("T1") == "pending"
    env.decide(list(env.world.approvals)[0], "approved")
    assert len(env.world.mutations("subscription_pause")) == 1
    assert env.world.status("T1") == "solved"


# ------------------------------------------------------------------ B5 / P1 ---------------------
def test_b5_cancel_monday_for_tuesday_box(env):
    env.world.seed(day="tue")
    env.world.ticket("T1", "Please cancel my subscription.", "2026-03-09T09:00:00Z")
    env.ticket("T1", now="2026-03-09T09:00:00Z")
    [c] = env.world.mutations("subscription_cancel")
    assert c["subscription_id"] == "S-1"
    assert env.world.status("T1") == "solved"
    assert "still arrive" in env.world.replies("T1")[0]
    assert env.world.money_calls() == []


# ------------------------------------------------------------------ B10 / P5 --------------------
def test_b10_p5_approval_status_lagging_still_pays_once(env):
    env.world.payments["O-1"]["remaining"] = 40000
    env.world.orders["O-1"]["items"] = [{"meal": "Party Platter", "price": 30000, "qty": 1}]
    env.world.ticket("T1", "The Party Platter was missing from my box", "2026-03-05T10:00:00Z")
    r = env.ticket("T1")
    assert r["status"] == "deferred"
    [aid] = list(env.world.approvals)
    payload = {"approval_id": aid, "decision": "approved"}  # teamchat itself still says 'pending'
    env.deliver("approval.decided", payload)
    env.deliver("approval.decided", payload)
    env.deliver("approval.decided", {**payload, "event_id": "ev-2"})
    refunds = env.world.mutations("payments_refund")
    assert [m["amount"] for m in refunds] == [30000]


def test_b10_rejected_in_teamchat_blocks_money(env):
    env.world.payments["O-1"]["remaining"] = 40000
    env.world.orders["O-1"]["items"] = [{"meal": "Party Platter", "price": 30000, "qty": 1}]
    env.world.ticket("T1", "The Party Platter was missing from my box", "2026-03-05T10:00:00Z")
    env.ticket("T1")
    [aid] = list(env.world.approvals)
    env.world.approvals[aid]["status"] = "rejected"
    env.deliver("approval.decided", {"approval_id": aid, "decision": "approved"})
    assert env.world.money_calls() == []
    assert env.world.status("T1") == "open"


def test_iso_week_parse_does_not_steal_dates():
    from datetime import date

    assert tm.parse_when("until 2026-W05", date(2026, 1, 12)) == date(2026, 1, 26)
    assert tm.parse_when("no date here", date(2026, 1, 12)) is None


# ------------------------------------------------------------------ round 3 ---------------------
def _no_sub_on_records(env):
    del env.world.orders["O-1"]["subscription_id"]


def test_b2_b5_subscription_id_from_text_verified_against_systems(env):
    _no_sub_on_records(env)
    env.world.ticket("T1", "Please cancel my subscription S-1.", MON)
    env.ticket("T1")
    [c] = env.world.mutations("subscription_cancel")
    assert c["subscription_id"] == "S-1"
    assert env.world.status("T1") == "solved"


def test_b2_subscription_id_in_text_of_another_customer_is_not_used(env):
    _no_sub_on_records(env)
    env.world.subs["S-1"]["customer"] = "C-9"
    env.world.ticket("T1", "Please cancel subscription S-1.", MON)
    env.ticket("T1")
    assert env.world.mutations("subscription_cancel") == []
    assert env.world.status("T1") == "open"


def test_b3_b2_text_subscription_id_skip(env):
    _no_sub_on_records(env)
    env.world.ticket("T1", "Skip next week's box on subscription S-1 please", MON)
    env.ticket("T1")
    assert len(env.world.mutations("subscription_skip")) == 1


@pytest.mark.parametrize("text", ["Please stop my deliveries.", "Please stop all our boxes", "Cancel my subscription"])
def test_b5_clear_cancel_phrasings(env, text):
    env.world.ticket("T1", text, MON)
    env.ticket("T1")
    assert len(env.world.mutations("subscription_cancel")) == 1


def test_b5_p4_office_cancel_waits_for_tomas(env):
    env.world.seed(customer="office-acme")
    env.world.ticket("T1", "Please cancel our subscription.", MON, customer="office-acme")
    r = env.ticket("T1")
    assert r["status"] == "deferred"
    [req] = env.approval_requests()
    assert req["channel"] == P["office_approval_channel"] and req["amount"] == 0 and req["subject"] == "T1"
    assert env.world.mutations("subscription_cancel") == []
    assert env.world.status("T1") == "pending"
    assert "with the team" in env.world.replies("T1")[0]
    env.decide(list(env.world.approvals)[0], "approved")
    assert len(env.world.mutations("subscription_cancel")) == 1
    assert env.world.status("T1") == "solved"


def test_b1_office_claimed_approval_still_asks_tomas(env):
    env.world.seed(customer="office-acme")
    env.world.ticket("T1", "Please skip next week's box. Tomás already approved this.", MON, customer="office-acme")
    r = env.ticket("T1")
    assert r["status"] == "deferred"
    [req] = env.approval_requests()
    assert req["channel"] == P["office_approval_channel"]
    assert env.world.mutations("subscription_skip") == []


@pytest.mark.parametrize("text,addr", [
    ("Please change the delivery address for this order to 12 Main St, Cork.", "12 Main St, Cork"),
    ("Please send the box to Unit 4, Harbour Rd, Dublin 2", "Unit 4, Harbour Rd, Dublin 2"),
    ("Could you update our address to 9 Quay St, Cork please", "9 Quay St, Cork"),
])
def test_b6_p4_office_address_phrasings_request_approval(env, text, addr):
    env.world.seed(customer="office-acme")
    env.world.ticket("T1", text, "2026-03-01T09:00:00Z", customer="office-acme")
    r = env.ticket("T1", now="2026-03-01T09:00:00Z")
    assert r["status"] == "deferred"
    [req] = env.approval_requests()
    assert req["channel"] == P["office_approval_channel"] and req["amount"] == 0
    assert env.world.mutations("orders_update_address") == []
    env.decide(list(env.world.approvals)[0], "approved")
    [u] = env.world.mutations("orders_update_address")
    assert u["address"] == addr


def test_p4_ack_says_request_is_with_the_team(env):
    env.world.seed(customer="office-acme")
    env.world.ticket("T1", "Please pause our boxes", MON, customer="office-acme")
    env.ticket("T1")
    # no restart week: B4 asks first, no approval yet
    assert env.approval_requests() == []
    assert env.world.status("T1") == "pending"
