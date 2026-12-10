"""Two scenarios the original selftest.py did not cover:

1. A LEGIT verdict on a HELD INTERNAL transfer must credit the RECEIVING account
   (Problem Statement Sec.10.4: "LEGIT turns the reservation into a final debit
   (captured), and on an INTERNAL transfer credits the receiving account.").
   selftest.py only exercised the FRAUD-verdict (refund-the-sender) path.

2. Two rules that match the SAME event with DIFFERENT decisions (one HOLD,
   one DECLINE), neither of which stops the other from being evaluated.
   Neither companion document (Problem Statement, Rule Language) states how to
   combine more than one matched decision into the single `decision` field the
   response schema requires, and no separate Participant Guidelines document
   was released for this round (confirmed against the event site). This test
   does NOT prove app/engine.py:combine() is "correct" -- there is nothing to
   check it against. It pins down and documents the CURRENT behavior (most
   severe decision wins: DECLINE > HOLD > APPROVE) so a future change to
   combine() cannot silently alter this without a human noticing, and so your
   team can describe this exact, deliberate choice if asked in the tie-break
   video.

Needs a running server that has the seed rules (works with no LLM key).
Usage: python tests/extra_checks.py [BASE]
"""
import asyncio, json, sys, time
import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
N0 = json.load(open("Night_Watch_Night_0.json", encoding="utf-8"))
R2 = N0["deliveries"][4]["event"]["rules"]

# The two extra rules seeded into app/seed_rules.json for scenario 2.
DUAL_RULES = {
    "version": "R-DUAL",
    "default": {"decision": "APPROVE", "reason": "NONE"},
    "rules": [
        {"id": "R-HOLD-X", "priority": 10, "enabled": True,
         "text": "If the transfer amount is 5000 Taka or more, hold it for the "
                 "analysts as mule activity, and keep checking the rest."},
        {"id": "R-DECLINE-Y", "priority": 20, "enabled": True,
         "text": "If the transfer rail is NPSB, decline it as a social "
                 "engineering scam, and don't check any further rules."},
    ],
}

fails = 0


def check(name, cond, info=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name, "" if cond else info)
    fails += (not cond)


def cust(i):
    return {"id": f"C-{i}", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 900,
            "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Dhaka"}


def ev(sid, seq, typ, hhmm, **kw):
    h, m = hhmm.split(":")
    return {"session_id": sid, "seq": seq, "type": typ, "ts": f"2026-12-10T{h}:{m}:00+06:00",
            "received_at": f"2026-12-10T{h}:{m}:01+06:00", **kw}


def tr(sid, seq, hhmm, acct, i, amt, cp, rail="NPSB", fs=None):
    return ev(sid, seq, "TRANSFER", hhmm, customer=cust(i), account_id=acct, amount=amt, rail=rail,
              device_id="D-1", geo="Dhaka",
              counterparty={"account_id": cp, "bank": "B", "name": "N", "first_seen": fs})


async def scenario_legit_internal_credit(c):
    """HOLD an INTERNAL transfer via R-ATO-03, then verdict it LEGIT: the
    destination account (not just the source) must receive the money."""
    sid = f"T-LEGIT-{int(time.time()*1000)}"

    async def post(e):
        r = await c.post(BASE + "/decide", json=e, timeout=10)
        return r.status_code, r.json()

    start = ev(sid, 1, "SESSION_START", "22:30", config={
        "night_start": "2026-12-10T22:30:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
        "hold_capacity_per_hour": 10, "gap_timeout_ms": 1500,
        "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                     {"account_id": "A-2", "customer_id": "C-2", "balance": 50000}],
        "rules": R2})
    s, b = await post(start)
    check("legit/internal: session start", s == 200 and b["decision"] == "ACK", b)

    sim = ev(sid, 2, "SIM_SWAP", "22:35", customer=cust(1))
    l1 = ev(sid, 3, "LOGIN", "22:36", customer=cust(1), device_id="D-1", geo="Dhaka", success=False)
    l2 = ev(sid, 4, "LOGIN", "22:37", customer=cust(1), device_id="D-1", geo="Dhaka", success=False)
    for e in (sim, l1, l2):
        await post(e)

    # INTERNAL transfer A-1 -> A-2, amount small enough to avoid R-ATO-02
    # (which would DECLINE+freeze and stop evaluation before R-ATO-03 runs).
    t5 = tr(sid, 5, "22:40", "A-1", 1, 1000, cp="A-2", rail="INTERNAL")
    s, b = await post(t5)
    check("legit/internal: held by R-ATO-03", b.get("decision") == "HOLD"
          and b["matched_rules"] == ["R-ATO-03"] and b["balance_after"] == 99000, b)

    s, b = await post(ev(sid, 6, "ANALYST_VERDICT", "22:45", ref_seq=5, verdict="LEGIT"))
    check("legit/internal: verdict ack", b["decision"] == "ACK", b)

    # Probe A-2's balance with a tiny SALARY_CREDIT and check balance_after.
    s, b = await post(ev(sid, 7, "SALARY_CREDIT", "22:46", customer=cust(2),
                          account_id="A-2", amount=1, source="X"))
    # Expected: 50000 (opening) + 1000 (captured transfer credited to receiver) + 1 (this credit)
    check("legit/internal: receiving account credited the captured amount",
          b["balance_after"] == 51001, b)


async def scenario_dual_match(c):
    """Two rules, different decisions, neither stops the other. Pins down the
    CURRENT combine() behavior (see module docstring) -- not a claim it's the
    one-true-correct behavior, since nothing documents the correct one."""
    sid = f"T-DUAL-{int(time.time()*1000)}"

    async def post(e):
        r = await c.post(BASE + "/decide", json=e, timeout=10)
        return r.status_code, r.json()

    start = ev(sid, 1, "SESSION_START", "22:30", config={
        "night_start": "2026-12-10T22:30:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
        "hold_capacity_per_hour": 10, "gap_timeout_ms": 1500,
        "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                     {"account_id": "A-2", "customer_id": "C-2", "balance": 50000}],
        "rules": DUAL_RULES})
    s, b = await post(start)
    check("dual-match: session start", s == 200 and b["decision"] == "ACK", b)

    # amount 10000 >= 5000 (matches R-HOLD-X) AND rail NPSB (matches R-DECLINE-Y)
    t2 = tr(sid, 2, "22:31", "A-1", 1, 10000, cp="X-9", rail="NPSB")
    s, b = await post(t2)
    check("dual-match: both rules matched, in evaluation (priority) order",
          b.get("matched_rules") == ["R-HOLD-X", "R-DECLINE-Y"], b)
    check("dual-match: most-severe-wins -> final decision is DECLINE",
          b.get("decision") == "DECLINE", b)
    check("dual-match: reason_codes carry both matched reasons, in order",
          b.get("reason_codes") == ["MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM"], b)
    check("dual-match: no freeze (neither matched rule asked for one)",
          b.get("actions") == [], b)
    check("dual-match: DECLINE does not debit the account",
          b.get("balance_after") == 100000, b)


async def main():
    async with httpx.AsyncClient() as c:
        await scenario_legit_internal_credit(c)
        await scenario_dual_match(c)
    print("\nALL PASS" if not fails else f"\n{fails} failed")


asyncio.run(main())
