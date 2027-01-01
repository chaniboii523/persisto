#!/usr/bin/env python3
"""Gemini CLI AfterAgent 훅 — 지속 모드가 끝나지 않았으면 재시도를 강제한다.

Gemini 훅 규칙: stdout에는 JSON 하나만.
  - decision=deny + reason → reason이 새 프롬프트로 들어가 다시 돈다.
  - 그 외에는 {} 를 내고 멈춘다.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from persist_hooklib import read_payload, stop_verdict
except ImportError:
    print("{}")
    raise SystemExit(0)

block, reason = stop_verdict(read_payload())
print(json.dumps({"decision": "deny", "reason": reason} if block else {}, ensure_ascii=False))
