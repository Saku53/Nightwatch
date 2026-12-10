"""Edge-case checks (ordering, duplicates, stale, validation, freeze, hold capacity, verdicts).
Needs a running server that has the seed rules (works with no LLM key). Usage: python tests/selftest.py [BASE]"""
import asyncio, json, sys, time
import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
N0 = json.load(open("Night_Watch_Night_0.json", encoding="utf-8"))
R2 = N0["deliveries"][4]["event"]["rules"]
SID = f"T-{int(time.time())}"


def cust(i):
    return {"id": f"C-{i}", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 900,
            "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Dhaka"}


def ev(seq, typ, hhmm, **kw):
    h, m = hhmm.split(":")
    return {"session_id": SID, "seq": seq, "type": typ, "ts": f"2026-12-10T{h}:{m}:00+06:00",
            "received_at": f"2026-12-10T{h}:{m}:01+06:00", **kw}


def tr(seq, hhmm, acct, i, amt, cp="X-9", rail="NPSB", fs=None):
    return ev(seq, "TRANSFER", hhmm, customer=cust(i), account_id=acct, amount=amt, rail=rail, device_id="D-1",
              geo="Dhaka", counterparty={"account_id": cp, "bank": "B", "name": "N", "first_seen": fs})


fails = 0


def check(name, cond, info=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name, "" if cond else info)
    fails += (not cond)


async def main():
    async with httpx.AsyncClient() as c:
        async def post(e, raw=None):
            r = await c.post(BASE + "/decide", content=raw if raw is not None else json.dumps(e), timeout=10)
            return r.status_code, r.json()

        start = ev(1, "SESSION_START", "22:30", config={
            "night_start": "2026-12-10T22:30:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 1, "gap_timeout_ms": 1500,
            "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                         {"account_id": "A-2", "customer_id": "C-2", "balance": 50000}],
            "rules": R2})
        s, b = await post(start); check("session start ack", s == 200 and b["decision"] == "ACK", b)
        s, b = await post(start); check("duplicate returns same", s == 200 and b["decision"] == "ACK")
        bad = json.loads(json.dumps(start)); bad["config"]["hold_capacity_per_hour"] = 9
        s, b = await post(bad); check("payload mismatch 409", (s, b.get("error")) == (409, "PAYLOAD_MISMATCH"), b)

        s, b = await post(None, raw="{nope"); check("malformed json", (s, b.get("error")) == (400, "MALFORMED_JSON"), b)
        e = ev(2, "NOPE", "22:31"); s, b = await post(e); check("unknown type", (s, b.get("error")) == (400, "UNKNOWN_TYPE"), b)
        e = tr(2, "22:31", "A-1", 1, -5); s, b = await post(e); check("negative amount invalid", (s, b.get("error")) == (400, "INVALID_FIELD"), b)
        e = tr(2, "22:31", "A-1", 1, 5); del e["amount"]; s, b = await post(e); check("missing amount", (s, b.get("error")) == (400, "MISSING_FIELD"), b)
        e = tr(2, "22:31", "A-77", 1, 5); s, b = await post(e); check("unknown account", (s, b.get("error")) == (400, "UNKNOWN_ACCOUNT"), b)
        e = ev(2, "SIM_SWAP", "22:31", customer=cust(1)); e["session_id"] = "nope"; s, b = await post(e); check("unknown session", (s, b.get("error")) == (400, "UNKNOWN_SESSION"), b)

        # out of order: send 4 (login fail #2) before 3 (login fail #1) before... then sim swap seq 2
        sim = ev(2, "SIM_SWAP", "22:35", customer=cust(1))
        l3 = ev(3, "LOGIN", "22:36", customer=cust(1), device_id="D-1", geo="Dhaka", success=False)
        l4 = ev(4, "LOGIN", "22:37", customer=cust(1), device_id="D-1", geo="Dhaka", success=False)
        r = await asyncio.gather(post(l4), post(l3), post(sim))
        check("out-of-order all ack", all(x[0] == 200 and x[1]["decision"] == "ACK" for x in r), r)

        t5 = tr(5, "22:40", "A-1", 1, 1000)
        s, b = await post(t5)
        check("hold by R-ATO-03", b.get("decision") == "HOLD" and b["matched_rules"] == ["R-ATO-03"] and b["balance_after"] == 99000, b)
        check("facts present", b["facts"]["f.failed_logins_45m"] == 2 and b["facts"]["counterparty.is_new"] is True, b.get("facts"))
        s, b = await post(tr(6, "22:41", "A-1", 1, 1000))
        check("decline+freeze by R-ATO-02 (prior outgoing payment)", b["decision"] == "DECLINE" and b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}] and b["matched_rules"] == ["R-ATO-02"], b)
        s, b = await post(tr(7, "22:42", "A-1", 1, 10, fs="2026-01-01"))
        check("frozen account declined", b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["balance_after"] == 99000, b)
        s, b = await post(ev(8, "SALARY_CREDIT", "22:43", customer=cust(1), account_id="A-1", amount=500, source="X"))
        check("credit into frozen account", b["decision"] == "APPROVE" and b["balance_after"] == 99500, b)
        s, b = await post(ev(9, "ANALYST_VERDICT", "22:44", ref_seq=5, verdict="FRAUD"))
        check("verdict ack", b["decision"] == "ACK", b)
        s, b = await post(ev(10, "SALARY_CREDIT", "22:45", customer=cust(1), account_id="A-1", amount=1, source="X"))
        check("fraud verdict released hold (+1000, plus the 1 Taka credit)", b["balance_after"] == 100501, b)

        # lost event: skip seq 11, send 12 -> processed after gap timeout; late 11 -> STALE_SEQ
        t0 = time.time()
        s, b = await post(ev(12, "SALARY_CREDIT", "22:47", customer=cust(2), account_id="A-2", amount=100, source="X"))
        dt = time.time() - t0
        check(f"gap timeout waited ~1.5s ({dt:.2f}s)", s == 200 and 1.3 < dt < 3, (s, b))
        s, b = await post(ev(11, "SALARY_CREDIT", "22:46", customer=cust(2), account_id="A-2", amount=100, source="X"))
        check("late copy of given-up slot is STALE_SEQ", (s, b.get("error")) == (409, "STALE_SEQ"), b)

        # hold capacity: cap 1 per hour already used at 22:xx
        await post(ev(13, "SIM_SWAP", "22:48", customer=cust(2)))
        await post(ev(14, "LOGIN", "22:49", customer=cust(2), device_id="D-2", geo="Dhaka", success=False))
        await post(ev(15, "LOGIN", "22:50", customer=cust(2), device_id="D-2", geo="Dhaka", success=False))
        s, b = await post(tr(16, "22:51", "A-2", 2, 1000, cp="X-8"))
        check("hold capacity exceeded -> approve", b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"] and b["matched_rules"] == ["R-ATO-03"], b)
        s, b = await post(tr(17, "23:05", "A-2", 2, 100000, cp="X-8"))
        check("insufficient funds", b["reason_codes"] == ["INSUFFICIENT_FUNDS"], b)
    print("\nALL PASS" if not fails else f"\n{fails} failed")

asyncio.run(main())
