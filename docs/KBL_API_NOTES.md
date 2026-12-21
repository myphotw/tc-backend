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

순위 저장 전에는 수집된 전체 1군 구단 마스터(`kbl_teams.team_code`)와
응답 팀 코드 집합이 정확히 일치해야 한다. 같은 시즌의 이전 순위와 확인된
정규시즌 경기의 구단 코드도 마스터와 교차 확인한다. 마스터 미준비·불일치,
누락·추가·중복 구단이면 자동/수동/전체 수집의 순위 영역을 실패 처리하고
기존 순위의 수치·원본·수집 시각을 모두 보존한다. D리그 코드나 공동 순위를
대체하거나 재계산하지 않는다. 마스터에는 시즌별 소속/활성 상태가 없으므로
구단 변경이나 오래된 코드로 인한 불일치는 자동 추정·삭제하지 않고 운영자가
현재 공식 구단 마스터를 확인해야 한다.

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
| `KBL_GAME_REMINDERS_ENABLED` | `false` | 감지·발송 양쪽에서 60·30·15·10·5분 사전 알림을 별도로 허용 |
| `KBL_GAME_MAX_OBSERVATION_GAP_SECONDS` | `300` | 1분 주기 예시에서 짧은 지연은 허용하되 장시간 중단의 소급 알림은 차단 |
| `KBL_PUSH_EVENT_TTL_SECONDS` | `600` | 시작·종료 알림의 감지 후 유효 시간. 사전 알림은 예정 시각을 기준으로 별도 만료 |
| `KBL_PUSH_BATCH_SIZE` | `50` | 한 FCM 호출의 최대 기기 수. SDK 상한 500 이하 |

### 시작 60·30·15·10·5분 전 알림

공개 `/match/list`의 미시작 정규 경기에서 `gameDate`(YYYYMMDD)와
`gameStart`(HHmm)가 실제 예정 날짜·시각으로 채워진 것을 확인했다.
예: `20261212`, `1400`은 공식 일정의 12월 12일 한국 현지 14:00과 일치한다.
정확한 날짜와 시간이 모두 있을 때만 KST로 해석하고 UTC로 저장한다.
`gameTime`, 기본 시각, 쿼터로 추정하지 않는다. 확인한 응답에 전용 연기·취소
필드는 없었다. 일정 변경·행 누락·유효하지 않은 시각·`UNKNOWN`은 예약 검증을
다시 하거나 미발송 예약을 취소하는 근거이지, 공식 취소 판정이 아니다.

정상 `SCHEDULED` 관측에서 아직 도달하지 않은 발송 시각만 예약한다
(임계 시각에 정확히 도달한 관측도 허용). `T`는 예정 시작 시각이며,
발송 구간의 시작은 포함하고 종료는 포함하지 않는다.

| Android 선택값(분) | 데이터 이벤트 | 발송 구간 |
| --- | --- | --- |
| 60 | `GAME_REMINDER_60` | `[T−60분, T−30분)` |
| 30 | `GAME_REMINDER_30` | `[T−30분, T−15분)` |
| 15 | `GAME_REMINDER_15` | `[T−15분, T−10분)` |
| 10 | `GAME_REMINDER_10` | `[T−10분, T−5분)` |
| 5 | `GAME_REMINDER_5` | `[T−5분, T)` |

감지가 처음 도달했을 때 이미 지나간 발송 시각의 이벤트는 소급 생성하지 않는다.
이전에 예약한 이벤트에만 해당 발송 구간이 적용된다. Dispatcher는 실제 발송 전
최신 자동 관측 시각(최대 관측 간격 설정 사용), 일정 버전·시각, 현재 경기 상태,
공식 구단명(`kbl_teams.full_name`) 및 기존 기기 조건을 다시 확인한다.
같은 시각이 결측 뒤 복구되더라도, 이미 취소한 이전 예약을 되살리지는 않는다.

예정 시각이 변경되면 같은 경기의 미발송 구버전 예약을 `SUPERSEDED` 처리하고
아직 지나지 않은 새 시각에만 예약한다. 이미 수락된 건이나 `SENDING` 건을
취소하거나 삭제하지 않는다. 실제 시작·종료가 확인되면 남은 예약을 취소한다.
Android TTL은 각 예약 구간의 남은 시간이며, 1초 미만에는 발송하지 않는다.

기존 데이터 키는 그대로다. 서버는 Android의 `game_start_lead_minutes`를
받지 않으므로 전체 알림을 켰고 응원 구단이 일치하는 기기에 발송한다.
앱에서 이벤트별 분 단위를 선택값과 비교해 일치하는 알림만 표시해야 한다.
기존 10·5분 수신 코드만 있는 앱은 60·30·15분 타입을 무시한다.
다섯 유형을 운영에 활성화하기 전 `0021` 적용과 앱 수신 호환성을 확인한다.
감지와 발송 양쪽 CLI에 플래그를 전달해야 사전 알림이 활성화된다.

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

### NAS 전용 스케줄러와 DSM 전환

`kbl-automation`은 API와 별도의 장기 실행 Compose 서비스다. 기본
`compare` 모드에서는 DB와 공급자 일정만 읽으며 기기 조회·Outbox 기록·FCM
호출 또는 순위 갱신은 하지 않는다. `active`에서는 일정 확인, Watch, Outbox, 순위 갱신을 서로 다른 루프로
실행한다. `20261213_0021`이 적용돼 있지 않으면 기동을 거부한다. 신규 DB
마이그레이션은 없다.

| 서비스 설정 | 기본값 | 동작 |
| --- | --- | --- |
| `KBL_AUTOMATION_MODE` | `compare` | 명시적으로 `active`를 지정해야 관측·발송 |
| `KBL_AUTOMATION_PREP_MINUTES` | 65 | 첫 경기 시작 전 준비 시점. 최솟값 65 |
| `KBL_AUTOMATION_WATCH_SECONDS` | 60 | 준비·진행 중 Watch 목표 간격. 관측 신뢰도 설정에 따라 줄일 수 있음 |
| `KBL_AUTOMATION_IDLE_REFRESH_SECONDS` | 21600 (6시간) | 일정이 멀거나 비어 있을 때 일정 확인 |
| `KBL_AUTOMATION_NEAR_REFRESH_SECONDS` | 900 (15분) | 다음 경기 24시간 이내, 경기일 감지 중, 또는 부분 일정·실패 재확인. 매분 Watch와 별개 |
| `KBL_AUTOMATION_RECHECK_SECONDS` | 60 | DB 일정 변경 확인의 안전 폴링 및 대기 상한 |
| `KBL_AUTOMATION_OUTBOX_IDLE_RECHECK_SECONDS` | 300 | Outbox 신호를 못 받았을 때 DB를 다시 확인하는 상한 |
| `KBL_AUTOMATION_HORIZON_DAYS` | 7 | 일정 확인 범위: 오늘~7일 뒤 |

기본 무경기 기간에는 시동 직후와 약 6시간마다 `/season/list` 및 제한된
`/match/list`를 한 번씩 호출한다. 일정 수집에서 전체 시즌 수집·순위·구단 갱신은 반복하지
않는다. 일정 비어 있음(`NO_GAMES`), 미확인(`UNCOLLECTED`), 오래됨(`STALE`),
누락(`PARTIAL`), 조회 실패(`FAILED`)를 구분한다. 전체 확인 결과는 프로세스
메모리에 두고 재기동 시 다시 검증한다. DB의 일정과 Outbox는 그대로 남는다.
목록 조회 사이에 갑자기 앞당겨진 경기는 공급자 갱신 및 재확인 시각보다
앞서 알 수 없으므로 예약을 소급 생성하지 않는다. 기존 활성 팀 데이터는
수동 동기화로 준비돼 있어야 한다.

순위 전용 루프는 한국 시간(Asia/Seoul, KST) 23:00부터 당일 자정 전까지
최대 1회 예약 갱신을 시도한다. 일시적인 잠금 충돌·호출 간격 제한은 같은
날의 예약 창에서 다시 확인한다. 예약을 확보한 뒤에는 실패 또는 프로세스
종료 시에도 그 날짜를 자동 재실행하지 않는다. 자정을 넘겨 놓친 예약은
소급 실행하지 않으며 수동 갱신으로 복구할 수 있다. `kbl_sync_runs`의
`areas.standings.trigger` 및 `scheduled_date`에 범위와 날짜가 남으므로
새 테이블이나 마이그레이션이 필요 없다. 기존 전체 동기화 상태 API는
순위 전용 시도를 제외한다.

승인된 앱의 순위 갱신 POST와 자동 갱신은 같은 PostgreSQL 세션 잠금을
공유하고, 마지막 시도의 종료(미종료이면 시작)부터 5분 이내 호출은
제한한다. 실제 HTTP 호출은 열린 DB 트랜잭션 밖에서 수행하며 기존 전체
동기화의 순위 단계와도 충돌하지 않는다. 순위 API만 호출하므로 시즌
정보는 일정 갱신/전체 수집으로 준비되고 최근 24시간 이내여야 한다.
수동 API 사용 시 API 컨테이너 자체의 환경에도 `KBL_AUTOMATION_MODE=active`를
설정해야 한다. automation 컨테이너에만 주입된 모드는 API까지 전달되지
않는다. 기존 기기 쓰기 토큰을 사용하고 조회 토큰의 권한은 넓히지 않는다.

Watch는 KST 경기일별 가장 이른 시작의 65분 전부터 해당 날짜의 정규시즌
경기를 모두 조회한다. 첫 경기가 끝나도 남은 경기의 시작·종료를 계속
확인하며, 마지막 경기까지 Watch가 종료를 확인한 뒤에만 감지를 멈춘다.
이미 종료된 첫 경기의 시각도 재기동 후 같은 날짜의 감지 구간을 복원하는 데
쓴다. 자정이 지나도 열려 있는 경기일을 이어서 조회한다. 진행 중이거나
예정 시각 이후까지 관측된 미종료 경기는 더 오래 지난 날짜도 재조회한다.
경기가 다른 날짜로 이동하면 이전 예약만 재확인하고 새 경기일은 새 시각으로
계획한다. 응답 누락·`UNKNOWN`·오류는 종료나 공식 취소로 간주하지 않는다.
Outbox는 게임 상태와 무관하게 마지막 종료, 재시도, lease 회수까지 처리하고,
새 이벤트가 커밋되면 즉시 깨운다. 오래된 관측을 발송 가능한 것으로 바꾸지
않고, 미확정 FCM 결과는 자동 재전송하지 않는다.

비교 모드는 실제 발송을 하지 않는다. 다만 `deploy.sh`로 배포할 때는 비교
모드 사용 여부와 무관하게 DSM의 기존 두 작업을 먼저 비활성화하고 진행 중인
실행을 종료해야 한다. [현재 NAS 배포 절차](DATABASE_MIGRATIONS.md#current-nas-deployment-procedure)의
확인 옵션을 사용하며, 성공 후에도 DSM 작업은 다시 켜지 않는다. 아래 명령은
배포·마이그레이션 검증이 끝난 뒤 비교 모드를 별도로 시작할 때의 예시다.
아직 시작하지 않은 서비스는 앱 배포만으로 자동 시작되지 않는다.

```sh
cd /volume1/Server/Backend
compose_kbl() {
  kbl_mode=$1
  shift
  sudo env "KBL_AUTOMATION_MODE=$kbl_mode" docker compose -p tc-backend \
    -f docker-compose.nas.yml --profile kbl-automation "$@"
}
compose_kbl compare up -d --no-deps --no-build --wait kbl-automation
compose_kbl compare logs --tail 100 kbl-automation
```

1. 비교 로그에서 `next_game_kst`, `next_watch_at`, `schedule_state`,
   `last_schedule_success`, `next_outbox_at`를 확인한다. 컨테이너 재기동 후
   DB와 공급자 일정으로 다시 계산하고, 비교 모드가 Outbox를 쓰지 않는지 검증한다.
2. 마지막 경기의 Outbox를 비우고 다음 경기 준비 시점보다 충분히 일찍,
   DSM **제어판 → 작업 스케줄러**에서 root 작업 `KBL Game Watch`와
   `KBL Push Dispatcher`를 **삭제하지 말고 비활성화**한다. 이미 실행 중인
   두 `docker compose exec` 명령이 종료됐는지 확인한다. 구버전 CLI에는
   전용 잠금 연동이 없으므로 이 순서를 생략하지 않는다.
3. 같은 Compose 서비스의 모드를 바꿔 다시 생성한다.

```sh
compose_kbl active up -d --no-deps --no-build --force-recreate --wait kbl-automation
compose_kbl active logs --tail 100 kbl-automation
```

4. 건강 상태, 60분 알림의 예약 시각, 경기 종료 후 Outbox 정리, 무경기 주기를
   확인한다. 안정화 기간에는 DSM 작업을 비활성 상태로 보존한다.
5. 배포 실패나 롤백 시에는 자동화를 중지 상태로 두고 DSM 작업도 비활성
   상태로 유지한다. 필요하면 `compose_kbl active stop kbl-automation`으로
   수동 중지하고 상태를 확인한다. DB revision, 사용할 이미지의 이벤트
   호환성과 Outbox 상태를 확인하기 전에는 KBL 작업을 재개하지 않는다.

`deploy.sh`는 이미 실행 중인 자동화를 중지한 뒤 마이그레이션과 검증을
진행하며, 성공 시에만 같은 모드로 새 Backend 이미지에서 자동화를 재생성한다.
마이그레이션 이후 롤백은 Backend·Worker 이미지만 복구하고 구버전 자동화를
다시 시작하지 않는다. 아직 시작하지 않았거나 명시적으로 중지된 자동화는
배포에서 켜지지 않는다. KBL 전용 컨테이너는 API 포트를
열지 않으며 기존 FCM 키만 읽기 전용으로 받는다. DSM을 코드로 수정하지 않는다.
Docker가 준비되면 기존 컨테이너의 `unless-stopped` 정책으로 재기동하며,
수동으로 중지한 컨테이너는 운영자가 다시 시작해야 한다.

### 기존 DSM 일회성 명령 (수동 진단 참고용)

아래는 기존 일회성 명령의 참고용 예시다. 마이그레이션 또는 롤백 중에는
실행하지 않는다. 별도 승인으로 호환되는 Backend에서 수동 진단할 때도
활성 자동화와 겹치지 않도록 한다. 기존 DSM 예약 작업을 다시 등록하거나
활성화하기 위한 절차가 아니다. 발송 작업은 기존 Backend의 서비스 계정
마운트를 그대로 사용한다.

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
