# MSTG MOT GUI SW (Python)

## 개요
이 프로젝트는 MSTG 드라이브 모듈 제어 및 펌웨어 업데이트를 위한 PyQt5 기반 Windows GUI 애플리케이션입니다.
CAN 장치와 연결하여 DBC 기반 메시지 송수신, 실시간 데이터 모니터링, 그래프 표시, 멀티 노드 제어, 부트로더/애플리케이션 업데이트를 수행할 수 있습니다.

주 사용 대상은 다음과 같습니다.
- Kvaser, PCAN 또는 CANable V2.0 Pro CAN 인터페이스를 사용하는 개발/시험 환경
- DBC 파일을 기반으로 CAN 메시지를 확인하거나 직접 송신해야 하는 환경
- HEX 파일을 이용해 드라이브 모듈을 업데이트해야 하는 환경

## 주요 기능
- Single 탭 기반 단일 노드 CAN 제어
- Multi 탭 기반 다중 노드 동시 제어 및 공통 메시지 전송
- BCU 탭 기반 별도 DBC 컨텍스트 운용
- DBC 파일 로드 및 메시지/시그널 목록 자동 구성
- CAN RX 데이터 실시간 표시 및 그래프 시각화
- Position / Velocity / Torque 제어 메시지 주기 송신
- JSON 기반 멀티 슬롯 템플릿 저장 및 로드
- Intel HEX 파일 기반 BootStrap / Normal Boot 업데이트
- Nuitka onefile 기반 단일 EXE 배포

## 프로젝트 구조
- `main.py`
  애플리케이션 진입점입니다. `QApplication` 생성, 메인 윈도우 초기화, 프로세스 우선순위 설정, 배포 환경용 DLL 검색 경로 준비를 담당합니다.
- `main_window.py`
  메인 UI를 정의합니다. 탭 구성, 버튼/입력창/그래프 위젯 생성, Multi/BCU 탭 전환, 공통 UI 상태 관리가 포함됩니다.
- `main_window_logic.py`
  DBC 파싱, CAN 메시지 인코딩/디코딩, 장치 연결, 그래프 갱신, 공통 메시지 전송, 메시지 목록 정렬 등의 비즈니스 로직이 들어 있습니다.
- `can_receiver.py`
  별도 스레드에서 CAN 메시지를 수신하고 UI 쪽으로 신호를 전달합니다.
- `bootloader_update.py`
  HEX 파일을 파싱하고 상태 머신 기반으로 업데이트 절차를 진행합니다.
- `custom_viewbox.py`
  pyqtgraph용 커스텀 ViewBox입니다.
- `app_version.py`
  애플리케이션 버전 문자열 관리용 모듈입니다.
- `build_nuitka_onefile.ps1`
  Nuitka onefile EXE를 생성하는 PowerShell 빌드 스크립트입니다.
- `dist_nuitka/`
  Nuitka 빌드 결과물이 생성되는 폴더입니다.
- `dist/`
  예제 DBC, JSON, HEX 등 테스트/운용 시 참고 가능한 리소스가 들어 있습니다.
- `hex/`
  별도 관리 중인 HEX 파일 리소스 폴더입니다.

## 실행 환경
권장 환경은 다음과 같습니다.
- OS: Windows 10/11
- Python: 3.14 계열에서 현재 동작 확인
- CAN 인터페이스: Kvaser, PCAN 또는 CANable V2.0 Pro
- 필수 드라이버:
  - Kvaser 사용 시 `canlib32.dll`을 제공하는 Kvaser 드라이버
  - PCAN 사용 시 `PCANBasic.dll`을 제공하는 Peak-System 드라이버
  - CANable SLCAN 사용 시 Windows 가상 COM 포트 드라이버
  - CANable candleLight 사용 시 WinUSB 또는 libusbK 드라이버

참고:
- EXE에는 `PCANBasic.dll`, `canlib32.dll`를 포함하도록 빌드했지만, 실제 장치 동작에는 해당 벤더 드라이버/런타임이 시스템에 정상 설치되어 있는 것이 안전합니다.
- PyQt5 기반 프로젝트이므로 Windows 데스크톱 환경이 필요합니다.

## Python 의존성
기본 실행에 필요한 주요 패키지는 다음과 같습니다.
- `PyQt5`
- `PyQt5_sip`
- `pyqtgraph`
- `python-can`
- `pyserial` (CANable SLCAN)
- `gs-usb`, `pyusb` (CANable candleLight)
- `cantools`
- `intelhex`
- `psutil`

설치는 아래와 같이 진행합니다.

```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

## 개발 환경에서 실행
프로젝트 루트에서 아래 명령으로 실행합니다.

```powershell
python main.py
```

실행 후 기본 사용 순서는 다음과 같습니다.
1. 상단에서 CAN Device, Channel과 Baudrate를 선택합니다.
2. `Connect` 버튼으로 장치에 연결합니다.
3. `Load DBC File`로 필요한 DBC를 불러옵니다.
4. Single / Multi / BCU 탭 중 필요한 작업 모드를 선택합니다.
5. 메시지 목록에서 메시지를 선택하고 시그널 값을 수정하거나 실시간 수신 데이터를 확인합니다.
6. 필요 시 그래프 항목을 선택하여 신호 변화를 시각화합니다.

### CANable V2.0 Pro 연결

- 출고 상태의 SLCAN 펌웨어는 `CANable V2 Pro (SLCAN)`을 선택합니다.
- 연결된 장비는 자동으로 탐지되며, 필요하면 `Detect CANable` 버튼을 누릅니다.
- 자동 탐지가 되지 않으면 장치 관리자에 표시되는 `COM` 포트를 Channel에 직접 입력합니다.
- 기본 CAN 통신 속도와 SLCAN Serial Baud는 모두 1 Mbps입니다.
- candleLight 펌웨어를 설치한 장비는 `CANable V2 Pro (candleLight)`을 선택하고 첫 번째 장비의 Channel을 `0`으로 설정합니다.
- 이 프로그램의 메시지는 Classic CAN 2.0 형식이며 CAN-FD 모드는 사용하지 않습니다.

### macOS에서 실행 (CANable)

- PyQt5 GUI는 macOS에서도 동작합니다(프로세스 우선순위 상향은 Windows에서만 적용).
- 프로젝트 루트에서 가상환경을 만들고 실행합니다.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python main.py
```

- CAN Device에서 `CANable V2 Pro (SLCAN)`을 고르면 `/dev/cu.usbmodem…` 포트가 자동 탐지됩니다.
- Kvaser·PCAN은 Windows 전용 드라이버가 필요해 macOS에서는 쓰지 않습니다.

## CANopen 탭 (CiA 402 Profile Velocity)

CANopen 모드(CANMode=1)로 설정된 드라이브를 상단 바에서 연결한 같은 CAN 장치로 제어합니다.
MSTG(DBC) 탭과 같은 수신 스레드를 공유하므로 CAN 포트를 따로 열지 않습니다.

- `Read Identity`: 0x1000/0x1018/0x100A/0x6041/0x1001 조회(NMT STOPPED이면 먼저 Pre-Op으로 바꿈)
- `Start Comm`: PRE-OP에서 SDO로 구동 해제·모드 3·목표 0 설정, PDO COB-ID 확인, 마스터 하트비트(노드 127)와
  SYNC(장치 0x1006 주기, RPDO1을 SYNC 직전 원자 송신) 시작, 0x1001이 0일 때 NMT OPERATIONAL(하트비트로 확인)
- `Servo ON` / `Servo OFF` / `Quick Stop` / `Fault Reset`, 목표 속도(rpm, `Max |rpm|`로 제한, 기본 1000)
- `Stop Comm`: 속도 0 → SWITCH ON DISABLED → NMT STOPPED 확인 → SYNC·하트비트 중지.
  `Disconnect`·창 닫기에서도 같은 순서로 먼저 정지합니다.
- 상태: NMT, CiA 402 상태, statusword, 모드, 실제/목표 속도, 603F, 1001, SYNC 간격, TPDO 수, EMCY 로그
- 속도 그래프(최근 30 s), EDS 객체 트리와 SDO 읽기/쓰기(쓰기는 확인 후 단발 전송)
- 기본 EDS: `eds/TRBO_CiA402_Profile_Velocity_Device.eds`(펌웨어 저장소 `Release/CANopen_Database`와 같은 파일)
- CANopen 통신을 시작하면 Single/Multi의 MSTG 주기 송신은 자동으로 멈춥니다.

프로토콜 시퀀스는 펌웨어 저장소 `Tools/CANopen/examples/python_canopen_cia402/common.py`(실기 검증)를 따릅니다.

## 탭별 동작 설명
### Single 탭
단일 노드를 기준으로 메시지를 조회/수정/송신하는 기본 운용 화면입니다.
- 메시지 목록 선택
- 시그널 값 편집 후 `Update Message`
- 특정 ID 기준 송수신
- Scan CAN Bus
- 그래프 2채널 표시
- 제어 모드(Position / Velocity / Torque) 주기 송신

### Multi 탭
여러 노드를 동시에 제어하는 화면입니다.
- 주기 송신 간격(ms) 설정
- 슬롯 추가 후 각 슬롯별 ID, TX 메시지, 그래프 대상 설정
- 공통 메시지를 활성 슬롯 ID 전체에 동시 전송
- 멀티 템플릿 JSON 저장/로드
- 그래프를 슬롯별로 분리하여 확인

### BCU 탭
BCU 전용 DBC 컨텍스트를 사용하도록 분리된 화면입니다.
- Single/Multi와 독립적인 DBC 로드 상태 유지
- BCU 전용 스캔 동작 사용
- 일반 제어 모드 및 FW 업데이트 버튼은 숨김 처리

## 펌웨어 업데이트 기능
애플리케이션은 두 가지 업데이트 흐름을 제공합니다.
- `BootStrap Update`
- `Normal FW Update`

공통 동작:
- HEX 파일 선택
- 상태 머신 기반 전송
- 진행률 다이얼로그 표시
- CAN 응답에 따라 레코드, 데이터 청크, CRC 순서 전송

주의 사항:
- 대상 ID 입력값이 올바르지 않으면 업데이트가 중단됩니다.
- 업데이트 중에는 CAN 수신 UI 갱신이 일시 정지될 수 있습니다.
- 실제 장비 연결 상태와 전원 상태를 반드시 확인한 뒤 수행해야 합니다.

## DBC / JSON / HEX 리소스
이 저장소에는 운용 및 시험에 참고할 수 있는 리소스가 포함되어 있습니다.
- `dist/*.dbc`: DBC 예시 파일
- `dist/*.json`: 멀티 슬롯 템플릿 예시 파일
- `dist/*.hex`, `hex/*.hex`: 펌웨어/부트 관련 HEX 파일

리소스 파일은 사내 자산일 가능성이 있으므로 외부 배포 전 사용 권한을 확인해야 합니다.

## Nuitka onefile 빌드
현재 프로젝트는 `main.py`를 기준으로 Nuitka onefile EXE를 생성하도록 정리되어 있습니다.
아이콘은 저장소 루트의 `HL.ico`를 사용합니다.

빌드 스크립트 실행:

```powershell
powershell -ExecutionPolicy Bypass -File .\build_nuitka_onefile.ps1
```

로그까지 저장하려면:

```powershell
powershell -ExecutionPolicy Bypass -File .\build_nuitka_onefile.ps1 *> .\nuitka_build.log
```

빌드 결과:
- 출력 폴더: `dist_nuitka/`
- 현재 생성 EXE: `dist_nuitka/MSTG_Drive_Module_Control_SW_Rev.2.0.0.exe`

빌드 스크립트에서 처리하는 항목:
- Nuitka `--standalone --onefile`
- `HL.ico` 아이콘 포함
- PyQt5 Qt 플러그인 포함
- `can.interfaces.pcan`, `can.interfaces.kvaser`, `can.interfaces.slcan`, `can.interfaces.gs_usb` 포함
- `psutil` 포함
- `PCANBasic.dll`, `canlib32.dll` 포함
- 불필요한 PySide6 / scipy / matplotlib / PIL 계열 제외

## 배포 시 참고 사항
- onefile EXE는 최초 실행 시 내부 압축 해제 과정 때문에 실행 시작이 다소 느릴 수 있습니다.
- PCAN/Kvaser/CANable 장치 사용 방식에 따라 해당 드라이버 설치 상태를 확인해야 합니다.
- 사내 보안 정책에 따라 EXE 배포 전 코드 서명이나 백신 예외 등록이 필요할 수 있습니다.

## Git 작업 메모
현재 브랜치에서 기능 개발 후 `main`으로 머지하는 흐름을 전제로 작업하고 있습니다.
배포 산출물이 필요한 경우 `dist_nuitka/`의 EXE를 함께 관리할 수 있습니다.
다만 대용량 바이너리 누적이 많아지면 저장소 크기가 빠르게 증가할 수 있으므로 릴리스 정책은 별도로 관리하는 것이 좋습니다.

## 라이선스 및 자산 주의
이 저장소에 포함된 DBC, HEX, 설정 파일, 장치 제어 로직은 내부 자산일 수 있습니다.
외부 반출 또는 외부 저장소 업로드 전에는 다음을 확인해야 합니다.
- 파일 반출 허용 여부
- 펌웨어/DBC 배포 권한
- 사내 보안 정책 및 라이선스 정책
