"""Request validation -> (http_status, error_code) or None."""
import re
from datetime import datetime

TYPES = {"ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE", "LOGIN",
         "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE", "SALARY_CREDIT",
         "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER"}
SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class Bad(Exception):
    def __init__(self, code, status=400):
        self.code, self.status = code, status


def _int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def req(d, k):
    if k not in d or d[k] is None:
        raise Bad("MISSING_FIELD")
    return d[k]


def s(d, k):
    v = req(d, k)
    if not isinstance(v, str):
        raise Bad("INVALID_FIELD")
    return v


def i(d, k, positive=False):
    v = req(d, k)
    if not _int(v) or (positive and v <= 0):
        raise Bad("INVALID_FIELD")
    return v


def b(d, k):
    v = req(d, k)
    if not isinstance(v, bool):
        raise Bad("INVALID_FIELD")


def enum(d, k, allowed):
    if s(d, k) not in allowed:
        raise Bad("INVALID_FIELD")


def obj(d, k):
    v = req(d, k)
    if not isinstance(v, dict):
        raise Bad("INVALID_FIELD")
    return v


def ts(v):
    if not isinstance(v, str) or not TS_RE.match(v):
        raise Bad("INVALID_FIELD")
    try:
        datetime.fromisoformat(v)
    except Exception:
        raise Bad("INVALID_FIELD")


def customer(ev):
    c = obj(ev, "customer")
    s(c, "id"); enum(c, "segment", SEGMENTS); enum(c, "age_band", AGE_BANDS)
    i(c, "account_age_days"); i(c, "last_active_days"); i(c, "avg_monthly_out"); s(c, "home_geo")


def money_base(ev):
    customer(ev); s(ev, "account_id"); i(ev, "amount", positive=True)


def counterparty(ev):
    cp = obj(ev, "counterparty")
    s(cp, "account_id"); s(cp, "bank"); s(cp, "name")
    if "first_seen" not in cp:
        raise Bad("MISSING_FIELD")
    fs = cp["first_seen"]
    if fs is not None and (not isinstance(fs, str) or not DATE_RE.match(fs)):
        raise Bad("INVALID_FIELD")
    if fs is not None:
        try:
            datetime.strptime(fs, "%Y-%m-%d")
        except Exception:
            raise Bad("INVALID_FIELD")


def check_ruleset(rs):
    if not isinstance(rs, dict):
        raise Bad("INVALID_FIELD")
    req(rs, "rules")
    if not isinstance(rs["rules"], list):
        raise Bad("INVALID_FIELD")
    d = obj(rs, "default")
    s(d, "decision"); s(d, "reason")


def validate(ev, sessions):
    """ev is a dict. Returns None if valid, else Bad."""
    try:
        for k in ("session_id", "seq", "type", "ts"):
            req(ev, k)
        if not isinstance(ev["type"], str):
            raise Bad("INVALID_FIELD")
        if ev["type"] not in TYPES:
            raise Bad("UNKNOWN_TYPE")
        if not isinstance(ev["session_id"], str) or not ev["session_id"]:
            raise Bad("INVALID_FIELD")
        if not _int(ev["seq"]) or ev["seq"] < 1:
            raise Bad("INVALID_FIELD")
        ts(ev["ts"])
        if "received_at" in ev and ev["received_at"] is not None:
            ts(ev["received_at"])
        t = ev["type"]
        sess = sessions.get(ev["session_id"])
        if t != "SESSION_START" and sess is None:
            raise Bad("UNKNOWN_SESSION")

        if t == "SESSION_START":
            c = obj(ev, "config")
            ts(req(c, "night_start")); ts(req(c, "night_end"))
            i(c, "hold_capacity_per_hour"); i(c, "gap_timeout_ms")
            accs = req(c, "accounts")
            if not isinstance(accs, list):
                raise Bad("INVALID_FIELD")
            for a in accs:
                if not isinstance(a, dict):
                    raise Bad("INVALID_FIELD")
                s(a, "account_id"); s(a, "customer_id"); i(a, "balance")
            check_ruleset(obj(c, "rules"))
        elif t == "RULES_UPDATE":
            check_ruleset(obj(ev, "rules"))
        elif t == "ANALYST_VERDICT":
            i(ev, "ref_seq"); enum(ev, "verdict", VERDICTS)
        elif t == "BENEFICIARY_ADD":
            customer(ev)
            bn = obj(ev, "beneficiary"); s(bn, "account_id"); s(bn, "bank"); s(bn, "name")
        elif t == "BILL_PAY":
            money_base(ev); s(ev, "biller_category")
        elif t == "CARD_TXN":
            money_base(ev); s(ev, "card_id"); enum(ev, "entry_mode", ENTRY)
            m = obj(ev, "merchant"); s(m, "id"); s(m, "category"); s(m, "country")
        elif t == "DEVICE_CHANGE":
            customer(ev); s(ev, "old_device_id"); s(ev, "new_device_id")
        elif t == "LOGIN":
            customer(ev); s(ev, "device_id"); s(ev, "geo"); b(ev, "success")
        elif t == "MFS_CASHOUT":
            money_base(ev); s(ev, "agent_id"); s(ev, "geo")
            if ev.get("memo") is not None and not isinstance(ev["memo"], str):
                raise Bad("INVALID_FIELD")
        elif t == "PASSWORD_RESET":
            customer(ev); s(ev, "device_id"); s(ev, "method")
        elif t == "REMITTANCE_IN":
            money_base(ev); s(ev, "source_country")
        elif t == "SALARY_CREDIT":
            money_base(ev); s(ev, "source")
        elif t == "SIM_SWAP":
            customer(ev)
        elif t == "TRANSFER":
            money_base(ev); enum(ev, "rail", RAILS); s(ev, "device_id"); s(ev, "geo")
            counterparty(ev)
            if ev.get("memo") is not None and not isinstance(ev["memo"], str):
                raise Bad("INVALID_FIELD")

        # account checks (need the night's config)
        if t in ("BILL_PAY", "CARD_TXN", "MFS_CASHOUT", "REMITTANCE_IN", "SALARY_CREDIT", "TRANSFER"):
            if ev["account_id"] not in sess.balances:
                raise Bad("UNKNOWN_ACCOUNT")
            if t == "TRANSFER" and ev["rail"] == "INTERNAL" and ev["counterparty"]["account_id"] not in sess.balances:
                raise Bad("UNKNOWN_ACCOUNT")
    except Bad as e:
        return e
    return None
