#!/usr/bin/env python3
"""Claude Code Stop 훅 — 지속 모드가 끝나지 않았으면 멈춤을 막는다.

등록: .claude/settings.json 의 hooks.Stop (install.py가 해 준다)
판정은 전부 persist.py stop-check 가 한다. 여기서는 형식만 바꾼다.
  - 상태가 없거나, active가 아니거나, 다른 세션의 것이면 그냥 멈춘다.
  - 기록(log) 없이 5번 넘게 멈추려 하면 풀어 준다. 기록 없는 루프는 고장 난 루프다.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from persist_hooklib import read_payload, stop_verdict
except ImportError:
    raise SystemExit(0)

block, reason = stop_verdict(read_payload())
if block:
    print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
