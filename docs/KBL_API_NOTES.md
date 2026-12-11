# 오늘의KBL — 수동 수집 및 저장 (1단계)

기존에 확인한 공급자 계약: `https://api.kbl.or.kr`, `Channel: WEB`,
`TeamCode: XX`, 최상위 JSON 배열.

| 공급자 GET 경로 | 저장 |
| --- | --- |
| `/season/list` | `glkey` 키로 시즌 코드·이름·등급·구분·경기 코드 및 시즌 시작/종료일을 저장. |
| `/common/teamList` | `teamCode` 키와 `teamCodeD`를 별개의 문자열로 저장. `teamName`과 `teamNameFull` 보존. |
| `/match/list` | 선택 시즌의 `gamedateStart`~`gamedateEnd`를 `fromDate`, `toDate`(YYYYMMDD)로 전달. `gmkey`의 시즌 간 유일성이 미확인이라 `(glkey, gmkey)`를 사용. |
| `/league/rank/team` | 공식 `rank`와 팀별 성적을 `(glkey, tcode)`로 저장. 공동 순위를 재계산하지 않음. |

경기 홈/원정은 `tcodeH/A`, 점수는 `scoreH/A`, 경기장명은 `stadiumname`이다.
수집한 객체 전체를 JSONB에 보존한다. 점수의 빈 문자열은 정규화된 정수 열에서
`NULL`이지만 원본 JSON의 빈 문자열과 JSON null은 그대로 구별된다.
`gameTime`, `gameEnd`, `playingQuarter`의 빈 문자열과 null은 정규화 응답에서도
보존한다. `"X"`나 미확인 시간/쿼터 코드는 해석하지 않는다.

상태는 `isEnded=1 → ENDED`, `(isStarted,isEnded)=(1,0) → LIVE`,
`(0,0) → SCHEDULED`, 그 외 `UNKNOWN`이다. 검증된 1군 정규시즌은 선택한
`glkey`와 `seasonGrade=1`, `gameCode="01"`, `seasonCategory="R"`을
모두 요구한다. D-League `D1`과 EASL `EA`는 일반 목록에서 제외한다.
다른 경기 단계는 원본과 함께 `UNKNOWN`으로 보존하고, 플레이오프 규칙은 추가하지 않았다.

순위의 경기 수는 승+패+무, 승률은 승/(승+패)이며 분모가 0이면 null이다.
순위 원본의 `lastRecord`는 정수 배열(예: `[1, 2, 3, 4, 5]`)이다.
정규화된 `last_record`는 JSONB 배열로 저장되고 API에서도 배열 그대로 반환된다.
기존 문자열과 null도 허용하며, 배열 요소가 문자열이나 불리언이면 해당 순위
응답을 거부한다.
순위 API에는 검증된 시즌 인자가 없으므로 KST 오늘 날짜를 포함하는 시즌 중
1군 정규시즌이 정확히 하나일 때만 현재 순위를 그 시즌으로 귀속한다.
순위 응답 자체의 시즌 식별이 없는 경우 이 귀속은 전제이며, 과거 시즌 순위를
추정하거나 수집하지 않는다.

## 실행과 안전성

승인된 DB에서 먼저 Alembic `20261205_0018`까지 적용한 뒤:

```powershell
python -m scripts.sync_kbl_data
```

시즌 → 구단 → 대상 시즌 선택 → 경기 → 순위 순서대로 처리한다.
시즌이 없거나 둘 이상이면 경기·순위를 호출하지 않는다. 배열이 비었거나 키가
중복되거나 형식이 잘못됐으면 해당 데이터 영역은 쓰지 않는다. 한 영역의
upsert는 한 트랜잭션이고, 한 영역 실패가 다른 영역의 정상 갱신을 되돌리지는 않는다.
응답에서 빠진 DB 행은 삭제하지 않는다. `429`·영구 HTTP 오류는 즉시 기록하고,
타임아웃·연결 실패·일시적인 서버 오류는 한 번만 재시도한다.

CLI는 전용 PostgreSQL advisory lock으로 수동 실행의 겹침을 차단한다.
전체 `SUCCESS`만 종료 코드 0이고 `PARTIAL`·`FAILED`는 1이다. 강제 종료된
실행은 이력에 `RUNNING`으로 남을 수 있고 각 영역의 커밋된 결과는 보존된다.
조회와 수집은 기존 사진 서비스의 데이터와 큐를 사용하지 않는다.

공식 플레이오프 식별자, `gmkey`의 전 시즌 유일성, 순위 응답의 공식 시즌
귀속, 제공자의 전체 시즌 범위 응답 제한은 미확정이다. 수동 수집 명령은
FCM을 발송하지 않고 아래 자동 관측 상태도 갱신하지 않는다.

## 경기 알림 1회 작업 (기본 비활성화)

`watch_kbl_games`는 수동 수집과 같은 PostgreSQL advisory lock을 사용한다.
`/season/list`로 KST 당일의 유일한 1군 정규시즌을 고르고, `/match/list`에는
시즌 안의 **전날~당일**만 요청한다. 사전 알림이 활성화되면 자정 직후 경기를
예약할 수 있도록 시즌 범위 내 **다음 날**까지 포함한다. 전날 경기는 이미 `LIVE`로 자동 관측된
경기의 자정 이후 종료를 확인하는 데 사용한다. 공급자 `429`는 그 실행을
즉시 실패시키고, 기존 HTTP 클라이언트는 네트워크·일시적인 서버 오류만
최대 한 번 재시도한다. `429`가 반복되면 예약 작업 주기를 늘리거나 일시 중단한다.

자동 관측은 `(isStarted,isEnded)`가 각각 `(0,0)`, `(1,0)`, `(1,1)`일 때만
예정·진행·종료로 인정한다. 누락, `(0,1)` 및 나머지는 `UNKNOWN`이다.
처음, `UNKNOWN` 직후, 장시간 중단 후에는 기준 상태만 저장한다. 예정→진행이면
시작, 진행→종료이면 종료, 최대 관측 간격 안의 예정→종료이면 종료만 기록한다.
동일 상태나 역행은 알림을 생성하지 않으며, 확정 종료는 되돌리지 않는다.
이미 `LIVE` 이상을 본 경기는 결측 뒤 `SCHEDULED`가 다시 들어와도 시작 알림이
재활성화되지 않는다.
수동 갱신과 기존 API의 `status` 규칙은 유지한다.

| 설정 | 기본값 | 의미 |
| --- | --- | --- |
| `KBL_GAME_WATCH_ENABLED` | `false` | 감지 CLI만 허용. FCM 호출 없음 |
| `KBL_PUSH_DISPATCH_ENABLED` | `false` | 발송 CLI만 허용. KBL 공급자 조회 없음 |
| `KBL_GAME_REMINDERS_ENABLED` | `false` | 감지·발송 양쪽에서 10분·5분 사전 알림을 별도로 허용 |
| `KBL_GAME_MAX_OBSERVATION_GAP_SECONDS` | `300` | 1분 주기 예시에서 짧은 지연은 허용하되 장시간 중단의 소급 알림은 차단 |
| `KBL_PUSH_EVENT_TTL_SECONDS` | `600` | 시작·종료 알림의 감지 후 유효 시간. 사전 알림은 예정 시각을 기준으로 별도 만료 |
| `KBL_PUSH_BATCH_SIZE` | `50` | 한 FCM 호출의 최대 기기 수. SDK 상한 500 이하 |

### 시작 10분·5분 전 알림

공개 `/match/list`의 미시작 정규 경기에서 `gameDate`(YYYYMMDD)와
`gameStart`(HHmm)가 실제 예정 날짜·시각으로 채워진 것을 확인했다.
예: `20261212`, `1400`은 공식 일정의 12월 12일 한국 현지 14:00과 일치한다.
정확한 날짜와 시간이 모두 있을 때만 KST로 해석하고 UTC로 저장한다.
`gameTime`, 기본 시각, 쿼터로 추정하지 않는다. 확인한 응답에 전용 연기·취소
필드는 없었다. 일정 변경·행 누락·유효하지 않은 시각·`UNKNOWN`은 예약 검증을
다시 하거나 미발송 예약을 취소하는 근거이지, 공식 취소 판정이 아니다.

정상 `SCHEDULED` 관측에서 아직 도달하지 않은 발송 시각만 예약한다
(임계 시각에 정확히 도달한 관측도 허용). 시작 10분 이벤트는
`[시작−10분, 시작−5분)`, 5분 이벤트는 `[시작−5분, 시작)`에만 발송한다.
감지가 처음 도달했을 때 이미 지나간 발송 시각의 이벤트는 소급 생성하지 않는다.
이전에 예약한 이벤트에만 해당 발송 구간이 적용된다. Dispatcher는 실제 발송 전
최신 자동 관측 시각(최대 관측 간격 설정 사용), 일정 버전·시각, 현재 경기 상태,
공식 구단명(`kbl_teams.full_name`) 및 기존 기기 조건을 다시 확인한다.
같은 시각이 결측 뒤 복구되더라도, 이미 취소한 이전 예약을 되살리지는 않는다.

예정 시각이 변경되면 같은 경기의 미발송 구버전 예약을 `SUPERSEDED` 처리하고
아직 지나지 않은 새 시각에만 예약한다. 먼저 발송한 10분 건이나
`SENDING` 건을 취소하거나 삭제하지 않는다. 실제 시작이 관측되면 남은 두
예약을 취소한다. Android TTL은 각 예약 구간의 남은 시간이며, 1초 미만에는 발송하지 않는다.

사전 알림은 `GAME_REMINDER_10`, `GAME_REMINDER_5` 타입을 사용하며 기존
데이터 키는 그대로다. 현재 기존 Android 빌드는 시작·종료 타입만 수신 처리한다.
**두 신규 타입을 지원하는 앱이 확인될 때까지 이 플래그를 양쪽 CLI에서 끈다.**
해당 플래그를 두 작업 모두에 별도로 전달해야 감지와 발송이 모두 활성화된다.

경기 저장과 이벤트 생성은 원자적이다. Dispatcher는 이벤트에 해당하는 기기
UUID를 한 번 저장한 뒤, 발송마다 현재 FID·전역 알림·응원 구단을 재확인한다.
개별 시작·종료 설정은 서버에 동기화되지 않는다. 별도 트랜잭션에서 선점과
발송 시작 상태를 커밋한 뒤 FCM을 호출한다. 선점만 한 채 lease(180초)가
만료되면 재처리할 수 있다. 발송 시작 상태가 이미 커밋됐다면 호출 직전
종료와 FCM 수락 직후 종료를 구분할 수 없어 `UNCERTAIN`으로 남기고 재발송하지 않는다.
발송이 비활성화된 동안 쌓인 요청도 만료 후에는 발송하지 않는다.
종료 이벤트를 저장할 때 미발송 시작 이벤트를 `SUPERSEDED` 처리한다. 이미
`SENDING`인 시작 건은 결과를 보존하지만, 종료 뒤 다시 보내지는 않는다.
FCM의 Android TTL은 호출 직전 남은 유효시간을 초 단위로 내림한 값이며,
1초 미만이면 보내지 않고 만료 처리한다.

기기별로 명시적인 첫 HTTP `429` 거절만 `Retry-After`와 백오프를 지켜 최대
3회 시도(최초 포함)한다. KBL 앱의 동기 FCM 전송 세션은 SDK 7.8.0의 연결·읽기·
HTTP 상태 재시도, 리다이렉트, 401 후 POST 재호출을 차단한다. 재시도 이력이 있거나
전송 결과를 모르는 경우에는 재시도하지 않는다. 성공은 FCM 수락이며 Android
수신 보장이 아니다. FID, 토큰, 공급자 오류 원문은 결과 테이블·앱 로그에 남기지 않는다.

### 운영자가 나중에 등록할 NAS 작업

검증 및 별도 승인 후 [`0020` 적용 → 신규 Backend 전환](DATABASE_MIGRATIONS.md#nas-rollout-order-for-20261206_0020)을
완료한 Backend에서
아래 작업을 각각 1회 실행할 수 있다. NAS Task Scheduler 등록은 별도이며,
약 1분 주기는 최초 검증용 제안이다. 429·실행시간·대기열을 보고 조정한다.
발송 작업은 기존 Backend의 서비스 계정 마운트를 그대로 사용한다.

```sh
cd /volume1/Server/Backend
sudo docker compose -p tc-backend -f docker-compose.nas.yml exec -T \
  -e KBL_GAME_WATCH_ENABLED=true backend python -m scripts.watch_kbl_games
sudo docker compose -p tc-backend -f docker-compose.nas.yml exec -T \
  -e KBL_PUSH_DISPATCH_ENABLED=true backend python -m scripts.dispatch_kbl_push --max-batches 20
```

감지만 검증할 때는 첫 번째 작업만 등록한다. `queued` 증가와 만료 정책을
먼저 확인하고, 실제 푸시 검증을 승인한 뒤에만 두 번째 작업을 활성화한다.
사전 알림까지 활성화하려면 앱 호환성 검증 후 두 `exec` 호출에 각각
`-e KBL_GAME_REMINDERS_ENABLED=true`를 추가한다.
