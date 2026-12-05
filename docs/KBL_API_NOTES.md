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
귀속, 제공자의 전체 시즌 범위 응답 제한은 미확정이다. 자동 스케줄러,
Firebase/FCM, Android 기기 등록·인증은 이번 단계에 포함하지 않는다.
