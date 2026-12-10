"""One simulated night: ordering, state, money pipeline."""
import asyncio, json, logging
from .engine import (Ctx, OUT_TYPES, IN_TYPES, MONEY_TYPES, parse_ts, dig, run_rules, combine,
                     collect_facts)
from .compiler import compile_ruleset, CompileError

log = logging.getLogger("nightwatch")
_tasks = set()


def spawn(coro):
    t = asyncio.ensure_future(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    return t


def ack():
    return 200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def payload_key(ev):
    d = {k: v for k, v in ev.items() if k != "received_at"}
    return json.dumps(d, sort_keys=True, separators=(",", ":"))


class Pending:
    def __init__(self, ev, key):
        self.ev, self.key = ev, key
        self.fut = asyncio.get_running_loop().create_future()


class Session:
    def __init__(self, sid, cfg):
        self.sid = sid
        self.balances = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.cap = cfg["hold_capacity_per_hour"]
        self.gap = max(0.05, cfg["gap_timeout_ms"] / 1000.0)
        d = cfg["rules"].get("default") or {}
        self.default = {"decision": d.get("decision", "APPROVE"), "reason": d.get("reason", "NONE")}
        self.rules, self.fact_names = [], []
        self.frozen, self.fraud_payees = set(), set()
        self.holds, self.hold_used, self.decisions = {}, {}, {}
        self.history = []
        self.responses, self.payloads = {}, {}
        self.next, self.pending, self.given_up = 1, {}, set()
        self.lock = asyncio.Lock()
        self.timer = None

    # ------------------------------------------------------------ ordering
    async def submit(self, ev):
        key = payload_key(ev)
        seq = ev["seq"]
        if seq in self.responses:
            if self.payloads[seq] != key:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return self.responses[seq]
        if seq in self.pending:
            p = self.pending[seq]
            if p.key != key:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return await asyncio.shield(p.fut)
        if seq < self.next:
            return 409, {"error": "STALE_SEQ"}
        p = Pending(ev, key)
        self.pending[seq] = p
        spawn(self.drain())
        return await asyncio.shield(p.fut)

    async def drain(self):
        async with self.lock:
            while self.next in self.pending:
                seq = self.next
                p = self.pending.pop(seq)
                try:
                    res = await self.process(p.ev)
                except Exception:
                    log.exception("process failed seq=%s", seq)
                    res = (500, {"error": "INTERNAL"})
                self.responses[seq] = res
                self.payloads[seq] = p.key
                self.next = seq + 1
                p.fut.set_result(res)
            self._arm()

    def _arm(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.pending and self.next not in self.pending:
            self.timer = asyncio.get_running_loop().call_later(self.gap, self._gap_fire, self.next)

    def _gap_fire(self, expected):
        self.timer = None
        if self.next == expected and expected not in self.pending and self.pending:
            self.given_up.add(expected)
            self.next = expected + 1
            spawn(self.drain())

    # ------------------------------------------------------------ dispatch
    async def process(self, ev):
        t = ev["type"]
        dt = parse_ts(ev["ts"])
        if t == "SESSION_START":
            res = await self._set_rules(ev["config"]["rules"], first=True)
        elif t == "RULES_UPDATE":
            res = await self._set_rules(ev["rules"], first=False)
        elif t in MONEY_TYPES:
            res = self._money(ev, dt)
        elif t == "ANALYST_VERDICT":
            self._verdict(ev)
            res = ack()
        else:
            res = ack()
        self.history.append({"seq": ev["seq"], "type": t, "t": int(dt.timestamp()), "e": ev})
        return res

    async def _set_rules(self, rs, first):
        try:
            compiled = await compile_ruleset(rs)
        except CompileError as ex:
            log.warning("compile failed: %s", ex)
            if first:
                self.rules, self.fact_names = [], []
            return 422, {"error": "COMPILATION_FAILED"}
        d = rs.get("default") or {}
        self.default = {"decision": d.get("decision", "APPROVE"), "reason": d.get("reason", "NONE")}
        self.rules = compiled
        names = []
        for r in compiled:
            collect_facts(r["when"], names)
        self.fact_names = [n for n in dict.fromkeys(names) if not n.startswith("event.")]
        return ack()

    # ------------------------------------------------------------ analyst verdicts
    def _verdict(self, ev):
        ref, v = ev["ref_seq"], ev["verdict"]
        h = self.holds.get(ref)
        if h and h["open"]:
            h["open"] = False
            if v == "FRAUD":
                self.balances[h["acct"]] += h["amt"]
            elif h["to"] in self.balances:
                self.balances[h["to"]] += h["amt"]
        d = self.decisions.get(ref)
        if v == "FRAUD" and d and d["type"] == "TRANSFER" and d["cp"]:
            self.fraud_payees.add(d["cp"])

    # ------------------------------------------------------------ money
    def _money(self, ev, dt):
        t, acct, amt, seq = ev["type"], ev["account_id"], ev["amount"], ev["seq"]
        cp = dig(ev, "counterparty.account_id") if t == "TRANSFER" else None
        bal = self.balances[acct]

        def finish(dec, reasons, matched=(), actions=(), facts=None, expl=""):
            body = {"decision": dec, "reason_codes": reasons, "matched_rules": list(matched),
                    "actions": list(actions), "balance_after": self.balances[acct],
                    "explanation": expl}
            if facts is not None:
                body["facts"] = facts
            self.decisions[seq] = {"type": t, "decision": dec, "cp": cp}
            return 200, body

        if t in IN_TYPES:
            self.balances[acct] += amt
            return finish("APPROVE", ["NONE"], expl=f"Incoming {t}: {amt} credited.")
        if acct in self.frozen:
            return finish("DECLINE", ["ACCOUNT_FROZEN"], expl="Account is frozen.")
        if bal < amt:
            return finish("DECLINE", ["INSUFFICIENT_FUNDS"],
                          expl=f"Available balance {bal} is lower than amount {amt}.")

        ctx = Ctx(ev, dt, bal, self.history, self.fraud_payees)
        facts = {n: ctx.get(n) for n in self.fact_names}
        matched = run_rules(self.rules, ctx.get)
        dec, reasons = combine(matched, self.default)
        ids = [m["id"] for m in matched]

        hk = dt.strftime("%Y-%m-%d %H")
        if dec == "HOLD":
            if self.hold_used.get(hk, 0) >= self.cap:
                dec, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.hold_used[hk] = self.hold_used.get(hk, 0) + 1

        actions = []
        if dec == "DECLINE" and any(m["then"]["decision"] == "DECLINE" and m["then"]["freeze"] for m in matched):
            actions = [{"type": "FREEZE", "account_id": acct}]
            self.frozen.add(acct)

        if dec == "APPROVE":
            self.balances[acct] -= amt
            if t == "TRANSFER" and ev["rail"] == "INTERNAL" and cp in self.balances:
                self.balances[cp] += amt
        elif dec == "HOLD":
            self.balances[acct] -= amt
            self.holds[seq] = {"acct": acct, "amt": amt, "open": True,
                               "to": cp if (t == "TRANSFER" and ev["rail"] == "INTERNAL") else None}

        fs = ", ".join(f"{k}={json.dumps(v)}" for k, v in facts.items())
        expl = (f"{dec} by {', '.join(ids)} ({', '.join(reasons)}); facts: {fs}." if ids else
                f"{dec} by default ({', '.join(reasons)}); no rule matched; facts: {fs}.")
        return finish(dec, reasons, ids, actions, facts, expl)
