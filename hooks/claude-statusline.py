#!/usr/bin/env python3
"""Claude Code 상태줄 스크립트 (선택) — 한도 사용률을 .persist/quota-live.json 에 남긴다.

Claude Code는 상태줄 스크립트에 rate_limits(five_hour/seven_day used_percentage)를
JSON으로 넘겨준다. 이 스크립트는 그 값을 프로젝트의 .persist/ 에 적어 두고,
persist.py 가 판정할 때마다 자동으로 읽는다.
대화형 화면에서만 갱신된다. 헤드리스(claude -p)에서는 상태줄이 돌지 않는다.

등록 (~/.claude/settings.json) — 기존 상태줄이 있으면 덮어쓰지 말고 합쳐라:
  "statusLine": {"type": "command", "command": "python3 ~/.claude/skills/persisto/hooks/claude-statusline.py"}

주의: rate_limits는 유료 플랜에서 첫 응답 뒤에 나타난다. 없으면 조용히 넘어간다.
"""
import json
import os
import sys
from pathlib import Path


def main():
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        payload = {}
    cwd = Path(
        (payload.get("workspace") or {}).get("current_dir")
        or payload.get("cwd")
        or os.getcwd()
    )
    limits = payload.get("rate_limits") or {}
    root = next((d for d in (cwd, *cwd.parents) if (d / ".persist/state.json").exists()), None)
    if limits and root:
        target = root / ".persist/quota-live.json"
        try:  # 읽는 쪽이 반쯤 쓴 파일을 보지 않게 바꿔치기한다
            tmp = target.with_name(f"quota-live.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(limits, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, target)
        except OSError:
            pass
    parts = []
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        v = (limits.get(key) or {}).get("used_percentage")
        if v is not None:
            parts.append(f"{label} {v:.0f}%")
    model = (payload.get("model") or {}).get("display_name", "")
    print(" · ".join([p for p in [model, *parts] if p]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
