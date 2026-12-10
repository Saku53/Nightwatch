"""Replay a Night file against a running server and diff every graded field.
Usage: python tests/replay.py [BASE_URL] [NIGHT_JSON]"""
import asyncio, json, sys
import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
FILE = sys.argv[2] if len(sys.argv) > 2 else "Night_Watch_Night_0.json"


def diff(exp_status, exp, got_status, got):
    bad = []
    if exp_status != got_status:
        bad.append(f"status {got_status} != {exp_status}")
    if exp_status != 200 or got_status != 200:
        if exp.get("error") != got.get("error"):
            bad.append(f"error {got.get('error')} != {exp.get('error')}")
        return bad
    for k in ("decision", "reason_codes", "matched_rules", "actions", "balance_after"):
        if k in exp and exp[k] != got.get(k):
            bad.append(f"{k}: got {got.get(k)} expected {exp[k]}")
    for k, v in (exp.get("facts") or {}).items():
        if (got.get("facts") or {}).get(k) != v:
            bad.append(f"facts.{k}: got {(got.get('facts') or {}).get(k)} expected {v}")
    return bad


async def send(c, d, delay=0):
    await asyncio.sleep(delay)
    r = await c.post(BASE + "/decide", json=d["event"], timeout=10)
    return d, r


async def main():
    night = json.load(open(FILE, encoding="utf-8"))
    ds, i, fails = night["deliveries"], 0, 0
    async with httpx.AsyncClient() as c:
        r = await c.get(BASE + "/health")
        print("health:", r.status_code, r.text)
        while i < len(ds):
            d = ds[i]
            if d.get("wave") == "seq":
                batch = [d]; i += 1
                results = [await send(c, d)]
            else:  # a wave: send concurrently, in the wave's order, tiny stagger
                blk = d.get("block")
                batch = [x for x in ds[i:] if x.get("wave") == d["wave"] and x.get("block") == blk]
                i += len(batch)
                order = night["waves"][blk]["order"] if d["wave"] == "ooo" else None
                if order:
                    batch.sort(key=lambda x: order.index(x["event"]["seq"]))
                results = await asyncio.gather(*[send(c, x, 0.03 * n) for n, x in enumerate(batch)])
            for dd, r in results:
                bad = diff(dd["status"], dd["body"], r.status_code, r.json())
                tag = "OK  " if not bad else "FAIL"
                print(f'{tag} seq={dd["event"]["seq"]:<3} {dd["event"]["type"]:<14} {r.status_code}', *bad, sep="\n   " if bad else " ")
                fails += bool(bad)
    print("\nALL GOOD" if not fails else f"\n{fails} delivery(ies) differ")

asyncio.run(main())
