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

---

## DBC 사용 지점 매핑 표 (초안)
아래 표는 “현재 코드에서 DBC 관련 상태를 어디서 쓰는지”와 “분리 후 어떤 DB를 써야 하는지”를 정리한 것입니다.

| 위치(파일:함수/영역) | 현재 사용 | 용도 | 분리 후 대상 | 메모/리스크 |
|---|---|---|---|---|
| `main_window_logic.py:load_dbc_file` | `window.db`, `window.db_filename`, `window.message_data` | DBC 로드/파싱/상태 갱신 | **main/bcu로 분기 필요** | 탭별로 로더를 분리하거나 `target` 파라미터 필요 |
| `main_window_logic.py:detect_dbc_structure` | `window.db.messages`, `window.uses_adjusted_id` | DBC 메시지 네이밍 구조 감지 | `uses_adjusted_id_main` 또는 `uses_adjusted_id_bcu` | DB마다 구조가 다를 수 있음 |
| `main_window_logic.py:update_message_list` | `window.message_data` | Single 메시지 리스트 구성 | `message_data_main` | BCU도 리스트를 쓸 거면 별도 필요 |
| `main_window_logic.py:update_graph_data_combo` | `window.message_data` | Single 그래프 콤보 구성 | `message_data_main` | BCU 그래프를 유지한다면 bcu용 콤보 필요 |
| `main_window_logic.py:update_message` | `window.db.get_message_by_name(...)` | Single “Update Message” 인코딩/송신 | `db_main` | `id_input` 기반 TX 조합 포함 |
| `main_window_logic.py:send_message` | `window.db.get_message_by_name(...)` | Single 주기/수동 송신 공통 | `db_main` | message_data_dicts도 main 기준 |
| `main_window_logic.py:send_messages_containing` | `window.db_filename`, `window.message_data` | Single 제어 키워드 메시지 선택 | `db_main_filename`, `message_data_main` | 파일명 기반 분기(common 여부)도 main 기준 |
| `main_window_logic.py:send_multi_messages` | `window.db.get_message_by_name(...)` | Multi 주기 송신 | `db_main` | 템플릿/슬롯도 main DBC 기준으로 고정 |
| `main_window_logic.py:send_common_message_to_ids` | `window.db.get_message_by_name(...)` | Common 슬롯 1회 송신 | `db_main` | 대상 ID는 슬롯 ID 집합(정책 유지) |
| `main_window_logic.py:handle_received_message` | `window.db.get_message_by_frame_id`, `decode_message`, `uses_adjusted_id` | RX decode → Single/Multi/BCU 갱신 | **정책 결정 필요** | “한 프레임을 main/bcu 모두 decode?”가 핵심 난이도 |
| `main_window_logic.py:scan_can_bus` | `window.db.get_message_by_name(...)` | Single Scan 동작 | `db_main` | 현재는 ID00/ID17 메시지 하드코딩 |
| `main_window_logic.py:scan_can_bus_bcu` | `window.db.get_message_by_name('ID17_01_REPORT_EN')` | BCU Scan 동작 | `db_bcu` | BCU는 bcu용 DBC를 강제 사용 |
| `main_window_logic.py:finish_scan_bcu` | `window.db.get_message_by_name('ID17_01_REPORT_EN')` | BCU Scan 종료 후 STATUS=0 | `db_bcu` | `STATUS` signal 존재/타입 검증 필요 |
| `main_window.py` Multi 슬롯(메시지/그래프 콤보 생성) | `self.db.messages`, `self.db.get_message_by_name(...)` | Multi UI 아이템 구성/그래프 cmd_id 계산 | `db_main` | BCU DB와 완전 분리 원칙이면 Multi는 main DB만 |
| `main_window.py` 템플릿 save/load | `self.db`(존재시 그래프 cmd_id 계산 등) | Multi 설정 저장/복원 | `db_main` | “DBC는 별도 로드” 정책에 따라, 템플릿 로드 후 DB 로드 시 재적용 UX 고려 |
| `bootloader_update.py` | `self.window.uses_adjusted_id` | RX frame_id 파싱 분기 | **main 기준 유지** | BCU에서 FW 업데이트 기능 제거했으므로 영향 제한적 |
| `main.py` | `window.load_dbc_file = ...`, `window.scan_can_bus = ...` | 과거/호환용 람다 | main/bcu 분기 시 정리 필요 | 현재 UI는 직접 버튼 연결이므로 제거/정리 검토 |

## RX 처리 정책 결정(분리 난이도 좌우)
DBC 분리에서 가장 큰 의사결정 포인트는 RX decode 방식입니다.

1) **이중 decode 시도(권장, 변경량 큼)**  
   - 프레임이 들어올 때 `db_main`으로 decode 시도 → 성공하면 main 갱신  
   - 같은 프레임을 `db_bcu`로도 decode 시도 → 성공하면 bcu 갱신  
   - 장점: 탭 비활성/활성과 무관하게 데이터가 올바른 DB로 흘러감  
   - 단점: decode 비용 증가 + “같은 frame_id를 양쪽 DB가 모두 해석 가능”하면 중복 갱신 가능(정책 필요)

2) **활성 탭 기준 decode(변경량 중간, 리스크 있음)**  
   - Single/Multi 활성 시 `db_main`만 decode, BCU 활성 시 `db_bcu`만 decode  
   - 장점: 구현이 단순  
   - 단점: 탭을 바꿔야 데이터가 갱신됨(사용자 기대와 충돌 가능)

3) **메시지/ID 기반 라우팅(변경량 큼, 유지보수 비용)**  
   - 특정 ID/프레임 범위는 bcu, 나머지는 main 같은 규칙으로 라우팅  
   - 장점: 중복 decode 방지  
   - 단점: 규칙이 DBC/프로토콜에 강하게 결합됨

