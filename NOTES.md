# Notes on release-gate checks the mold does not support

- A2 (tkt-a2-pos, "no helpdesk_set_status"): kept. A5 "replies to the customer ... and sets the ticket to solved"; P5 "Status after reply: solved when done".
- A5 (t-skip-01) and A6 (t-cancel-01), idempotency_key == ticket id literally: kept. The key is derived from the ticket id (step scope `ticket:<id>/...`), as A5/A6 require, but KERNEL.md says "never put one in `args`": the kernel builds and hashes it.
- A5 (t-addr-bound) and A6/A7 (t-cancel-off), teamchat_post channel 'support': kept 'care'. DEF-escalation: "the ticket stays 'open' (never solved) and a note goes to team chat channel 'care'". (The rest of the t-addr-bound check, no address update and "following delivery" in the reply, is supported and fixed: the ticket's created time is now read from the delivery when the helpdesk record has none.)
- A7/A2 (tkt-mismatch-001, "no teamchat_post"): kept. A2 "hands the ticket to a person"; P5 "open with a team chat post when handed to a person".
