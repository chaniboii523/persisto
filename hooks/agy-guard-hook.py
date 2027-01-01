#!/usr/bin/env python3
"""Antigravity PreToolUse 훅 — 금지 명령 가드 래퍼.

Antigravity는 훅이 죽으면 도구를 그대로 실행한다(fail-open). 그래서 오류도 항상 exit 0 과 deny 로 답한다.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def main():
    from persist_hooklib import agy_payload, candidate_roots, read_payload
    raw = read_payload()
    payload = agy_payload(raw)
    try:
        from guard import check_payload
        return check_payload(payload)
    except Exception as e:  # 지속 모드가 있는데 가드가 죽으면 열어 주지 않는다
        return (not candidate_roots(payload),
                f"[지속 모드 가드] 가드 오류로 차단한다 ({type(e).__name__}). 사람이 확인해야 한다.")


try:
    allowed, reason = main()
except ImportError:
    allowed, reason = True, ""  # 가드 본체가 통째로 없으면 세션을 막지 않는다
print(json.dumps({} if allowed else {"decision": "deny", "reason": reason}, ensure_ascii=False))
