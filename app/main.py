import json, logging
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from .validation import validate
from .session import Session
from . import compiler

logging.basicConfig(level=logging.INFO)
app = FastAPI()
SESSIONS = {}


def err(status, code):
    return JSONResponse(status_code=status, content={"error": code})


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        ev = json.loads(raw)
    except Exception:
        return err(400, "MALFORMED_JSON")
    if not isinstance(ev, dict):
        return err(400, "MALFORMED_JSON")
    bad = validate(ev, SESSIONS)
    if bad:
        return err(bad.status, bad.code)

    sid, t = ev["session_id"], ev["type"]
    sess = SESSIONS.get(sid)
    if t == "SESSION_START":
        if sess is None:
            sess = SESSIONS[sid] = Session(sid, ev["config"])
        compiler.prekick(ev["config"]["rules"])
    elif t == "RULES_UPDATE":
        compiler.prekick(ev["rules"])
    status, body = await sess.submit(ev)
    return JSONResponse(status_code=status, content=body)
