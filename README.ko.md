# persisto

지속 모드를 스킬+소울+훅으로

[English](README.md) · **한국어**

마감 있는 개발 작업을 **시도 → 검증 → 기록**으로 반복시키고, 마감·게이트·한도·기록을 스크립트가 강제한다.
ChatGPT/Codex의 Persistent mode를 복제하는 것이 아니라, 어떤 에이전트든 바깥에서 통제하는 제어판이다.
(Persistent mode 자체는 지원 모델의 Codex에서 `/persistent`나 `/goal`로 켤 수 있다.)

| 조각 | 하는 일 |
|---|---|
| `SOUL.md` | 시간 배분, 국면, 정체 시 전환, 기다릴 때 쉬기 |
| `SKILL.md` | 시도·검증·기록 반복, 게이트 규칙 |
| `scripts/persist.py` | 마감, 국면, 장부, 게이트, 판정, 체크포인트 |
| 훅 | 끝나지 않았으면 멈춤을 되돌리고, 위험한 명령을 막는다 |
| `scripts/watchdog.py` | 세션이 끝나도 다시 이어 붙인다 |

## 지원 상태

| 에이전트 | 상태 |
|---|---|
| Claude Code | 주 대상. 훅·가드·워치독·세션 잇기 모두 지원 |
| Codex | 워치독·병렬·검토 실행만. 가드 훅 없음, 재실행은 매번 새 세션. 샌드박스 때문에 `git commit`이 막힐 수 있다 |
| Antigravity CLI (`agy`) | 훅·가드·워치독 지원. 재실행은 매번 새 대화. 샌드박스는 폴더 밖 쓰기만 막고 네트워크는 막지 않는다 |
| Gemini CLI | 훅과 설치는 포함돼 있지만 **실제 실행은 확인하지 않았다**. 개인 사용자용 서비스는 2026-06-18 종료됐다 |

macOS와 Linux용이다. Python 3.9 이상, git이 필요하다.

## 설치

```bash
python3 install.py --project /path/to/repo --claude       # 프로젝트에 (CLAUDE.md 에 SOUL 포함)
python3 install.py --project /path/to/repo --antigravity  # 프로젝트에 (Antigravity)
python3 install.py --user --claude                        # 전역 (~/.claude 또는 $CLAUDE_CONFIG_DIR). SOUL은 기본 건너뜀
python3 install.py --user --claude --with-soul            # 전역 + ~/.claude/CLAUDE.md 에 SOUL 추가
python3 install.py --user --antigravity                   # 전역 (~/.gemini/config). SOUL은 넣지 않는다
```

다시 돌리면 중복 없이 갱신된다. 기존 `settings.json` / `hooks.json`은 보존하며 병합하고, 처음 한 번 `.persist-backup`으로 백업한다.
전역 설치(`--user`)는 다른 모든 대화에 영향을 주지 않도록 `CLAUDE.md` / `GEMINI.md`의 SOUL을 기본으로 넣지 않는다. 원하면 `--with-soul`, 이미 넣은 블록을 빼려면 `--no-soul`을 붙인다.
프로젝트와 전역 양쪽에 설치하면 훅이 두 번 돈다. 한쪽만 써라.

### 제거

```bash
python3 install.py --uninstall --project /path/to/repo --claude
python3 install.py --uninstall --user --claude
python3 install.py --uninstall --user --antigravity
```

기존 설정·다른 훅·SOUL 바깥 문구는 보존한다. 현재 설정이 백업과 같아지면 `.persist-backup`도 함께 지우고, 프로젝트에 `.persist/` 폴더가 남아 있으면 `.gitignore`의 `.persist/` 항목은 유지한다.

## 사용

Claude Code에서 `/persisto`로 시작하거나 "지속 모드로 해줘"라고 말한다.
작업·완료 조건·게이트·마감을 확인한 뒤 시작한다. 미리 적어 주려면 `templates/task-brief.md`를 채운다.

직접 시작하려면:

```bash
# 프로젝트 설치
P=.claude/skills/persisto/scripts
# 전역 설치 (Claude / Antigravity)
# P=~/.claude/skills/persisto/scripts
# P=~/.gemini/config/skills/persisto/scripts

python3 $P/persist.py init --task "auth 마이그레이션" \
  --done-when "auth 테스트 통과, 구 API 0건" \
  --gate 'npm test -- auth && ! grep -rn "oldAuth(" src' --hours 4
```

**게이트는 시작할 때 실패해야 한다.** 이미 통과하면 끝났는지 알 수 없어 거절한다.

끝나면 결과를 확인하고 가드를 푼다:

```bash
python3 $P/persist.py release
```

## 밤새 돌리기 — 워치독

```bash
python3 $P/watchdog.py --project . --agent claude --caffeinate
```

- 끝나면 판정을 보고, 아직이면 같은 세션을 이어서 재실행한다. 간격은 1분에서 15분까지 는다.
- 사용 한도에 걸리면 Claude가 알려 준 리셋 시각까지 쉰다.
- 완료·마감·막힘이면 보고할 시간(기본 5분)을 준 뒤 멈추고, 알림과 `HANDOFF.md`를 남긴다.
  마지막 보고는 `.persist/last-report.md`에 있다.
- Ctrl+C를 누르면 에이전트까지 함께 끝난다. 다시 실행하면 이어 간다.
- 기록도 변경도 없는 재실행이 5번 이어지면 멈춘다. 전체 재실행 상한은 20번이다.
- 맥이 잠들었다 깨면 잠든 시간만큼 마감을 늘린다 (`--no-extend-on-sleep`으로 끔).
- `--sandbox`를 붙이면 Claude의 셸 명령을 OS 샌드박스 안에서만 실행한다.

처음부터 밤샘으로 돌리지 말고 30분, 2시간 순으로 늘려라.

**맥 잠자기**: `--caffeinate`는 유휴 잠자기를 막는다. 뚜껑을 닫으면 잠들 수 있으니 열어 두고 전원을 연결하라.

## 명령어

| 명령 | 하는 일 |
|---|---|
| `init` | 시작. 게이트를 한 번 돌려 실패하는지 확인한다 |
| `status` / `decide` | 남은 시간, 국면, 판정 |
| `log` | 시도 기록. `--score`를 주면 정체 판정이 정확해진다 |
| `gate` | 검증 명령을 새로 실행. 통과하면 done, done 뒤에 실패하면 완료 취소 |
| `checkpoint` / `restore` | 작업 트리 저장 / 되돌리기. 스테이징과 커밋 기록은 건드리지 않는다 |
| `wait` | 외부 작업 대기. 마감을 넘겨 자지 않는다 |
| `quota` | 한도 사용률 기록 (`--used-percent` 또는 `--from-live`) |
| `block` / `handoff` / `notify` | 막힘 표시 / 인수인계 / 알림 |
| `release` | **사람 전용.** 가드 해제 |
| `resume` | **사람 전용.** 재개. `--extend-hours`, `--max-iterations`로 상한을 늘린다 |
| `finish` / `pause` / `extend` | **사람 전용** |
| `attach` | 새 세션이 지속 모드를 이어받는다 |

## 국면

남은 시간과 한도 중 더 빡빡한 쪽으로 정한다.

- **explore** (>50%) → **converge** (20~50%) → **verify** (5~20%) → **wrap-up** (≤5%) → **expired**
- 점수가 오르면 탐색을 40%까지 더 허용하고, 평평하거나 나빠지면 65%에서 수렴시킨다.
  검증과 마무리 시점은 점수가 미루지 못한다.

## 한도 예산

`--quota-cap-percent 60 --quota-start-percent 10`처럼 건다.

- 대화형: `hooks/claude-statusline.py`를 상태줄로 걸면 자동 반영된다. 기존 상태줄이 있으면 합쳐라.
- 워치독(Claude): 출력 스트림에 실린 사용률을 자동으로 기록한다. 문서에 없는 필드라 Claude Code가 바뀌면
  멈출 수 있다. `status`에 나오는 "확인" 시각이 오래됐다면 `quota --used-percent`로 직접 넣어라.
  확실히 묶으려면 마감, 시도 상한, `--agent-args "--max-budget-usd 20"`을 함께 써라.
- Codex·Gemini: 자동으로 읽지 못한다. 직접 넣어야 한다.

## 병렬 시도와 검토

```bash
python3 $P/parallel.py --project . --agent claude --count 3 --setup-command "npm ci"
python3 $P/review.py --project . --agent codex
```

- 병렬은 커밋 안 한 변경까지 담은 지금 상태에서 출발한다. 결과는 `.persist/parallel/<실행 id>/`에 있고
  시도마다 패치가 남는다. 병합은 하지 않는다. `--cleanup`은 패치를 남긴 워크트리와 브랜치만 지운다.
- 검토는 시작 커밋 이후의 모든 변경(커밋한 것, 새 파일 포함)을 본다. 결과는 `.persist/REVIEW.md`.

## `/goal`과 함께 쓰기

없어도 된다. 함께 쓴다면 `/goal`의 판정 모델은 파일을 읽지 않고 대화에 나온 내용만 보므로 이렇게 적어라.

```text
/goal persist.py status 출력에 "판정: done" 또는 "판정: stop" 이 보이면 끝이다.
```

## 테스트

```bash
python3 -B -m unittest discover -s tests
```

## 확인된 범위

- **확인함**: macOS (Python 3.9, 3.13), Linux CI (Ubuntu, Python 3.9·3.13), 단위·회귀 테스트 전체, 짧은 Claude Code·Antigravity 실제 세션.
- **아직 확인하지 않음**: Linux 실제 에이전트 세션, 몇 시간짜리 밤샘 실행, 실제 맥 잠자기·깨어남, Codex 실제 실행, Gemini CLI 실제 실행.

버전별 변경 사항은 `CHANGELOG.md`, 막는 것과 못 막는 것은 `SECURITY.md`, 라이선스는 MIT(`LICENSE`) 참조.
