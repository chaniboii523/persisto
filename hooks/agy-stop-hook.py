#!/usr/bin/env python3
"""Antigravity Stop 훅 — 지속 모드가 끝나지 않았으면 계속하게 한다.

사람이 취소했거나 오류·한도로 끝난 턴, 하위 에이전트의 종료는 붙잡지 않는다.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from persist_hooklib import agy_payload, read_payload, stop_verdict
except ImportError:
    print("{}")
    raise SystemExit(0)

raw = read_payload()
root_id = raw.get("rootConversationId")
is_child = bool(root_id) and root_id != raw.get("conversationId")
normal_end = raw.get("terminationReason") in (None, "", "NO_TOOL_CALL")
block, reason = stop_verdict(agy_payload(raw)) if normal_end and not is_child else (False, "")
print(json.dumps({"decision": "continue", "reason": reason} if block else {}, ensure_ascii=False))
