# DBC 분리 사전 준비 정리 (Single/Multi vs BCU)

## 목표
- `Single`/`Multi` 탭에서 사용하는 DBC와 `BCU` 탭에서 사용하는 DBC를 **서로 독립적으로 로드/사용**하도록 분리한다.
- 즉, “DBC 로드”가 탭(또는 기능)별로 서로 영향을 주지 않도록 한다.

## 현재 구조(요약)
- `MainWindow`는 DBC를 단일 변수(`window.db`, `window.db_filename`, `window.message_data`, `window.uses_adjusted_id`)로 관리한다.
- 수신 처리(`handle_received_message`)는 단일 DBC로 decode 후,
  - Single UI 갱신
  - Multi 그래프 갱신
  - (BCU의 Scan 특수 동작 포함)
  를 함께 수행한다.

## 분리 방향(권장)
### 상태 변수 2세트로 분리
- `db_main`: Single + Multi용
- `db_bcu`: BCU용

함께 분리되는 연관 상태(예시)
- `db_main_filename` / `db_bcu_filename`
- `message_data_main` / `message_data_bcu` (DBC 파싱 dict, 키워드 송신/필터링에 사용)
- `uses_adjusted_id_main` / `uses_adjusted_id_bcu`

### DBC 로더 분기
- 기존 `load_dbc_file(window)`를 아래 중 하나로 변경
  1) `load_dbc_file_main(window)` / `load_dbc_file_bcu(window)`로 분리
  2) `load_dbc_file(window, target="main"|"bcu")` 형태로 target 파라미터 도입

## 주요 수정 포인트(체크리스트)
- `window.db` 접근처 전부를 “main vs bcu”로 매핑
- DBC 로드 후 후속 처리(메시지 리스트/그래프 콤보/구조 감지)도 대상 DB 기준으로 동작
- RX 처리(`handle_received_message`)의 정책을 확정
  - “프레임 1개를 두 DB 모두로 decode 시도” vs “활성 탭 기준으로 decode”
  - Multi 그래프/BCU Scan이 어떤 DB로 매칭/디코드할지 결정 필요
- UI에서 DBC Load 버튼을 main/bcu 각각의 로더로 연결
- Multi 템플릿은 msg/signal 이름만 저장하므로 “main DBC 기준 템플릿”으로 명시

## 후속 작업(표로 정리 예정)
- `window.db`(및 연관 상태) 사용 위치를 파일/함수 단위로 모두 나열하고,
  - 어떤 DB(`main`/`bcu`)로 갈지
  - 변경 난이도/리스크
  - 관련 UI/기능 영향
  을 표로 정리한다.

