"""English rule text -> compiled rule, via an LLM (Gemini or OpenAI), with cache + validation."""
import asyncio, json, os, re, time
import httpx
from .prompt import SYSTEM_PROMPT

GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
OPENAI_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4.1-mini")
BUDGET = float(os.getenv("COMPILE_BUDGET_S", "6.5"))

OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
DECS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}

_client = None
_cache = {}  # rule text -> asyncio.Task | compiled dict


class CompileError(Exception):
    pass


def client():
    global _client
    if _client is None:
        _client = httpx.AsyncClient()
    return _client


def load_seed():
    p = os.path.join(os.path.dirname(__file__), "seed_rules.json")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            for text, comp in json.load(f).items():
                _cache[text] = comp


load_seed()


def _isint(x):
    return isinstance(x, int) and not isinstance(x, bool)


def check_cond(c, depth=1):
    if depth > 8 or not isinstance(c, dict):
        raise ValueError("bad condition")
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        if not isinstance(c[k], list):
            raise ValueError(k + " must be a list")
        return {k: [check_cond(x, depth + 1) for x in c[k]]}
    if "not" in c:
        return {"not": check_cond(c["not"], depth + 1)}
    f, op = c.get("fact"), c.get("op")
    if not isinstance(f, str) or op not in OPS:
        raise ValueError(f"bad leaf {c}")
    v = c.get("value")
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if op in ("gt", "gte", "lt", "lte") and not _isint(v):
        raise ValueError(f"{op} needs integer value: {c}")
    if op in ("in", "not_in", "contains_any"):
        if not isinstance(v, list):
            raise ValueError(f"{op} needs list value: {c}")
        v = [int(x) if isinstance(x, float) and x.is_integer() else x for x in v]
    if op == "is_missing":
        v = None
    return {"fact": f, "op": op, "value": v}


def check_rule(o):
    if not isinstance(o, dict):
        raise ValueError("not an object")
    when = check_cond(o.get("when"))
    th = o.get("then") or {}
    if th.get("decision") not in DECS or th.get("reason") not in REASONS:
        raise ValueError(f"bad outcome {th}")
    freeze = bool(th.get("freeze")) and th["decision"] == "DECLINE"
    if not isinstance(o.get("stop"), bool):
        raise ValueError("stop must be boolean")
    return {"when": when, "then": {"decision": th["decision"], "reason": th["reason"], "freeze": freeze},
            "stop": o["stop"]}


def extract_json(txt):
    txt = txt.strip()
    txt = re.sub(r"^```(?:json)?|```$", "", txt, flags=re.M).strip()
    try:
        return json.loads(txt)
    except Exception:
        a, b = txt.find("{"), txt.rfind("}")
        return json.loads(txt[a:b + 1])


async def call_llm(user, timeout):
    if OPENAI_KEY:
        r = await client().post(
            "https://api.openai.com/v1/chat/completions", timeout=timeout,
            headers={"Authorization": f"Bearer {OPENAI_KEY}"},
            json={"model": OPENAI_MODEL, "temperature": 0, "max_tokens": 1500,
                  "response_format": {"type": "json_object"},
                  "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                               {"role": "user", "content": user}]})
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]
    if GEMINI_KEY:
        gc = {"temperature": 0, "responseMimeType": "application/json"}
        if GEMINI_MODEL.startswith("gemini-2.5"):
            gc["thinkingConfig"] = {"thinkingBudget": 0}
        r = await client().post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
            params={"key": GEMINI_KEY}, timeout=timeout,
            json={"systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                  "contents": [{"role": "user", "parts": [{"text": user}]}],
                  "generationConfig": gc})
        r.raise_for_status()
        return r.json()["candidates"][0]["content"]["parts"][0]["text"]
    raise CompileError("no LLM key configured (set OPENAI_API_KEY or GEMINI_API_KEY)")


async def _compile_text(text):
    deadline = time.monotonic() + BUDGET
    user = f"Rule text:\n{text}\n\nReturn the JSON object."
    last = None
    for attempt in range(3):
        left = deadline - time.monotonic()
        if left < 1.0:
            break
        try:
            raw = await call_llm(user, timeout=left)
            return check_rule(extract_json(raw))
        except CompileError:
            raise
        except Exception as ex:  # network, JSON, validation
            last = ex
            user = (f"Rule text:\n{text}\n\nYour previous answer was rejected: {ex}. "
                    f"Return a corrected JSON object.")
    raise CompileError(f"could not compile: {last}")


def get_compiled(text):
    """Return a Task/Future for this rule text (cached, de-duplicated)."""
    hit = _cache.get(text)
    loop = asyncio.get_running_loop()
    if isinstance(hit, dict):
        fut = loop.create_future()
        fut.set_result(hit)
        return fut
    if hit is not None:
        return hit

    async def run():
        try:
            res = await _compile_text(text)
            _cache[text] = res
            return res
        except BaseException:
            _cache.pop(text, None)
            raise

    task = asyncio.ensure_future(run())
    task.add_done_callback(lambda t: t.cancelled() or t.exception())  # silence "never retrieved"
    _cache[text] = task
    return task


def prekick(ruleset):
    """Start compiling as soon as the event arrives, so it is ready when its turn comes."""
    try:
        for r in ruleset.get("rules", []):
            if r.get("enabled") and isinstance(r.get("text"), str):
                get_compiled(r["text"])
    except Exception:
        pass


async def compile_ruleset(rs):
    enabled = [r for r in rs.get("rules", []) if r.get("enabled")]
    try:
        results = await asyncio.gather(*[get_compiled(r["text"]) for r in enabled])
    except Exception as ex:
        raise CompileError(str(ex))
    out = []
    for r, c in zip(enabled, results):
        out.append({"id": r["id"], "priority": r["priority"], **c})
    out.sort(key=lambda x: (x["priority"], x["id"]))
    return out
