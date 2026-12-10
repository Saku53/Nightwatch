"""Rule engine: facts, features, condition evaluation, decision combining."""
import unicodedata
from datetime import datetime, timezone, timedelta

TZ = timezone(timedelta(hours=6))
OUT_TYPES = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
IN_TYPES = ("SALARY_CREDIT", "REMITTANCE_IN")
MONEY_TYPES = OUT_TYPES + IN_TYPES
SEV = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def parse_ts(s):
    return datetime.fromisoformat(s)


def jt(x):
    """JSON type tag. bool is NOT a number."""
    if isinstance(x, bool):
        return "b"
    if isinstance(x, (int, float)):
        return "n"
    if isinstance(x, str):
        return "s"
    if x is None:
        return "z"
    return "o"


def isnum(x):
    return jt(x) == "n"


def dig(d, path):
    cur = d
    for p in path.split("."):
        if isinstance(cur, dict) and p in cur:
            cur = cur[p]
        else:
            return None
    return cur


# --------------------------------------------------------------------------
# Feature registry  (see Rule Language keyword table)
# kind: count | sum | max | distinct | last | mins
# --------------------------------------------------------------------------
class F:
    def __init__(self, types, key, kind, window=None, inc=False, field=None, flt=None):
        self.types, self.key, self.kind = types, key, kind
        self.window, self.inc, self.field = window, inc, field
        self.flt = flt or (lambda e: True)


FEATS = {}


def reg(name, *a, **k):
    FEATS[name] = F(*a, **k)


def _fail(e):
    return e.get("success") is False


def _ok(e):
    return e.get("success") is True


for n in (10, 15, 20, 25, 30):
    reg(f"f.out_count_{n}m", OUT_TYPES, "account_id", "count", n)
reg("f.out_cnt_60m", OUT_TYPES, "account_id", "count", 60)
for n in (15, 30, 60, 90):
    reg(f"f.out_sum_{n}m", OUT_TYPES, "account_id", "sum", n, field="amount")
reg("f.out_sum_30m_inc", OUT_TYPES, "account_id", "sum", 30, inc=True, field="amount")
reg("f.out_new_sum_90m", ("TRANSFER",), "account_id", "sum", 90, field="amount",
    flt=lambda e: dig(e, "counterparty.first_seen") is None)
reg("f.agents_90m", ("MFS_CASHOUT",), "account_id", "distinct", 90, inc=True, field="agent_id")
reg("f.bills_20m", ("BILL_PAY",), "account_id", "count", 20)
reg("f.card_30m", ("CARD_TXN",), "card_id", "count", 30)
reg("f.card_cnt_5m", ("CARD_TXN",), "card_id", "count", 5)
reg("f.card_count_10m", ("CARD_TXN",), "card_id", "count", 10)
reg("f.card_txn_15m", ("CARD_TXN",), "card_id", "count", 15)
reg("f.card_max_120m", ("CARD_TXN",), "card_id", "max", 120, inc=True, field="amount")
reg("f.card_max_30m", ("CARD_TXN",), "card_id", "max", 30, field="amount")
reg("f.cash_count_60m", ("MFS_CASHOUT",), "customer.id", "count", 60)
reg("f.cash_max_45m", ("MFS_CASHOUT",), "account_id", "max", 45, field="amount")
reg("f.cashouts_10m", ("MFS_CASHOUT",), "account_id", "count", 10)
reg("f.cp_senders_30m", ("TRANSFER",), "counterparty.account_id", "distinct", 30, inc=True, field="account_id")
reg("f.cust_amt_60m", ("TRANSFER", "LOGIN"), "customer.id", "sum", 60, field="amount")
reg("f.dev_big_60m", ("TRANSFER", "MFS_CASHOUT"), "device_id", "count", 60,
    flt=lambda e: isnum(e.get("amount")) and e["amount"] >= 10000)
reg("f.dev_fail_30m", ("LOGIN",), "device_id", "count", 30, flt=_fail)
reg("f.dev_people_60m", ("LOGIN", "TRANSFER"), "device_id", "distinct", 60, field="customer.id")
reg("f.devices_60m", ("LOGIN",), "customer.id", "distinct", 60, field="device_id")
reg("f.failed_25m", ("LOGIN",), "customer.id", "count", 25, flt=_fail)
for n in (20, 30, 45, 60):
    reg(f"f.failed_logins_{n}m", ("LOGIN",), "customer.id", "count", n, flt=_fail)
reg("f.last_memo", ("TRANSFER",), "account_id", "last", field="memo")
reg("f.last_out_memo", ("TRANSFER", "MFS_CASHOUT"), "account_id", "last", field="memo")
reg("f.last_reset_method", ("PASSWORD_RESET",), "customer.id", "last", field="method")
reg("f.new_device", ("DEVICE_CHANGE",), "customer.id", "last", field="new_device_id")
reg("f.mins_since_device_change", ("DEVICE_CHANGE",), "customer.id", "mins")
reg("f.mins_since_fail", ("LOGIN",), "customer.id", "mins", flt=_fail)
reg("f.mins_since_login", ("LOGIN",), "customer.id", "mins", flt=_ok)
reg("f.mins_since_out", OUT_TYPES, "account_id", "mins")
reg("f.mins_since_reset", ("PASSWORD_RESET",), "customer.id", "mins")
reg("f.mins_since_sim_swap", ("SIM_SWAP",), "customer.id", "mins")
reg("f.payers_60m", ("TRANSFER",), "counterparty.account_id", "distinct", 60, field="account_id")
reg("f.senders_15m", ("TRANSFER",), "counterparty.account_id", "distinct", 15, inc=True, field="account_id")
reg("f.senders_to_cp_60m", ("TRANSFER",), "counterparty.account_id", "distinct", 60, inc=True, field="account_id")
reg("f.small_card_10m", ("CARD_TXN",), "card_id", "count", 10,
    flt=lambda e: isnum(e.get("amount")) and e["amount"] <= 100)
reg("f.tr_max_60m", ("TRANSFER",), "account_id", "max", 60, field="amount")


def compute_feature(name, cur, t, history):
    sp = FEATS.get(name)
    if sp is None:
        return None
    kv = dig(cur, sp.key)
    if kv is None:
        return None
    lo = t - sp.window * 60 if sp.window else None
    items = []
    for h in history:
        if h["type"] not in sp.types:
            continue
        v = dig(h["e"], sp.key)
        if v is None or jt(v) != jt(kv) or v != kv:
            continue
        if lo is not None and not (lo <= h["t"] <= t):
            continue
        if not sp.flt(h["e"]):
            continue
        items.append(h)
    cur_q = sp.inc and cur.get("type") in sp.types and sp.flt(cur)
    k = sp.kind
    if k == "count":
        return len(items) + (1 if cur_q else 0)
    if k == "mins":
        return (t - items[-1]["t"]) // 60 if items else None
    if k == "last":
        return dig(items[-1]["e"], sp.field) if items else None
    vals = [dig(h["e"], sp.field) for h in items]
    if cur_q:
        vals.append(dig(cur, sp.field))
    if k == "distinct":
        return len({(jt(v), v) for v in vals if v is not None})
    nums = [v for v in vals if isnum(v)]
    if k == "sum":
        return sum(nums)
    if k == "max":
        return max(nums) if nums else None
    return None


# --------------------------------------------------------------------------
# Fact resolution for ONE money-out event
# --------------------------------------------------------------------------
class Ctx:
    def __init__(self, ev, dt, balance, history, fraud_payees):
        self.ev, self.dt, self.t = ev, dt, int(dt.timestamp())
        self.balance, self.history, self.fraud = balance, history, fraud_payees
        self.memo = {}

    def get(self, name):
        if name not in self.memo:
            self.memo[name] = self._resolve(name)
        return self.memo[name]

    def _resolve(self, name):
        ev = self.ev
        if name.startswith("event."):
            return dig(ev, name[6:])
        if name.startswith("f."):
            return compute_feature(name, ev, self.t, self.history)
        if name == "account.balance":
            return self.balance
        if name == "txn.hour":
            return self.dt.hour
        if name == "txn.geo_is_home":
            g = ev.get("geo")
            return None if g is None else (g == dig(ev, "customer.home_geo"))
        if name == "txn.amount_pct_of_monthly_avg":
            return ev["amount"] * 100 // max(1, dig(ev, "customer.avg_monthly_out") or 0)
        if ev.get("type") == "TRANSFER" and name.startswith("counterparty."):
            cp = ev.get("counterparty") or {}
            fs = cp.get("first_seen")
            if name == "counterparty.is_new":
                return fs is None
            if name == "counterparty.first_seen_days":
                if fs is None:
                    return None
                try:
                    d = datetime.strptime(fs, "%Y-%m-%d").date()
                except Exception:
                    return None
                return (self.dt.date() - d).days
            if name == "counterparty.confirmed_fraud":
                return cp.get("account_id") in self.fraud
            if name == "counterparty.mins_since_beneficiary_add":
                cid = dig(ev, "customer.id")
                for h in reversed(self.history):
                    if (h["type"] == "BENEFICIARY_ADD" and dig(h["e"], "customer.id") == cid
                            and dig(h["e"], "beneficiary.account_id") == cp.get("account_id")):
                        return (self.t - h["t"]) // 60
                return None
        return None  # anything undefined = missing


# --------------------------------------------------------------------------
# Conditions
# --------------------------------------------------------------------------
def _norm(s):
    return unicodedata.normalize("NFC", s).lower()


def leaf(fv, op, val):
    if op == "is_missing":
        return fv is None
    if fv is None:
        return False
    if op in ("eq", "neq"):
        if jt(fv) != jt(val):
            return False
        return fv == val if op == "eq" else fv != val
    if op in ("gt", "gte", "lt", "lte"):
        if jt(fv) != "n" or jt(val) != "n":
            return False
        return {"gt": fv > val, "gte": fv >= val, "lt": fv < val, "lte": fv <= val}[op]
    if op in ("in", "not_in"):
        if not isinstance(val, list):
            return False
        m = any(jt(x) == jt(fv) and x == fv for x in val)
        return m if op == "in" else not m
    if op == "contains_any":
        if jt(fv) != "s" or not isinstance(val, list):
            return False
        f = _norm(fv)
        return any(isinstance(x, str) and _norm(x) in f for x in val)
    return False


def eval_cond(c, get):
    if "all" in c:
        return all(eval_cond(x, get) for x in c["all"])
    if "any" in c:
        return any(eval_cond(x, get) for x in c["any"])
    if "not" in c:
        return not eval_cond(c["not"], get)
    return leaf(get(c["fact"]), c["op"], c.get("value"))


def collect_facts(c, out):
    if "all" in c:
        for x in c["all"]:
            collect_facts(x, out)
    elif "any" in c:
        for x in c["any"]:
            collect_facts(x, out)
    elif "not" in c:
        collect_facts(c["not"], out)
    else:
        out.append(c["fact"])


def run_rules(rules, get):
    """rules: already sorted by (priority, id), enabled only. Returns matched rules."""
    matched = []
    for r in rules:
        if eval_cond(r["when"], get):
            matched.append(r)
            if r["stop"]:
                break
    return matched


def combine(matched, default):
    """ASSUMPTION (check Participant Guidelines!): most severe decision among matched rules wins
    (DECLINE > HOLD > APPROVE); reason_codes = reasons of all matched rules in order, de-duplicated,
    NONE dropped. No match -> default decision / default reason."""
    if not matched:
        return default["decision"], [default["reason"]]
    dec = max((m["then"]["decision"] for m in matched), key=lambda d: SEV[d])
    reasons = []
    for m in matched:
        r = m["then"]["reason"]
        if r != "NONE" and r not in reasons:
            reasons.append(r)
    return dec, reasons or ["NONE"]
