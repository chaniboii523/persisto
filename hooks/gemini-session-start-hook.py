#!/usr/bin/env python3
"""Gemini CLI SessionStart 훅 — 진행 중인 지속 모드의 상태와 핵심 규칙을 다시 주입한다.
stdout에는 JSON 하나만. 넣을 것이 없으면 {} 를 낸다.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from persist_hooklib import read_payload, session_context
except ImportError:
    print("{}")
    raise SystemExit(0)

context = session_context(read_payload())
print(json.dumps({"hookSpecificOutput": {"additionalContext": context}} if context else {},
                 ensure_ascii=False))
