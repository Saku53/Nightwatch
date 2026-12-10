# Night Watch (RUET Byte City hackathon)

Run locally:
    python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
    pip install -r requirements.txt
    export GEMINI_API_KEY=your_key                         # PowerShell: $env:GEMINI_API_KEY="your_key"
    uvicorn app.main:app --port 8000 --workers 1           # ALWAYS one worker: state lives in memory

Test:
    python tests/replay.py http://127.0.0.1:8000 Night_Watch_Night_0.json
    python tests/selftest.py http://127.0.0.1:8000
    python tests/extra_checks.py http://127.0.0.1:8000

app/main.py (HTTP) | validation.py (400/409) | session.py (ordering, balances, holds, freeze, verdicts)
engine.py (facts, features, operators, combine) | compiler.py + prompt.py (English -> rules via LLM)

## AI assistance

Built with assistance from an AI coding assistant (Claude) for code review,
bug-finding, and test-case authoring (tests/extra_checks.py). Every team
member can explain the request-validation, ordering/concurrency, rule-engine
and LLM-compilation flow in app/main.py, app/session.py, app/engine.py and
app/compiler.py.

## Known design decision: combining multiple matched rules

When more than one enabled rule matches the same event (no earlier match had
`stop: true`), app/engine.py:combine() resolves the single response
`decision` by taking the most severe decision among all matched rules
(DECLINE > HOLD > APPROVE), and merges `reason_codes` from every matched
rule in evaluation order, de-duplicated. Neither the Problem Statement nor
the Rule Language document states this combination rule explicitly, and no
separate rules document was released for this round. This is our team's
documented interpretation, not a stated requirement; tests/extra_checks.py
pins down and verifies this exact current behavior.
