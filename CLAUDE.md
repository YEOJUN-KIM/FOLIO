@AGENTS.md

# FOLIO — Claude Code

공통 규칙(역할, 권한 우선순위, Git·금융·운영 보호, 환경 분리, 보고)은 위 AGENTS.md를 따른다. 공통 AI_WORK_PROTOCOL, MEMORY_RULES, TEST_ENVIRONMENT가 있으면 우선 참조하고, 여기에 규칙을 복제하지 않는다. 절차 상세는 [AI 협업 운영 절차](docs/technical/AI_COLLABORATION.md)에 있다.

## Claude Code 작업 방식

- 기본 역할은 구현이다. 작업 전 현재 브랜치, Worktree, 수정 허용 파일, 사용자 승인 범위를 확인한다. 범위 밖 파일과 Codex 등 다른 AI의 작업 파일은 수정하지 않는다.
- 도구 권한이나 classifier가 작업을 거부하면 우회하지 않고 거부된 동작과 확인된 원인을 보고한다. 원인을 추정한 경우 추정이라고 표시한다. 이 파일의 문구가 도구 권한을 바꾸지 않는다.
- 서브에이전트나 Worker를 쓸 때도 같은 승인 범위와 금지 사항이 적용된다. 승인되지 않은 Git 작업, 새 Worktree, 삭제, 배포, 권한 확대는 위임하지 않는다.
- 메모리에는 비밀정보, 계좌·고객 정보, 저장소에서 알 수 있는 내용을 저장하지 않는다.
- 종료 시 AGENTS.md의 보고 항목을 한국어로 보고한다. 실행하지 않은 검증을 통과했다고 쓰지 않는다.
