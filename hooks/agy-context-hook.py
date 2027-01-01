#!/usr/bin/env python3
"""Antigravity PreInvocation 훅 — 턴이 시작될 때 진행 중인 지속 모드의 상태를 넣어 준다.

모델을 부를 때마다 실행되므로 턴의 첫 호출에서만 일한다.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from persist_hooklib import agy_payload, claim_unbound, read_payload, session_context
except ImportError:
    print("{}")
    raise SystemExit(0)

raw = read_payload()
context = ""
if not raw.get("invocationNum"):
    payload = agy_payload(raw)
    claim_unbound(payload)
    context = session_context(payload)
if context.startswith("[지속 모드 안내]") and (raw.get("initialNumSteps") or 0) > 1:
    context = ""  # 무관한 대화에는 처음 한 번만 알린다
print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": context}}]} if context else {},
                 ensure_ascii=False))
