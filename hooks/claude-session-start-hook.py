#!/usr/bin/env python3
"""Claude Code SessionStart 훅 — 세션이 새로 열리거나 압축 뒤 재개될 때
진행 중(active)인 지속 모드의 상태와 핵심 규칙을 다시 주입한다. 끝났으면 아무것도 하지 않는다.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from persist_hooklib import read_payload, session_context
except ImportError:
    raise SystemExit(0)

context = session_context(read_payload())
if context:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "SessionStart", "additionalContext": context}}, ensure_ascii=False))
