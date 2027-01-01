#!/usr/bin/env python3
"""Claude Code PreToolUse 훅 — 금지 명령 가드 래퍼."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def main():
    from persist_hooklib import candidate_roots, read_payload
    payload = read_payload()
    try:
        from guard import check_payload
        allowed, reason = check_payload(payload)
    except Exception as e:  # 지속 모드가 있는데 가드가 죽으면 열어 주지 않는다 (fail-closed)
        allowed = not candidate_roots(payload)
        reason = f"[지속 모드 가드] 가드 오류로 차단한다 ({type(e).__name__}). 사람이 확인해야 한다."
    return allowed, reason


try:
    allowed, reason = main()
except ImportError:
    allowed, reason = True, ""  # 가드 본체가 통째로 없으면 세션을 막지 않는다
if not allowed:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason}}, ensure_ascii=False))
