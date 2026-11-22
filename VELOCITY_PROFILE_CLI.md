# 10 ms CSV 속도 프로파일 CLI

`velocity_profile_cli.py`는 `CAN_MSTG_Rev.3.0_common.dbc`의
`ID00_01_CMD_CTRL_VEL` 메시지를 이용해 모터 ID 1에 속도 명령을 10 ms마다
전송합니다.

- DBC 기본 프레임 ID: `0x001`
- 모터 ID 결합 규칙: `(node_id << 6) | dbc_frame_id`
- 모터 ID 1의 실제 송신 ID: `0x041` (standard 11-bit CAN)
- 속도 단위/범위: `RPM`, `-32768..32767`
- 기본 플래그: `EN=1`, `ALIVE_MODE=0`, `COG_MODE=0`
- `ALIVE_CNT`: 프레임마다 0..255 순환 증가
- 정상 종료, 오류, Ctrl+C 시: `CMD_VEL=0`, `EN=0`, `ALIVE_MODE=0`을
  기본 3회 전송
- 종료 확인: `GET_SRV_STATE` 요청 후 `SRV_State=0`, `ErrState=0` 응답 확인

## CSV 형식

한 행이 한 번의 10 ms 송신입니다. 권장 형식은 다음과 같습니다.

```csv
time_ms,speed_rpm
0,0
10,100
20,200
30,100
40,0
```

`time_ms`는 생략할 수 있습니다. 존재하면 모든 행이 정확히 10 ms 간격인지
검사합니다. 속도 헤더는 `speed_rpm`, `velocity_rpm`, `CMD_VEL`, `velocity`,
`speed`, `rpm`을 인식합니다. 헤더 없는 파일은 단일 속도 열만 허용합니다.
소수 RPM은 DBC 해상도에 맞춰 가장 가까운 정수 RPM으로 반올림합니다.

복사해서 사용할 수 있는 템플릿은
`profile/velocity_profile_template.csv`입니다.

## 먼저 검증하기

CAN 장치를 열지 않고 CSV, DBC, 인코딩 결과를 확인합니다.

```powershell
python .\velocity_profile_cli.py .\profile\velocity_profile_template.csv --dry-run
```

모터가 움직일 수 있는 실제 송신 명령은 사용하는 어댑터에 따라 다음과
같습니다.

```powershell
# Kvaser 채널 0
python .\velocity_profile_cli.py .\profile.csv --interface kvaser --channel 0

# PCAN 첫 번째 USB 채널
python .\velocity_profile_cli.py .\profile.csv --interface pcan --channel PCAN_USBBUS1

# CANable SLCAN (CAN 1 Mbps + serial 1 Mbps가 기본값)
# COM 번호는 Windows 장치 관리자에서 확인
python .\velocity_profile_cli.py .\profile.csv --interface canable --channel COM5

# CANable candleLight
python .\velocity_profile_cli.py .\profile.csv --interface gs_usb --channel 0
```

한 번 실행한 뒤 끝내지 않고 Ctrl+C까지 반복하려면 `--loop`, 정해진 횟수만
반복하려면 `--repeat N`을 사용합니다. 모든 CAN 프레임을 확인하려면
`--verbose`를 추가합니다.

```powershell
python .\velocity_profile_cli.py .\profile.csv --interface pcan --loop --verbose
```

`ALIVE_MODE`는 요청 조건에 따라 모든 프로파일 및 shutdown 프레임에서
항상 0으로 고정됩니다.

기본 DBC와 모터 ID는 각각
`dist/CAN_MSTG_Rev.3.0_common.dbc`, `1`입니다. 다른 경로나 ID를 시험할
때만 `--dbc`, `--node-id`를 지정하면 됩니다.

CANable SLCAN의 기본 통신값은 CAN bus `--bitrate 1000000`, serial port
`--slcan-baudrate 1000000`입니다. 다른 값을 써야 할 때만 두 옵션을 명시하면
됩니다. `--interface canable`과 `--interface slcan`은 동일하게 동작합니다.

## 종료 처리와 재실행

프로파일 종료 시 단순히 0 RPM만 보내면 `EN=1` 상태가 남을 수 있습니다.
이 CLI는 다음 shutdown 프레임을 `--shutdown-frames` 횟수만큼 전송합니다.

```text
CMD_VEL=0
EN=0
ALIVE_MODE=0
```

그 뒤 모터 ID 1 기준 `0x044 / GET_SRV_STATE=1` 요청을 보내고 `0x053 /
ID00_19_RSP_SRV_STATE`의 `SRV_State=0`, `ErrState=0`을 확인한 후 CAN을
닫습니다. 기본 확인 timeout은 1000 ms이며 `--servo-off-timeout-ms`로
변경할 수 있습니다. timeout 또는 `ErrState=1`이면 종료 코드는 실패가 됩니다.

`0x07E / ID00_62_RSP_PPK_STATUS`의 `PPK_OK`는 `!SRV0.Err`이므로 SERVO
ON/OFF를 직접 나타내지 않습니다. clean shutdown 이후 기대값은
`CANALIVE_STATUS=0`, `PPK_OK=1`입니다. 이미 `CANALIVE_STATUS=1`,
`PPK_OK=0` 상태라면 ERR CLEAR 또는 보드 재부팅 후 다시 실행해야 합니다.

## 타이밍 주의

송신 시각은 누적 `sleep(0.01)` 대신 단조 증가 절대시각을 기준으로 계산하여
장시간 누적 오차를 줄였습니다. 다만 Windows의 일반 Python 프로세스는
hard real-time 환경이 아니므로 10 ms 주기의 무지터를 보장할 수 없습니다.
실행 종료 시 출력되는 `max lateness`와 `long-stall resets`를 확인하십시오.
