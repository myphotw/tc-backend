# API Reference (v1.0.0 Freeze)

Base URL: `http://<host>:8000`  
OpenAPI: `/docs`, `/openapi.json`  
Version: `1.0.0`

## Authentication

When `TC_BACKEND_AUTH_TOKEN` is configured, the informational root and every
`/api/*` operation require the standard header:

```http
Authorization: Bearer <TC Backend token>
```

This includes capabilities/readiness, upload and polling, Common and Astro
Gallery, Changes, ObservationRecord mutations, API-key administration,
Geocoding, Places, Weather, and Plate Solve. Only the four KBL data reads
listed below also accept a separate app read token. Missing, empty, malformed,
Basic, or incorrect credentials return HTTP `401`:

```json
{
  "detail": {
    "code": "UNAUTHORIZED",
    "message": "Authentication required"
  }
}
```

The response also includes `WWW-Authenticate: Bearer`. Public operational
exceptions are only `GET /health` and `GET /db-test`; their responses do not
include credentials, configuration paths, or database connection details.
An unset token retains LAN development compatibility, but must not be used for
external deployment.

## BookManager 도서 관리 및 독서 기록

모든 경로는 기존 BookManager 인증을 사용하며 아래 표의 경로 앞에는
`/api/bookmanager`를 붙입니다. 프로필·시리즈 생성 및 조회 경로는 그대로입니다.

| 메서드 | 경로 | 요청 / 응답 |
|---|---|---|
| POST | `/books` | 수동 등록. `title` 필수, 기존 서지·보관·시리즈 필드와 `isbn`, `tags` 선택. `201 Book` |
| PATCH | `/books/{book_id}` | 부분 수정. `200 Book` |
| GET | `/books/isbn-check` | `isbn` 필수, 편집 중인 도서를 제외할 때 `exclude_book_id` 지정. `{isbn, exists, book_id, is_owned}` |
| DELETE | `/books/{book_id}` | 일반 제거. DB 행을 유지하고 `unowned_at` 기록. `204` |
| PATCH | `/books/{book_id}/ownership` | 기존 `{"is_owned": false}`로 제거, `true`로 복원. `200 Book` |
| GET | `/books/{book_id}/deletion-eligibility` | `{book_id, can_delete, unowned_at, reading_record_count, reason}` |
| DELETE | `/books/{book_id}/permanent` | `confirm_book_id`와 `expected_unowned_at` 쿼리 파라미터 필수. 성공 시 `204` |
| GET | `/profiles/{profile_id}/reading-records` | 저장된 독서 기록 배열 |
| GET | `/books/{book_id}/reading-records` | 도서별 가족 독서 기록. `include_inactive` 기본 `false` |
| GET / PATCH | `/profiles/{profile_id}/reading-records/{book_id}` | 단건 조회 / 부분 수정 및 최초 저장 |
| DELETE | `/profiles/{profile_id}/reading-records/{book_id}` | 해당 프로필의 독서 기록 영구 삭제. `204` |
| GET | `/profiles/{profile_id}/statistics` | 권 수와 연도별 월 집계. 선택 쿼리 `year` |
| GET | `/profiles/{profile_id}/statistics/tags` | 태그별 집계. 선택 쿼리 `year` |
| GET | `/profiles/{profile_id}/statistics/overview` | 현재 소장·별점·분류 요약. 선택 쿼리 `year` |
| GET | `/statistics/family` | 활성 프로필 전체의 읽은 권 수·고유 도서 수. 선택 쿼리 `year` |
| GET | `/statistics/family/tags` | 활성 프로필 전체의 태그별 집계. 선택 쿼리 `year` |
| GET | `/statistics/family/overview` | 활성 프로필 기준 현재 소장·별점·분류 요약. 선택 쿼리 `year` |

등록 예: `{"title":"예제 도서","isbn":"9780306406157","tags":["SF","모험"],"series_id":7,"series_part":"main","series_volume":2}`.
`Book` 상세·목록·시리즈 목록 응답에 `isbn`과 `tags`만 추가합니다.
기존 `series_id`가 필요하며, 연결을 `null`로 지우면 권차/구분을 함께 해제합니다.
PATCH에서 ISBN 생략은 보존, `null`은 해제입니다. ISBN-10은 ISBN-13으로
정규화하며 제거된 도서도 중복 범위에 포함합니다. 조회가 중복이 없다고
응답해도 저장에서 다시 강제되며, 충돌 시 `409 BOOKMANAGER_ISBN_ALREADY_EXISTS`입니다.
`tags`는 생략하면 유지, 배열은 전체 교체, `[]`는 모두 해제합니다.
태그는 최대 30개, 각 이름 최대 100자이고 공백 제거 및 대소문자 무시
중복 제거를 적용합니다. 이 단계에 별도 태그 마스터는 없습니다.

일반 제거는 반복해도 제거 시각을 갱신하지 않습니다. 기존 `ownership=owned`
목록에서는 제외되지만 `unowned`와 `all` 및 직접 상세 조회에는 남습니다.
영구 삭제 전에는 eligibility를 조회하고, 사용자 확인 후 해당 도서 ID와
응답의 `unowned_at`을 변환하거나 자르지 않고 그대로 전달하세요.
서버는 도서를 잠근 상태에서 소유 여부, 확인 시각, 독서 기록을 다시 검사합니다.
소유 중이거나 독서 기록이 남아 있거나 제거 시각이 바뀌면 `409`입니다.
비활성 프로필과 읽지 않음으로 바꾼 기록도 보호합니다. 영구 삭제는
대상 도서와 그 태그만 삭제하며 프로필·시리즈를 삭제하지 않습니다.

독서 기록 PATCH 예: `{"is_read":true,"read_on":"2026-12-15","rating":4,"review":"메모"}`.
응답은 `{profile_id, book_id, is_read, read_on, rating, review, created_at, updated_at}`입니다.
프로필·도서당 한 건이며, 미등록 단건 조회는 `is_read:false` 및 나머지 기록
필드가 `null`인 기본값을 반환합니다. 목록은 실제 저장된 행만 반환합니다.
처음 읽음 처리할 때는 `YYYY-MM-DD` 날짜가 필요합니다. 이후 PATCH 생략 필드는
유지하고, 안 읽음으로 바꿔도 날짜와 메모는 자동 삭제하지 않습니다.
평점은 정수 1~5이며 평점·리뷰는 `null`로 해제합니다. 비활성 프로필 기록은
읽을 수 있지만 수정과 삭제는 `409 BOOKMANAGER_PROFILE_INACTIVE`입니다.
DELETE는 해당 프로필·도서 조합의 기록 행만 삭제하며, 활성 프로필과 도서가
존재하면 이미 기록이 없는 경우에도 본문 없이 `204`를 반환합니다.
프로필 또는 도서가 없으면 `404`입니다. 삭제 후 단건 조회는 미등록 기본값을
반환하며 목록과 개인·가족 통계에서 해당 기록을 제외합니다. 도서 영구 삭제
검사에서는 남아 있는 다른 프로필의 기록만 계속 차단 사유가 됩니다.

도서별 가족 독서 기록 조회는 `GET /api/bookmanager/books/{book_id}/reading-records`를
사용합니다. 응답은 `200`과 다음 구조입니다.

```json
{
  "book_id": 125,
  "items": [
    {
      "profile_id": 1,
      "profile_name": "아빠",
      "profile_is_active": true,
      "is_read": true,
      "rating": 5,
      "read_on": "2026-12-15",
      "review": "서평 내용"
    }
  ]
}
```

기본 조회는 모든 활성 프로필을 ID 오름차순으로 반환합니다. 독서 기록이 없는
프로필도 `is_read: false`, `rating: null`, `read_on: null`, `review: null`로
포함되며 DB에 새 기록을 생성하지 않습니다. `include_inactive=true`이면
비활성 프로필도 포함하여 과거 기록을 조회할 수 있습니다. 소장 여부와 관계없이
조회할 수 있으며 존재하지 않는 도서는 `404`입니다. 기존 프로필별 독서 기록
조회·수정·삭제 및 통계 계약은 변경되지 않습니다.

통계는 해당 프로필에서 현재 `is_read=true`인 **도서 한 권당 1회**를 집계합니다.
제거된 도서도 독서 기록이 남아 있으면 포함합니다.
`statistics`는 `{profile_id, year, books_read, by_month}`를 반환하며,
연도 지정 시 `by_month`는 `{month, books_read}` 12개입니다. 연도를 생략하면
전체 권 수와 빈 월별 배열을 반환합니다.
`statistics/tags`는 `{profile_id, year, tagged_books, items}`를 반환합니다.
각 항목은 `{tag, book_count, weighted_books, percent_tenths}`입니다.
태그 없는 도서는 이 집계의 분모에 넣지 않고, 한 권의 비중을 현재 태그 수로
나눕니다. 비어 있지 않은 결과의 `percent_tenths` 합은 1000(100.0%)입니다.
재독 이벤트 및 과거 태그 스냅샷은 저장하지 않습니다.

가족 통계는 서버에서 현재 활성 프로필의 읽음 기록만 조회합니다. 클라이언트
프로필 목록을 받지 않습니다. 비활성 프로필이 다시 활성화되면 보존된 기록을
재집계합니다. 읽음으로 남은 제거 도서는 개인 통계와 마찬가지로 포함합니다.

- `/statistics/family`: `{year, books_read, unique_books_read, by_month}`.
  `books_read`는 활성 프로필별 읽은 권 수의 합, `unique_books_read`는 해당
  기간의 고유 도서 수입니다. 연도 지정 시 각 월의
  `{month, books_read, unique_books_read}` 12개를 반환하며, 연도 생략 시 전체
  기간 합계와 빈 `by_month` 배열을 반환합니다. 서로 다른 달에 같은 도서를
  읽었으면 각 월에는 집계되지만 연간 고유 도서 수에는 한 번만 집계됩니다.
- `/statistics/family/tags`: `{year, tagged_books, items}`. 개인 통계와 같은
  항목 형식을 사용합니다. `tagged_books`와 항목의 `book_count`는
  고유 도서가 아니라 활성 프로필·도서 조합 수입니다. 각 조합의 비중 1을
  현재 태그에 나누고, 태그가 없는 기록은 비중 계산에서 제외합니다.

### 독서 통계 요약 (overview)

`GET /api/bookmanager/profiles/1/statistics/overview?year=2026` 응답 예시:

```json
{
  "profile_id": 1,
  "year": 2026,
  "ownership_summary": {"owned_books": 120, "read_owned_books": 42, "unread_owned_books": 78},
  "rating_summary": {"rated_count": 18, "average_rating": 4.3},
  "categories": [{"id": 1, "name": "소설", "book_count": 12}],
  "countries": [{"id": 1, "name": "대한민국", "book_count": 12}],
  "kdc": {
    "unclassified_book_count": 0,
    "items": [
      {"code": "800", "name": "문학", "parent_code": null, "direct_book_count": 2, "total_book_count": 12},
      {"code": "810", "name": "한국문학", "parent_code": "800", "direct_book_count": 10, "total_book_count": 10}
    ]
  }
}
```

`GET /api/bookmanager/statistics/family/overview`는 같은 구조에서
`profile_id`만 제외합니다. 두 API 모두 본문 없이 선택 쿼리 `year`(1~9998)를
받습니다. 생략하면 전체 기간을 집계하고 `year: null`을 반환합니다.
개인 조회는 프로필이 존재하면 비활성이어도 허용하며, 미존재 프로필은 `404`입니다.

- `ownership_summary`는 연도와 무관한 **현재 소장 도서** 기준입니다.
  가족 조회는 활성 프로필 중 한 명 이상이 읽은 도서를 읽음으로 한 번만 셉니다.
  읽음 기록이 없으면 안 읽음에 포함됩니다. 안 읽음 수는 소장 수에서 읽음 수를 뺀 값입니다.
- 별점·카테고리·국가·KDC는 `is_read=true`인 기록을 `read_on` 기준으로
  집계합니다. 미소장 도서와 비활성 기준정보에 연결된 기록을 포함하며, 가족
  조회에서는 활성 프로필·도서 조합별로 집계합니다. 별점 `null`은 평균에서
  제외하고, 평가가 없으면 `rated_count: 0, average_rating: null`입니다.
  평균은 특정 자릿수로 고정하지 않은 JSON 숫자입니다.
- 카테고리·국가는 현재 마스터 ID와 이름을 사용합니다. 미지정은
  `{id: null, name: null, book_count: N}`입니다. 연결 ID 없이 기존
  카테고리 문자열만 남아 있으면 `id: null`과 해당 문자열로 별도 집계합니다.
  건수 내림차순, 이름 오름차순(미지정은 동률에서 뒤), ID 오름차순입니다.
- KDC 코드는 앞자리 0을 포함한 문자열입니다. 직접 지정 기록이 있는 코드와
  그 조상만 코드 오름차순으로 반환합니다. `parent_code`로 계층을 구성할 수
  있습니다. `direct_book_count`는 해당 코드 직접 지정 수,
  `total_book_count`는 직접 지정 수와 모든 하위 코드의 합입니다.
  각 행의 합계를 전체 도서 수로 다시 합산하지 마세요. 부모 합계에 자식이 이미
  포함됩니다. 미지정은 `unclassified_book_count`로 반환합니다.

기존 개인·가족 독서량 및 태그 통계는 변경하지 않습니다.

## BookManager 도서 추천

기존 BookManager 인증 및 `/api/bookmanager` 접두사를 사용합니다. 추천은
독서 기록, 읽음 상태, 평점, 서평과 독립적입니다.

| 메서드 | 경로 | 계약 |
|---|---|---|
| PUT | `/profiles/{profile_id}/recommendations/{book_id}` | 본문 없음. `200 {profile_id, book_id, created_at}`. 반복 등록은 최초 시각 유지 |
| DELETE | `/profiles/{profile_id}/recommendations/{book_id}` | 본문 없음. 추천이 없어도 `204` |
| GET | `/profiles/{profile_id}/recommendations` | `[{book, created_at}]`. 미소장 도서 및 비활성 프로필의 기록도 조회 가능 |
| GET | `/books/{book_id}/recommendations` | `{book_id, recommendation_count, items}`. `include_inactive=false` 기본 |
| GET | `/recommendations` | 가족 추천 목록 `{page, page_size, total_count, items}` |

도서별 추천 조회 응답 예시:

```json
{
  "book_id": 125,
  "recommendation_count": 1,
  "items": [
    {
      "profile_id": 1,
      "profile_name": "아빠",
      "profile_is_active": true,
      "created_at": "2026-12-23T01:00:00Z"
    }
  ]
}
```

프로필명은 현재 프로필의 값을 사용합니다. 기본 도서별 조회는 활성 추천
프로필만 ID 오름차순으로 반환하고, `recommendation_count`는 반환한 프로필
수와 같습니다. `include_inactive=true`는 비활성 프로필의 기존 추천도 목록과
인원수에 포함합니다. 추천이 없으면 `recommendation_count: 0, items: []`입니다.

가족 목록은 활성 프로필에게 추천받은 **소장 도서만** 반환합니다. `page`는
1 이상(기본 1), `page_size`는 1~50(기본 20)입니다. 각 `items` 원소는 다음
필드를 포함합니다.

- `book`: 기존 전체 `BookResponse` (분류 정보·표지 포함).
- `recommendation_count`: 활성 추천 인원수.
- `recommended_by`: 위 도서별 조회와 같은 추천 프로필 항목 배열(ID 오름차순).
- `latest_recommended_at`: 활성 추천의 가장 최근 등록 시각(UTC).

`total_count`는 추천 기록 수가 아닌 대상 고유 도서 수입니다. 추천 인원수
내림차순, 최근 추천 시각 내림차순, 도서 ID 오름차순으로 정렬한 후 도서 단위로
페이지를 나눕니다. 범위를 벗어난 페이지는 빈 `items`와 대상 총 도서 수를
반환합니다. 개인 추천 목록은 추천 시각 내림차순, 도서 ID 오름차순입니다.

추천 등록·취소는 활성 프로필만 가능합니다. 존재하지 않는 프로필·도서는
`404`, 비활성 프로필의 변경 요청은 `409 BOOKMANAGER_PROFILE_INACTIVE`,
미소장 도서 신규 추천은 `409 BOOKMANAGER_BOOK_MUST_BE_OWNED`입니다.
미소장 전환 후 기존 추천은 유지되며 조회·취소 및 동일 추천 PUT 재전송이
가능합니다. 소장 복귀 시 활성 프로필의 기존 추천은 가족 목록에 다시 나타납니다.
비활성 프로필의 추천은 보존됩니다. 독서 기록 삭제와 추천 취소는 서로 영향을
주지 않습니다. 실제 도서 영구 삭제가 허용된 경우에만 해당 도서의 추천을
함께 삭제하며 기존 독서 기록에 의한 영구 삭제 제한은 그대로입니다.

## BookManager 공용 분류 설정

공통 접두사는 `/api/bookmanager/catalog-settings`이며 기존 BookManager 인증을
사용합니다. `{kind}`는 `categories`(대표 카테고리), `tags`, `countries`(원작 국가)입니다.

| 메서드 | 경로 | 계약 |
|---|---|---|
| GET | `/{kind}?include_inactive=false` | 활성 목록이 기본. `true`는 관리용 전체 목록 |
| POST | `/{kind}` | `{"name":"문학","is_active":true,"sort_order":0}`. 이름 필수, 나머지는 예의 값이 기본. `201` |
| PATCH | `/{kind}/{entry_id}` | `name`, `is_active`, `sort_order` 부분 수정. `null` 불가 |
| GET | `/{kind}/{entry_id}/deletion-eligibility` | `{can_delete, book_count}` |
| DELETE | `/{kind}/{entry_id}` | 참조가 없을 때만 `204`; 하나라도 있으면 `409 BOOKMANAGER_CATALOG_IN_USE` |
| GET | `/kdc?include_inactive=false` | KDC 코드 목록. 기본은 상위 분류까지 활성인 항목만 반환 |
| PATCH | `/kdc/{code}` | `{"is_active":false}`로 코드의 자체 활성 상태 변경 |

카테고리·태그·국가 응답은 `{id, name, is_active, sort_order, book_count}`입니다.
이름 양끝 공백을 제거하고 Unicode casefold 기준으로 종류별 중복을 막습니다
(`409 BOOKMANAGER_CATALOG_NAME_EXISTS`). 목록은 정렬 순서, 정규화된 이름,
ID 순으로 정렬합니다. 제거된 도서도 참조 건수에 포함합니다. 연결된 항목을
비활성화하면 도서에는 그대로 남고, 이름을 바꾸면 연결된 도서의 표시도
갱신됩니다. 태그 마스터를 삭제해도 도서 연결을 자동으로 제거하지 않습니다.
먼저 각 도서에서 태그를 해제하거나 마스터를 비활성화하세요.

도서 POST·PATCH에 `primary_category_id`, `tag_ids`, `original_country_id`,
`kdc_code`(예: `"810"`)를 보낼 수 있습니다. 응답은 이 네 필드와
`original_country`, `kdc_name`을 추가하며 기존 `primary_category`, `tags`는
유지합니다. PATCH에서 생략하면 유지, 단일 ID의 `null` 또는 `tag_ids: []`는
연결 해제입니다. 태그 배열은 전체 교체입니다. 카테고리·태그는 같은 요청에서
해당 문자열과 ID를 함께 보낼 수 없습니다. 기존 문자열 요청은 공용 이름을
조회하거나 없으면 생성하며 표시 문자열을 보존합니다. 비활성 항목은 기존
도서에서 유지할 수 있지만 새로 지정하면 `409 BOOKMANAGER_CATALOG_INACTIVE`입니다.

KDC 응답은 `{code, name, parent_code, is_active, effective_is_active}`입니다.
상위 분류를 비활성화하면 모든 하위 코드의 자체 상태는 유지되지만 선택할 수 없습니다.
예를 들어 `800` 비활성화는 `810`과 `813`에 모두 적용됩니다.
공식 코드·표목·계층의 임의 생성·이름 변경·삭제는 제공하지 않습니다.
`20261217_0026`부터 [국립중앙도서관 KDC 6판 탐색 트리](https://lod.nl.go.kr/home/application/kdcapp.do)
의 유효한 3자리 코드 887개(대분류 10, 중분류 87, 소분류 790)를 기본으로 제공합니다.
사용되지 않는 번호와 소수점 이하 세분류는 포함하지 않습니다. 기존 표목과
자체 활성 상태는 보존합니다. 출처와 데이터 범위는 [KDC seed 설명](../migrations/data/README.md)을 참고하세요.

같은 revision에서 대한민국, 일본, 중국, 대만, 미국, 영국, 프랑스, 독일,
러시아, 이탈리아, 스페인, 캐나다, 호주, 인도, 스웨덴, 네덜란드 중 미등록
국가만 추가합니다. 기존 국가 ID와 설정은 유지됩니다. 추가 국가의 정렬 순서와
활성 상태는 기존 기본값(0, true)을 사용합니다. API 요청·응답 구조는 동일합니다.

## BookManager 도서 표지

다음 경로는 BookManager의 기존 Bearer 인증을 사용합니다. 도서 `POST`·`PATCH`
요청은 변경하지 않았습니다. 책을 등록한 뒤 응답의 `id`로 표지를 등록합니다.

| 메서드 | 경로 | 응답 |
|---|---|---|
| PUT | `/api/bookmanager/books/{book_id}/cover` | multipart `file` 한 개; 신규·교체 모두 `200`과 표지 메타데이터 |
| GET | `/api/bookmanager/books/{book_id}/cover/thumbnail` | 최장 변 320px JPEG |
| GET | `/api/bookmanager/books/{book_id}/cover/large` | 최장 변 1600px JPEG |
| DELETE | `/api/bookmanager/books/{book_id}/cover` | 해당 표지만 제거, `204` |

응답과 도서 목록·상세의 `cover` 객체에는 `cover_id`, `original_sha256`, 생성·수정 시각,
각 `original`·`thumbnail`·`large`의 `*_mime_type`, `*_size_bytes`,
`*_width`, `*_height`가 있습니다. 표지 없는 책은 `cover: null`입니다.
저장소 경로나 원본 다운로드 URL은 노출하지 않습니다. 표시 이미지는
확대하지 않고, `cover_id`는 교체 때마다 바뀌므로 앱 캐시를 구분할 수 있습니다.

신규 앱은 이미지 GET과 DELETE에 `?expected_cover_id=<UUID>`를 붙입니다.
GET 성공의 `X-Book-Cover-Id`가 요청 UUID와 일치할 때만 해당 버전으로
이미지를 캐시합니다. 현재 표지가 요청과 다르면 `409`와
`detail: {"code": "BOOKMANAGER_COVER_CHANGED", "message": "...", "current_cover_id": "<UUID>"}`
를 반환하며, 삭제는 실행하지 않습니다. 이미 표지가 없다면 기존처럼
`404 BOOKMANAGER_COVER_NOT_FOUND`입니다.

PUT도 같은 쿼리를 사용할 수 있으며 새 표지에 한해 `expected_cover_id=none`을
지원합니다. 조건부 PUT의 표지 버전이 이미 바뀌었더라도 서버에 같은 SHA-256의
원본이 등록되어 있으면 새 파일을 만들지 않고 현재 표지를 반환합니다.
앱은 응답 유실 시 도서 상세의 `cover.original_sha256`부터 확인합니다.
조건을 생략한 구버전 호출은 기존 동작을 유지하지만 버전 충돌 보호는 받지
않습니다. 신버전 앱을 배포하기 전에 백엔드를 먼저 업데이트합니다.

서버는 실제 파일이 정적 JPEG/PNG인지 검사합니다. 파일은 최대 10,000,000
바이트, 한 변 8,000px 및 2,000만 픽셀 이하여야 합니다. 표지나 이미지 파일이
없으면 `404 BOOKMANAGER_COVER_NOT_FOUND`, 파일 또는 픽셀 한도 초과는 `413`,
미지원 또는 손상 이미지는 `415 BOOKMANAGER_COVER_INVALID_IMAGE`, multipart
파일 누락·빈 파일은 `422`, 스토리지 I/O 실패는 `503`입니다. 존재하지 않는
도서는 기존 `404 Book not found`를 반환합니다. 도서 일반 제거는 표지를
보존하고, 도서 영구 삭제와 표지 제거는 파일 정리를 요청합니다.

## BookManager library catalog search

`GET /api/bookmanager/catalog/search` uses the existing BookManager Backend
Bearer policy. Supply at least one of `isbn`, `title`, `author`, or `publisher`.
Nonblank filters are sent together to the provider. ISBN accepts 10 or 13
characters after removing spaces and hyphens. A valid ISBN-10 is converted to
ISBN-13 for lookup. Pagination uses `page` (from 1, default 1) and `page_size`
(1–50, default 20).

The response is `{page, page_size, total_count, items}`. A valid search with no
matches returns HTTP 200 with `total_count: 0` and `items: []`. A page beyond the
last may have an empty `items` list and a nonzero total. Results have no local
BookManager book ID and do not write to the database.

Each item contains nullable strings: `isbn`, `title`, `author`, `publisher`,
`edition`, `pages`, `planned_publication_date`, `planned_price`,
`revised_price`, `cover_url`, `table_of_contents`, `table_of_contents_url`,
`description`, `description_url`, `review`, `review_url`, `publication_form`,
`publication_form_detail`, `series_title`, and `volume`. The planned
publication date is not the actual publication date. Page and price strings
keep provider formatting, and text fields do not stand in for missing files
or vice versa. The cover URL is taken from the provider; there is no
BookManager thumbnail URL synthesis or image proxy.

Configure `BOOKMANAGER_NLK_ISBN_API_KEY` in the **backend process/container
environment** using the deployment's secret configuration. Do not send it in
Flutter configuration. An unset key does not prevent startup or affect the
existing BookManager APIs.

| HTTP | `detail.code` | Meaning |
|---|---|---|
| 422 | `BOOKMANAGER_NLK_SEARCH_REQUIRED` | All search filters are missing or blank. Invalid field values also return FastAPI's standard 422 validation response. |
| 503 | `BOOKMANAGER_NLK_NOT_CONFIGURED` | The backend has no library API key. |
| 502 | `BOOKMANAGER_NLK_AUTH_FAILED` | The library rejected its API credential. |
| 502 | `BOOKMANAGER_NLK_UPSTREAM_ERROR` | The library returned an API or HTTP error. |
| 502 | `BOOKMANAGER_NLK_INVALID_RESPONSE` | The library response cannot be decoded as search results. |
| 502 | `BOOKMANAGER_NLK_NETWORK_ERROR` | The backend could not connect to or read from the library. |
| 504 | `BOOKMANAGER_NLK_TIMEOUT` | The library connection or read timed out. |

Provider field names and error codes are from the [National Library of Korea
ISBN API reference](https://www.nl.go.kr/NL/contents/N31101030500.do).

## External API Centralization (Phase 1)

All provider credentials remain server-side. Provider response bodies are
normalized and are never passed through verbatim.

### Geocoding and Places

| Method | Endpoint | Query |
|--------|----------|-------|
| GET | `/api/common/geocoding/reverse` | `latitude`, `longitude`, optional `language=ko` |
| GET | `/api/common/geocoding/forward` | `query`, optional `language=ko` |
| GET | `/api/common/places/autocomplete` | `query`, optional `language`, `session_token`, `latitude`, `longitude`, `radius_m` |
| GET | `/api/common/places/details` | `place_id`, optional `language`, `session_token` |
| GET | `/api/common/places/search` | `query`, optional `language`, `latitude`, `longitude`, `radius_m` |

Forward geocoding, Place Details and Text Search return normalized location
items with `display_name`, `latitude`, `longitude`, `country`, `province`,
`city`, `district`, `place_name`, `provider`, and optional `place_id`.
Autocomplete returns `place_id`, `main_text`, `secondary_text`, and
`display_name`. When the app uses an autocomplete billing session, it must send
the same opaque `session_token` to Autocomplete and Place Details.

Autocomplete and Text Search are global by default. When both `latitude` and
`longitude` are supplied, they are used only as a soft location bias; results
outside that area are not restricted. `radius_m` defaults to 50,000 meters for
a supplied location and is capped at the provider's 50,000-meter limit.

Reverse geocoding reuses `common_geocode_cache`. A cache hit does not consume a
usage unit. Actual successful Geocoding and Places provider calls consume one
unit; mock calls and provider failures do not.

### Weather

| Method | Endpoint | Query |
|--------|----------|-------|
| GET | `/api/common/weather/current` | `lat`, `lon`, optional `language=ko` |
| GET | `/api/common/weather/forecast` | `lat`, `lon`, optional `language=ko` |

Weather uses OpenWeatherMap metric units. Current weather includes normalized
temperature, feels-like, humidity, pressure, cloud, wind, condition,
visibility, observation, sunrise and sunset fields. Forecast returns normalized
timestamped slots including precipitation probability and rain volume.

### Plate Solve

`POST /api/astro/plate-solve` accepts:

```json
{"common_file_id": 180}
```

The file must be an active `common_files.id` linked to `AstroJournal`. The
Backend reuses its original media and does not upload the image from the app a
second time. A successful queue request returns HTTP `202`:

```json
{
  "job_id": "6de34c79-a067-43ec-9bd6-e683f5926c73",
  "status": "WAITING",
  "common_file_id": 180,
  "provider": "astrometry.net",
  "result": null,
  "provider_metadata": {"submission_id": null, "provider_job_id": null}
}
```

`GET /api/astro/plate-solve/{job_id}` returns `WAITING`, `PROCESSING`,
`COMPLETED`, or `FAILED`. A completed result contains `ra`, `dec`, `rotation`,
`pixel_scale`, `field_width`, `field_height`, and `parity`.

New ObservationRecords automatically enqueue one persistent Plate Solve job per
numeric `common_files.id`. The POST endpoint creates or reuses the same queue
row and never starts a new stateless provider submission. `PlateSolveWorker`
claims the job and performs the Astrometry submit/poll outside database
transactions. Queue job IDs are UUIDs; the GET endpoint also continues to
accept encrypted Phase 1 tokens that were issued before the persistent queue.

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/astro/plate-solve/summary` | Counts `total`, `WAITING`, `PROCESSING`, `COMPLETED`, `FAILED`. |
| POST | `/api/astro/plate-solve/{job_id}/retry` | Moves a persisted `FAILED` job back to `WAITING`. |

### External API errors

Errors use FastAPI `detail` with a stable `code`: `API_KEY_NOT_CONFIGURED`
(`503`), `API_LIMIT_EXCEEDED` (`429`), `PROVIDER_TIMEOUT` (`504`),
`PROVIDER_ERROR` (`502`), or `INVALID_REQUEST` (`400`). Raw provider bodies,
request URLs containing credentials, and key values are not returned.

### AstroJournal Astronomy Events

#### `GET /api/astro/events`

Returns a normalized upcoming-event list sourced from SpaceCatalog. The
provider's raw response, query vocabulary, descriptions, URLs, attribution, and
circumstance payload are not exposed to AstroJournal.

| Query | Default | Contract |
|-------|---------|----------|
| `from` | current UTC date at `00:00:00Z` | Timezone-aware ISO-8601 start. |
| `to` | six calendar months after `from` | Timezone-aware ISO-8601 end; later than `from` and at most two years after it. |

```json
{
  "events": [
    {
      "id": "shower-perseids-2027-08-12",
      "type": "meteor_shower",
      "title": "페르세우스자리 유성우",
      "start_at": "2027-07-17T19:17:40Z",
      "peak_at": "2027-08-12T22:34:27Z",
      "end_at": "2027-08-24T09:08:06Z",
      "tags": ["맨눈 관측", "광시야 촬영"],
      "priority": 90
    }
  ]
}
```

Normalized types are `meteor_shower`, `solar_eclipse`, `lunar_eclipse`,
`planet_viewing`, and `conjunction`. `start_at`/`end_at` come from a shower's
provider window and are null for instant events; `peak_at` is always the
provider's UTC instant. No D-Day display string is returned.

Only showers with provider `circumstances.zhr >= 10` are included. Moon
quarters, seasons, asteroid flybys, unsupported records, completed events, and
duplicate IDs are omitted. Results sort by `peak_at` ascending. Solar eclipse
tags are `보호장비 필수` and `촬영 추천`; they never recommend naked-eye
observation.

Successful responses are held in a process-local cache for 24 hours per query
range. An expired matching entry is returned when SpaceCatalog is unavailable;
for the moving default range, the latest successful entry may be used as stale
fallback. With no usable cache, errors follow the common provider contract
(`429`, `502`, or `504`). The cache is lost on process restart. SpaceCatalog
requires no API key and this endpoint adds no DB state.

### Capability and readiness

`GET /api/common/capabilities` describes supported contracts. Runtime key and
Vision worker state is separate at `GET /api/common/readiness`. Readiness only
reports whether a key is configured and whether its source is `database` or
`environment`; it never returns key material.

## Shared FileAsset domain links (B2)

The upload contract continues to accept `service_name`. Files with the same
SHA-256 share one `common_files` FileAsset and are associated with each service
through `common_file_services`. This does not alter existing upload or Gallery
response fields. Gallery collection endpoints apply `service_name` using the
domain link, so a shared asset can appear in both MemoryKeeper and AstroJournal
collections without duplicating its physical storage.

## MemoryKeeper Fast Gallery and Travel reads

`GET /api/memorykeeper/gallery/photos` keeps SHA-256 `file_id` as the Common
Gallery media identity and returns numeric `common_file_id` separately. Media
URLs are emitted only when the corresponding persisted derivative path is
present. `GET /api/common/gallery/{file_id}/thumbnail` may serve the persisted
preview when the thumbnail file has drifted from storage; it never falls back
to the original or performs an on-demand resize.

The common media derivative contract is:

- image thumbnail: maximum 480 px long edge, aspect ratio preserved, no upscale;
- image preview: maximum 2560 px long edge, aspect ratio preserved, no upscale;
- JPEG derivatives: quality 85;
- JPEG/PNG/WebP keep their format, while HEIC/HEIF derivatives are JPEG;
- video: a JPEG thumbnail with a maximum 480 px long edge and no preview;
- original bytes remain authoritative and are never returned as a thumbnail or
  preview fallback.

Gallery media responses use `Cache-Control: private, max-age=86400` because the
routes are Bearer-protected personal media. They retain `Content-Disposition:
inline` and the framework-provided `FileResponse` behavior.

`GET /api/memorykeeper/gallery/hierarchy` adds a nullable `location_key` to
each place leaf. It is an opaque, versioned identity; clients must not parse
its contents. NORMAL rows whose canonical country, region, or place label is
null, empty, or whitespace-only are collapsed into one unclassified leaf per
year. Registered Place values take priority and raw metadata remains the
fallback, so a Place UUID alone neither guarantees nor prevents classification.
`GET /api/memorykeeper/gallery/photos` accepts the key as an optional
`location_key` query parameter and applies the represented leaf filter before
keyset pagination. A registered key keeps its Place UUID identity and explicit
`country` or `region` parameters refine it with the same canonical expressions
used by the hierarchy. A raw key remains authoritative for its embedded raw
path. When the key is omitted, the existing `country`, `region`, and
`place_id` filters retain their prior behavior. A registered key may be sent
with the same `place_id`; a conflicting `place_id`, or any `place_id` paired
with a raw key, returns `400`.

The photos endpoint also accepts `unclassified=true`. Its authoritative
predicate is `photo_category=NORMAL` plus at least one unusable canonical
country, region, or place label after applying the registered-Place-first raw
metadata fallback. The predicate is independent of date precision, is applied
before keyset pagination, and the number of rows obtained by paging a year
with this filter matches that year's unclassified hierarchy leaf count.
`country` and `region` may refine the available hierarchy values within this
set.
Combining `unclassified=true` with `place_id` or `location_key` is contradictory
and returns `422 GALLERY_UNCLASSIFIED_FILTER_CONFLICT`.

`GET /api/memorykeeper/places/hierarchy` provides a registered-Place selection
catalog using those same canonical expressions. Each flat path row contains the
Place UUID, registered `location_key`, country, region, display name, full path,
linked-photo count, completeness flag, and an optional cleanup reason. The same
UUID may have multiple path rows when linked photos supply different raw
fallback regions. Active zero-photo Places remain selectable. No raw-only leaf
is promoted to a registered Place.

Common Gallery list/detail responses add nullable `canonical_country`,
`canonical_region`, `canonical_place`, `location_hierarchy_complete`, and
`location_cleanup_reason`. These fields explain the Fast Gallery classification
without changing the legacy `incomplete` field or filling missing geography.

`date_unclassified=true` is a separate MemoryKeeper capture-date filter. It
requires `year=YYYY` and matches `effective_capture_precision=YEAR` with a null
exact date. These rows use a file-id keyset cursor because they intentionally
have no `effective_capture_datetime`. The hierarchy exposes their additive
`date_unclassified_count`; the existing `unclassified_count` continues to mean
an incomplete canonical location hierarchy. Date-unclassified rows may also be
location-unclassified and may be either NORMAL or DAILY.

MemoryKeeper's final photo categories are `NORMAL` and `DAILY`. Fast Gallery
cards add `photo_category` and the independent optimistic
`category_revision`; `photo_category=...` filters the card stream before
keyset pagination. DAILY photos remain in the year and total counts, but are
reported through `daily_count` and do not appear in country/region/Place or
unclassified hierarchy counts. Their card Place projection is null while raw
GPS presence remains available. Combining `photo_category=DAILY` with a Place
hierarchy filter returns `422 GALLERY_CATEGORY_FILTER_CONFLICT`.

`GET /api/memorykeeper/travel/aggregates` remains a two-query set-based
projection. Place items additionally expose nullable `latitude` and
`longitude`, preferring the active `memorykeeper_places` coordinates and then
a deterministic complete raw GPS pair from `common_file_metadata`. No
per-place query is performed.

`GET /api/memorykeeper/travel/memories` preserves `exact_anniversary` and
`previous_year_period` and adds a bounded `items` projection plus
`past_year_period` and `long_ago`. Each item has an optional `category` of
`EXACT_ANNIVERSARY`, `PREVIOUS_YEAR_PERIOD`, `PAST_YEAR_PERIOD`, or `LONG_AGO`.
`items` is deduplicated by numeric `common_file_id`, selected round-robin across
available categories, and limited by the existing `limit` query parameter. All
candidates refer to real active MemoryKeeper FileAssets and canonical
`effective_capture_date` values. `LONG_AGO` is limited to assets from at least
two calendar years before the reference year.

## AstroJournal Observation Records (B3)

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/astro/records` | Create an AstroJournal observation for an existing `common_files.id`. |
| GET | `/api/astro/records` | List active records; supports `catalog_object_id`, `favorite`, `representative`. |
| GET | `/api/astro/records/{record_id}` | Read one active record with Plate Solve job/result projection. |
| PATCH | `/api/astro/records/{record_id}` | Update with required `revision`; stale revisions return `409 Conflict`. |
| DELETE | `/api/astro/records/{record_id}` | Soft delete the record. |

`representative=true` requires `catalog_object_id`; the service clears any other
active representative for the same catalog object. The response includes
`revision`, timestamps, plate-solve status, and FileAsset FK. These endpoints do
not change MemoryKeeper API behavior.

The record detail additionally returns `plate_solve_job_id` and
`plate_solve_result`. The result is populated only for a persisted `COMPLETED`
job; all other job states return null result fields. A record without a job
keeps its existing `plate_solve_status` and returns null job/result.

## AstroJournal ObservationSite and Equipment master data

All endpoints use the common Bearer authentication dependency.

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET/POST | `/api/astro/observation-sites` | List active sites or create a client-UUID aggregate. |
| GET/PATCH/DELETE | `/api/astro/observation-sites/{site_id}` | Read, revision-update, or tombstone one site. |
| GET/POST | `/api/astro/equipment` | List active equipment or create a client-UUID aggregate. |
| GET/PATCH/DELETE | `/api/astro/equipment/{equipment_id}` | Read, revision-update, or tombstone one equipment aggregate. |

ObservationSite create example:

```json
{
  "id": "0fe47df8-d932-470f-a93a-5ee1823fa942",
  "name": "강원 관측지",
  "latitude": 37.25,
  "longitude": 128.25,
  "address": "강원도",
  "bortle": 3,
  "sqm": 21.3,
  "brightness_grade": "dark",
  "is_favorite": true,
  "tracking_mode": "altAz",
  "default_equipment_id": null,
  "default_min_altitude": 20,
  "default_max_altitude": null,
  "preferred_start": "20:30",
  "preferred_end": "04:30",
  "memo": "",
  "horizon_points": [
    {
      "id": "68220537-8b17-4ed5-b46a-a9b670b6d384",
      "observation_site_id": "0fe47df8-d932-470f-a93a-5ee1823fa942",
      "azimuth": 0,
      "min_altitude": 15,
      "max_altitude": 70,
      "sort_order": 0,
      "source": "camera_scan"
    }
  ],
  "blocked_azimuth_ranges": [
    {
      "id": "d41fcbad-80bd-4a5b-b560-a27d914ab6b8",
      "observation_site_id": "0fe47df8-d932-470f-a93a-5ee1823fa942",
      "start_azimuth": 350,
      "end_azimuth": 20,
      "reason": "북쪽 건물",
      "source": "manual"
    }
  ]
}
```

Equipment capabilities are independent per tracking mode:

```json
{
  "id": "ce86ee83-a97c-424a-8d1b-f2473bacb172",
  "name": "Smart telescope",
  "kind": "smartTelescope",
  "purpose": "imaging",
  "is_active": true,
  "focal_length_mm": 250,
  "aperture_mm": 50,
  "fov_width_degrees": 2.4,
  "fov_height_degrees": 1.8,
  "sort_order": 0,
  "eyepieces": [],
  "az_exposure_capability": {
    "type": "discrete",
    "values_seconds": [1, 1.3, 1.6, 2, 2.5, 3.2, 10, 20]
  },
  "eq_exposure_capability": {
    "type": "range",
    "min_seconds": 1,
    "max_seconds": 300,
    "step_seconds": 0.5
  },
  "capture_capability": {
    "version": 1,
    "modes": [
      {
        "id": "alt_az_derotated",
        "type": "altAzDerotated",
        "label": "AZ sensor rotation correction",
        "exposure_capability": {
          "type": "free_input_range",
          "min_seconds": 0.1,
          "max_seconds": 300
        }
      }
    ],
    "gain_capability": {
      "type": "range",
      "min": 0,
      "max": 500,
      "step": 1
    },
    "filters": [
      {"id": "sho", "type": "narrowBand", "name": "SHO"}
    ],
    "channel_combinations": [
      {
        "id": "sho_mix",
        "name": "SHO mix",
        "primary_label": "SII",
        "secondary_label": "OIII",
        "ratio_adjustable": true,
        "min_primary_percent": 0,
        "max_primary_percent": 100,
        "step_percent": 5
      }
    ]
  }
}
```

Discrete values must be unique and positive and are returned in ascending
order. Range values require positive minimum/step and `max_seconds >=
min_seconds`. `kind` uses `smartTelescope`, `refractor`, `reflector`, or
`other`; `purpose` uses `imaging` or `visual`. Exposure values are API numbers
backed by exact `NUMERIC(12,6)` rows.

`capture_capability` is a nullable, versioned generalized profile stored as
JSONB. Version 1 supports `altAz`, `equatorial`, `altAzDerotated`, and `custom`
modes; `discrete`, `range`, and `free_input_range` exposure capabilities;
discrete/range gain; `off`, `broadband`, `dualBand`, `narrowBand`, and `custom`
filters; and adjustable channel combinations. The encoded payload is limited to
64 KiB. Identifiers and required labels must not be blank, collection IDs must
be unique, and all numeric values must be finite and within their documented
ranges.

PATCH is partial, but a supplied `horizon_points`,
`blocked_azimuth_ranges`, or `eyepieces` list replaces that complete child
collection. A supplied AZ/EQ capability replaces only that mode; explicit
`null` clears it. For `capture_capability`, omission preserves the current JSONB
profile, an explicit `null` clears it, and an object replaces the complete
profile. Existing AZ/EQ fields remain independent compatibility projections and
never clear a generalized profile merely because an older client omits it.
Every PATCH requires `expected_revision` and increments the aggregate revision.
DELETE takes `expected_revision` as a query parameter.
Stale writes return `409 REVISION_CONFLICT` with the resource ID,
`expected_revision`, and `current_revision`.

DELETE removes aggregate children, increments the root revision, and appends a
tombstone change event. Deleting Equipment also clears every active site's
`default_equipment_id`, increments each affected site revision, and emits its
`ObservationSite` UPDATE event in the same transaction. The FK additionally
uses `ON DELETE SET NULL` as a hard-delete safety net. Active/current device
selection and Flutter `lastUsedAt` are intentionally absent from server master
data.

## AstroJournal MultiNightFramingReference

This canonical resource stores the original framing snapshot used by the
client to calculate a matching composition on another night. It does not store
photos, later sessions, recommendation results, weather, or WCS data.

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/astro/multi-night-framing-references` | List active references; optional `catalog_object_id` and `equipment_id` filters. |
| POST | `/api/astro/multi-night-framing-references` | Create a client-UUID reference. |
| GET | `/api/astro/multi-night-framing-references/{reference_id}` | Read one active reference. |
| PATCH | `/api/astro/multi-night-framing-references/{reference_id}` | Partial update with `expected_revision`. |
| DELETE | `/api/astro/multi-night-framing-references/{reference_id}` | Tombstone using query `expected_revision`. |

Create:

```json
{
  "id": "d2943c12-2d74-45e5-82f3-3d71e59fc176",
  "catalog_object_id": "M16",
  "reference_captured_at": "2026-07-15T21:10:00+09:00",
  "site_id": "0fe47df8-d932-470f-a93a-5ee1823fa942",
  "equipment_id": "ce86ee83-a97c-424a-8d1b-f2473bacb172",
  "reference_hour_angle_deg": -9.25,
  "reference_parallactic_angle_deg": 132.4,
  "reference_branch": "rising"
}
```

Response adds `revision`, `created_at`, `updated_at`, and `deleted_at` to those
fields. Both angle fields use signed degrees in the inclusive `-180..180`
range. Branch is `rising` or `setting`. The client calculates HA, PA, and branch;
the Backend validates and preserves the snapshot but runs no astronomy engine.
`reference_captured_at` must include a timezone offset and may be at most 15
minutes ahead of server time to tolerate ordinary device clock skew.
`reference_captured_at` must include a timezone offset and may be at most 15
minutes ahead of server time to tolerate ordinary device clock skew.

```json
{
  "id": "d2943c12-2d74-45e5-82f3-3d71e59fc176",
  "catalog_object_id": "M16",
  "reference_captured_at": "2026-07-15T21:10:00+09:00",
  "site_id": "0fe47df8-d932-470f-a93a-5ee1823fa942",
  "equipment_id": "ce86ee83-a97c-424a-8d1b-f2473bacb172",
  "reference_hour_angle_deg": -9.25,
  "reference_parallactic_angle_deg": 132.4,
  "reference_branch": "rising",
  "revision": 1,
  "created_at": "2026-09-10T01:00:00+00:00",
  "updated_at": "2026-09-10T01:00:00+00:00",
  "deleted_at": null
}
```

Target lookup:

```http
GET /api/astro/multi-night-framing-references?catalog_object_id=M16
GET /api/astro/multi-night-framing-references?catalog_object_id=M16&equipment_id=ce86ee83-a97c-424a-8d1b-f2473bacb172
```

PATCH is partial. `catalog_object_id` is intentionally immutable; correcting a
wrong target requires tombstoning and recreating the reference.

```json
{
  "expected_revision": 1,
  "reference_captured_at": "2026-07-15T22:00:00+09:00",
  "reference_hour_angle_deg": 3.5,
  "reference_parallactic_angle_deg": -20.25,
  "reference_branch": "setting"
}
```

Delete:

```http
DELETE /api/astro/multi-night-framing-references/d2943c12-2d74-45e5-82f3-3d71e59fc176?expected_revision=2
```

Stale revision conflict:

```json
{
  "detail": {
    "code": "REVISION_CONFLICT",
    "reference_id": "d2943c12-2d74-45e5-82f3-3d71e59fc176",
    "expected_revision": 1,
    "current_revision": 2
  }
}
```

A different client UUID for an existing active `(catalog_object_id,
equipment_id)` returns `409 REFERENCE_ALREADY_EXISTS`. A soft-deleted identity
may be registered again using a new UUID. Site must not be tombstoned and
Equipment must be both non-tombstoned and `is_active=true` for create or when
replacing those fields. Their later deactivation or soft deletion preserves the
historical reference.

Changes use the existing common feed:

```json
{
  "cursor": 301,
  "service_name": "AstroJournal",
  "resource_type": "MultiNightFramingReference",
  "resource_id": "d2943c12-2d74-45e5-82f3-3d71e59fc176",
  "operation": "DELETE",
  "revision": 3,
  "tombstone": true,
  "changed_at": "2026-09-10T01:00:00+00:00"
}
```

## AstroJournal Gallery Projection (B4-01)

Common Gallery is the FileAsset read API. Astro Gallery is the canonical
`ObservationRecord + FileAsset` projection and does not add Astro-specific
fields to `/api/common/gallery*`.

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/astro/gallery` | List active observations with media URLs plus Plate Solve status/job ID. |
| GET | `/api/astro/gallery/{record_id}` | Read one projection with persisted Plate Solve result; otherwise `404`. |

List query parameters are `page`, `page_size`, `catalog_object_id`, `favorite`,
`date_from`, and `date_to`. Results sort by `captured_at DESC`, then
`created_at DESC`. Records are excluded when the ObservationRecord is soft
deleted, the FileAsset is deleted or missing, or the FileAsset has no
`AstroJournal` domain link. Media URLs reuse Common Gallery routes and are null
when the corresponding storage path is absent.

Both projections join the Plate Solve job by numeric
`ObservationRecord.file_id = astro_plate_solve_jobs.common_file_id`. SHA
`common_files.file_id` retains its existing media identity meaning. List items
include `plate_solve_status` and `plate_solve_job_id`; only detail responses add
`plate_solve_result` (`ra`, `dec`, `rotation`, `pixel_scale`, `field_width`,
`field_height`, `parity`). The job ID is returned as an opaque string suitable
for the existing retry endpoint.

Gallery list and detail items also expose `equipment_ref_id`, `equipment_name`,
`equipment_name_snapshot`, `equipment_is_active`, `equipment_deleted`,
`integration_seconds`, and `address`. The repository uses one outer join by
`astro_equipment.id`; it does not issue per-row Equipment queries. When the
canonical Equipment row exists, `equipment_name` is its latest name, including
for a soft-deleted Equipment. Otherwise the projection falls back to
`equipment_name_snapshot` and then the unchanged legacy `equipment_id` value.
Equipment rename emits only the existing `Equipment` UPDATE change event and
does not mutate ObservationRecord revision or emit record fan-out events.

## AstroJournal Mutation Contract (B5-01)

`POST /api/astro/records` accepts optional UUID `client_record_id`. Replaying
the same `AstroJournal + client_record_id` returns the existing record; request
field differences on a replay do not overwrite it. Create requests also accept
nullable `equipment_ref_id`, `equipment_name_snapshot`, `integration_seconds`,
and `address` under the validation and snapshot rules below.

`PATCH /api/astro/records/{record_id}` requires `revision` and supports partial
updates to `catalog_object_id`, `captured_at`, latitude/longitude,
`location_name`, legacy `equipment_id`, canonical `equipment_ref_id`,
`equipment_name_snapshot`, `integration_seconds`, `address`, `memo`, `favorite`,
and `representative`.
The existing `plate_solve_status` field remains accepted for B3 compatibility;
this ticket adds no Plate Solve processing. Omitted fields are unchanged. A
stale revision returns:

```json
{
  "detail": {
    "code": "REVISION_CONFLICT",
    "record_id": "2a3b6bce-b169-4b17-91b9-c09913735741",
    "expected_revision": 3,
    "current_revision": 4
  }
}
```

`equipment_ref_id` accepts a UUID for an active, non-deleted Equipment. When it
is selected, the server ignores any supplied snapshot and writes the canonical
Equipment name. Existing inactive/deleted links remain readable and may be
patched in unrelated fields, but cannot be newly selected. Explicitly clearing
`equipment_ref_id` preserves the latest authoritative name as the snapshot and
never rewrites legacy `equipment_id`. An unlinked record may retain a standalone
snapshot. Direct snapshot mutation while a canonical link remains returns
`422 EQUIPMENT_SNAPSHOT_SERVER_MANAGED`. No legacy value is inferred, matched
by name, or backfilled.

`integration_seconds` is nullable and accepts non-negative integers, including
zero. `address` is a nullable string. PATCH distinguishes omitted fields from
explicit null for both fields.

`DELETE /api/astro/records/{record_id}` performs an idempotent soft delete and
returns `record_id`, `deleted`, `revision`, and `deleted_at`. The first delete
increments revision; subsequent requests return the existing deletion result.

After that soft delete and its change tombstone are committed, AstroJournal
applies a separate physical cleanup policy. The FileAsset is preserved while
another active Astro record, any non-Astro service link (including
MemoryKeeper), or an active Vision processing job references it. Otherwise the
Backend validates and deletes only the exact `original`, `preview`, and `thumb`
paths below `PHOTO_PLATFORM_ROOT`, removes Astro's domain link and non-history
derived data, and marks the `common_files` row deleted with cleared asset paths.
The row remains as an FK tombstone for deleted records and can be restored by a
later upload of the same SHA-256.

Missing asset files count as already cleaned. Unsafe/out-of-root paths and
partial I/O failures are logged for retry and do not roll back record deletion.
The DELETE response schema is unchanged; clients continue to rely only on
`record_id`, `deleted`, `revision`, and `deleted_at`. MemoryKeeper retains its
physical-file preservation policy.

## AstroJournal Capture Data Reset

Both endpoints use the common Bearer authentication dependency.

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/astro/reset/preview` | Read-only ownership, job guard and physical-delete impact. |
| POST | `/api/astro/reset/execute` | Execute full AstroJournal capture-data Reset. |

Execute requires `{"confirmation":"RESET_ASTROJOURNAL"}`. Invalid
confirmation returns `422`. A PROCESSING Astro upload or Astro-only Vision job
or Plate Solve job returns `409 ASTROJOURNAL_RESET_BLOCKED`. Astro-only media is
removed and its CommonFile becomes a tombstone. Shared media, metadata,
MemoryKeeper state and other links are preserved. Astro upload/idempotency rows
are removed, allowing same-ID and byte-identical re-registration.

One `AstroJournalReset` change event invalidates the complete capture
projection. The current Reset contract does not yet delete or count persistent
Plate Solve queue/result rows, so its Plate Solve counts remain zero.
PhotoObject is not implemented. See
[ASTROJOURNAL_RESET.md](ASTROJOURNAL_RESET.md).

## Changes Cursor API (B6-01)

`GET /api/common/changes` returns changes whose event cursor is strictly greater
than the supplied `cursor`.

| Query | Default | Description |
|-------|---------|-------------|
| `cursor` | `0` | Exclusive non-negative event cursor. |
| `limit` | `100` | Page size from 1 through 500. |
| `service_name` | none | Optional `MemoryKeeper` or `AstroJournal` filter. |

```json
{
  "items": [
    {
      "cursor": 42,
      "service_name": "AstroJournal",
      "resource_type": "ObservationRecord",
      "resource_id": "2a3b6bce-b169-4b17-91b9-c09913735741",
      "operation": "DELETE",
      "revision": 4,
      "tombstone": true,
      "current_resource_state": "DELETED",
      "current_revision": 4,
      "changed_at": "2026-08-07T12:00:00Z"
    }
  ],
  "next_cursor": 42,
  "has_more": false
}
```

CREATE and UPDATE events identify the resource and revision; clients retrieve
the current canonical resource separately. DELETE is represented as a
tombstone. An empty page retains the requested cursor as `next_cursor`.

On PostgreSQL, the feed is read in an independent READ COMMITTED transaction.
Every ORM event insertion takes the shared transaction-level Changes fence
before allocating its ID, and keeps it until commit/rollback. A feed reader
tries the exclusive side of that fence before selecting a page. If publishers
are still in flight it returns `503` with `detail.code=CHANGE_FEED_BUSY` and
`Retry-After: 1`; clients retain their checkpoint and retry normally.

This intentionally does **not** serialize domain writers or force physical
commit order. Instead, consumers cannot advance beyond a committed higher ID
while a lower allocated ID is uncommitted. Readers never queue an exclusive
lock behind writers, avoiding a row-lock/advisory-lock cycle. A successful
response retains the existing integer cursor, ordering, page and filter
semantics. No event rows are rewritten or hidden. Feed reads inside an event
writer transaction or under REPEATABLE READ/SERIALIZABLE are rejected.

All API/worker/maintenance event publishers must run this version. Drain old
writer transactions and switch readers and publishers together before resuming
sync traffic; mixed old publishers bypass the fence. Raw SQL/Core/bulk inserts
that bypass the ORM flush hook are not part of this publication contract.

For AstroJournal `ObservationRecord` and `AstroGalleryVisibility` events, optional `current_resource_state`
and `current_revision` describe the resource **at lookup time**, not at the
historical event revision. Other resource types/services leave both fields null.

| State | Meaning |
|-------|---------|
| `ACTIVE` | Currently eligible for Astro Gallery detail (active record/file and AstroJournal service link). |
| `DELETED` | ObservationRecord has `deleted_at` set, regardless of file/link cleanup. |
| `MISSING` | ObservationRecord no longer exists; current revision is null. |
| `UNAVAILABLE` | Record exists but Gallery's required file, service link, or service condition is not satisfied. |

CREATE/UPDATE does not guarantee that current detail still exists. Historical
CREATE/UPDATE/DELETE events are all retained; operation, event revision,
tombstone, ordering and cursors are unchanged. State is resolved in one batch
per page and is advisory: a deletion can occur after this lookup. Clients must
still handle detail `404` without permanently stalling synchronization. Apply
DELETE tombstones without fetching detail; process deleted/missing resources
and advance the cursor after local handling. Do not treat transient network or
server errors as deletion. Old clients may ignore these additive fields.

`AstroGalleryVisibility` is a projection recheck notification: `resource_id` is
an ObservationRecord UUID, `operation=UPDATE`, `revision=null`, and
`tombstone=false`. It is emitted when file or AstroJournal service-link recovery
makes an existing, non-deleted record Gallery-visible. Recovery DB writes and
the notification commit together. ObservationRecord revision is not increased.
Multiple records sharing one file each receive a notification. Repeated
notifications are safe; their current state is resolved at read time, so a later
deletion may yield DELETED/MISSING/UNAVAILABLE rather than ACTIVE.

Clients distinguish visibility ordering (event cursor) from record ordering
(current_revision). An equal record revision may become hidden then visible
again at increasing event cursors. A visibility notification must never undo an
actual DELETE tombstone. Unknown resource types with the existing UPDATE
operation may be skipped while advancing the page checkpoint. Existing clients
need explicit support to benefit from recovery notifications.

Android also rechecks at most five due soft-hidden IDs after draining the feed,
without downloading a Gallery snapshot. Durable JSON cache markers preserve
visibility cursor and retry times across restart. First retry waits one minute;
subsequent absent/error retries use exponential backoff capped at six hours.
Actual DELETE tombstones are excluded. Transient recheck errors fail the current
page before its checkpoint is saved; successful earlier local mutations remain
visible. No server event retention or cursor-reset policy is introduced.

Local cross-language contract check (SQLite, not PostgreSQL; detail HTTP mocked):

```powershell
# Run from the tc-backend checkout. This test creates the output directory.
$env:ASTRO_VISIBILITY_FIXTURE_OUT = "$PWD\watcher_data\pytest-runtime\astro-gallery-visibility-contract.json"
python -m pytest -q tests/test_astro_gallery_visibility.py
$env:ASTRO_VISIBILITY_FIXTURE = $env:ASTRO_VISIBILITY_FIXTURE_OUT
# Then run from the astro_journal checkout in the same PowerShell session:
flutter test --no-pub test/gallery_visibility_recovery_test.dart
```

Without `ASTRO_VISIBILITY_FIXTURE`, only the cross-language fixture test is
skipped; Android's independent visibility/SQLite tests still run. This is not
a live HTTP, codec, PostgreSQL concurrency, or NAS end-to-end test.

신규 API는 v1.0 Freeze 이후 별도 버전으로 추가한다.

---

## 오늘의KBL 조회

`seasons`, `teams`, `games`, `standings` GET은 관리자 토큰 또는
`KBL_APP_READ_TOKEN`을 `Authorization: Bearer <token>`으로 받는다.
`sync-status`는 관리자 전용이다. 앱 토큰은 공통 및 다른 서비스 API에서
허용하지 않는다. 토큰 누락·불일치는 `401`이다. 앱 토큰이 비어 있으면
관리자 토큰만 허용하며, 관리자 토큰도 미설정이면 KBL 경로는 `503`이다.
앱 토큰을 설정하려면 서로 다른 비어 있지 않은 관리자 토큰을 함께 설정해야 한다.
Android 앱에 공용 관리자 토큰을 배포하지 않는다. 수집 절차와 데이터 제약은
[KBL_API_NOTES.md](KBL_API_NOTES.md)를 참고한다.

| 경로 | 조회 조건 및 응답 |
| --- | --- |
| `GET /api/kbl/seasons` | 시즌 배열: `glkey`, `season_code`, `season_name`, `season_grade`, `season_category`, `game_code`, `starts_on`, `ends_on`, `fetched_at`. |
| `GET /api/kbl/teams` | 구단 배열: `team_code`, `team_code_d`, `name`, `full_name`, `fetched_at`. 코드는 JSON 문자열이다. |
| `GET /api/kbl/games` | 경기 배열. `glkey`, `from_date`, `to_date`(포함, ISO 날짜), `limit`(기본 200, 최대 500), `offset`(기본 0) 지원. 기본은 검증된 1군 정규시즌만 반환한다. `include_non_regular=true`로 별도 저장된 비정규·미확인 경기 조회. 역전된 날짜 범위는 `422`. |
| `GET /api/kbl/standings` | 순위 배열. 선택적 `glkey` 필터; 미지정 시 가장 최근 저장한 순위의 시즌을 조회한다. 공동 순위 원본 보존, `games_played`·`win_rate` 계산 제공. `last_record`는 정수 배열, 기존 문자열 또는 `null`. |
| `POST /api/kbl/standings/refresh` | 요청 본문 없음. 앱 기기 쓰기 토큰 전용. 현재 정규시즌 공식 순위를 수집·저장하고 GET과 같은 순위 배열 반환. |
| `GET /api/kbl/sync-status` | `latest_run`과 `last_success` 객체(이력 없으면 `null`). 실행 ID, 선택 시즌, 시작·종료 시각, 전체·영역별 상태/건수/오류를 반환한다. |

순위 갱신 POST는 `Authorization: Bearer <KBL_APP_DEVICE_TOKEN>`으로 인증한다.
조회 토큰 및 공용 관리자 토큰은 허용하지 않으며, Backend 프로세스의
`KBL_AUTOMATION_MODE=active`가 필요하다(compare이면 쓰기 거부).
사용자 입력 시즌이나 과거 시즌을 받지 않는다. DB에 24시간 이내 갱신된
유일한 현재 정규시즌 메타데이터가 있어야 한다. GET은 계속 DB 조회 전용이다.
자동·수동 갱신은 공통 잠금 및 5분 간격 제한(실패 포함)을 사용한다.
순위 전체 집합이 저장된 공식 1군 구단 마스터와 일치하지 않거나 기존 시즌
순위·정규시즌 경기와 마스터가 불일치하면 부분 저장 없이 실패한다. 이 경우
`502 KBL_STANDINGS_REFRESH_FAILED`의 `reason`은 `STANDINGS_TEAM_SET_MISMATCH`,
`STANDINGS_DUPLICATE_TEAM`, `STANDINGS_ROSTER_UNAVAILABLE` 또는
`STANDINGS_ROSTER_INCONSISTENT`로 구분한다.

| HTTP | 오류 코드 |
| --- | --- |
| 401 | `UNAUTHORIZED` |
| 409 | `KBL_STANDINGS_REFRESH_BUSY` |
| 429 | `KBL_STANDINGS_REFRESH_COOLDOWN` (`Retry-After` 초 단위) |
| 502 | `KBL_STANDINGS_REFRESH_FAILED` (공급자·응답 검증 오류) |
| 503 | `KBL_ACTIVE_REGULAR_SEASON_UNAVAILABLE`, `KBL_STANDINGS_REFRESH_UNAVAILABLE`, `KBL_STANDINGS_REFRESH_DISABLED_IN_COMPARE_MODE` 또는 기존 인증 설정 오류 |

경기의 식별자는 `(glkey, gmkey)`다. `game_date`는 ISO 날짜,
`game_start`, `game_end`, `game_time`, `playing_quarter`는 공급자 문자열
또는 `null`이다. 점수는 nullable 정수, `is_first_team`은 확인할 수 없으면
`null`이다. `phase`와 `status`는 별개이며 둘 다 `UNKNOWN`이 가능하다.
원본 JSON은 DB에 저장하지만 조회 응답에는 내보내지 않는다.

### `PUT /api/kbl/device-installations/current`

`Authorization: Bearer <KBL_APP_DEVICE_TOKEN>` 전용이다. 관리자 토큰과
KBL 조회 토큰은 이 경로에 사용할 수 없다. 앱은 자체 발급한 UUID를 `device_id`로
보존하고, FCM의 `onRegistered()`가 전달한 최신 FID를 `installation_id`로 보낸다.

```json
{
  "device_id": "44444444-4444-4444-8444-444444444444",
  "installation_id": "c0123456789abcdefghijk",
  "favorite_team_codes": ["06"],
  "notifications_enabled": true,
  "app_version": "1.0.0"
}
```

모든 필드는 필수다. FID는 현재 Android SDK의 22자리 base64url 형식(첫 문자
`c`–`f`)을 받는다. 구단 코드는 `GET /api/kbl/teams`의 `team_code` 문자열과
정확히 일치해야 하며, 중복은 허용하지 않는다(최대 100개, `[]` 허용).
`notifications_enabled`는 JSON 불리언이고, 앱 버전은 비어 있지 않은 최대
64자 문자열이다. 생성과 갱신 모두 `200`을 반환한다.

```json
{"success": true, "updated_at": "2026-12-06T03:00:00Z"}
```

같은 `device_id`로 다시 보내면 FID와 설정을 교체하고 `updated_at`,
`last_seen_at`을 갱신하며 `created_at`은 유지한다. 이미 다른 기기에 연결된
FID는 이전하거나 탈취하지 않는다. 응답에 FID를 포함하지 않고, 이 요청 자체는
알림을 발송하지 않는다.

서버에 동기화되는 알림 설정은 전체 활성화 여부(`notifications_enabled`)와
응원 구단(`favorite_team_codes`)뿐이다. 개별 경기 시작·종료 알림 설정은
아직 서버에 동기화되지 않는다.

| 상태 | `detail.code` |
| --- | --- |
| `401` | `UNAUTHORIZED` (토큰 누락 또는 불일치) |
| `409` | `KBL_INSTALLATION_ID_CONFLICT` |
| `422` | `INVALID_KBL_DEVICE_INSTALLATION` 또는 `UNKNOWN_KBL_FAVORITE_TEAM_CODE` |
| `500` | `KBL_DEVICE_INSTALLATION_WRITE_FAILED` |
| `503` | `KBL_DEVICE_AUTH_NOT_CONFIGURED` (기기 토큰 미설정) |

## System

| Method | Endpoint | Status | Description |
|--------|----------|--------|-------------|
| GET | `/` | 200 | 서비스 정보 (`service`, `status`, `version`) |
| GET | `/health` | 200 | 간단 health (`status`, `version`) |
| GET | `/db-test` | 200 | `SELECT 1` DB 연결 점검 |

---

## Upload

### Capability discovery

`GET /api/common/capabilities` returns API version `1.1`, supported services,
and enabled upload-contract fields. It is separate from runtime health.

### `POST /api/common/upload`

Optional multipart fields: `service_name` (`MemoryKeeper` default; allowed:
`MemoryKeeper`, `AstroJournal`), `client_file_id`, and
`client_content_sha256` (64-character lowercase hexadecimal SHA-256).

MemoryKeeper uploads additionally accept optional `upload_source=mobile`.
When present, a newly created physical original is stored below
`PHOTO_PLATFORM_ROOT/mobile-original` while preserving the existing
year/location storage rule and relative `common_files.original_path` contract.
Omitting the field retains the legacy `PHOTO_PLATFORM_ROOT/original` behavior.
Other values, and `upload_source=mobile` with another service, return `422`.
The source is persisted in `common_upload_jobs.source_type`, so a restarted
worker makes the same routing decision. SHA duplicates reuse the existing
CommonFile and original path for legacy PC/Watcher and cross-service uploads;
they are never moved or copied merely to match the requested source.
MemoryKeeper mobile uploads are the exception to the legacy same-service reuse
policy: an active SHA already linked to MemoryKeeper is rejected as a duplicate.

AstroJournal uploads additionally accept these optional multipart fields:

| Field | Format | Storage use |
|-------|--------|-------------|
| `observation_date` | ISO date (`YYYY-MM-DD`) | Observation year; preferred over EXIF/upload time. |
| `canonical_target_id` | String, max 255 characters | Canonical target folder key. |
| `target_display_name` | String, max 255 characters | Fallback when the canonical ID is absent. |

These fields only determine the original storage path. They do not create or
update an AstroJournal `ObservationRecord`.

For the same `service_name + client_file_id`, the API returns the original job
without saving another incoming file. Different non-null hashes return `409`.
If an earlier job has no hash, a later valid hash backfills it and returns the
original job. Replaying the same client ID with a different upload source also
returns `409`. File-only requests retain the legacy response shape.

Extended upload and Upload Job status responses distinguish these identifiers:

| Field | Type | Meaning |
|-------|------|---------|
| `backend_file_id` | string or null | SHA-256-backed logical file identifier (`common_files.file_id`). |
| `common_file_id` | integer or null | `common_files.id` database PK used by `ObservationRecord.file_id`. |

`common_file_id` is normally null while the Job is WAITING and becomes
available after the worker creates or resolves the shared `CommonFile`.

Upload Job responses also include the optional additive `failure_code`. It is
`DUPLICATE_CONTENT` when a MemoryKeeper mobile upload resolves to an already
linked active file, and `CONTENT_SHA256_MISMATCH` when the SHA supplied by the
client differs from the SHA calculated from the uploaded bytes. Existing
`last_error` and the `WAITING`, `PROCESSING`, `COMPLETED`, and `FAILED` states
are unchanged.

- **Request**: `multipart/form-data` field `file`
- **Response 200**
  ```json
  {
    "id": 1,
    "job_id": "uuid",
    "status": "WAITING",
    "incoming_path": "incoming/uuid_name.jpg"
  }
  ```
- **400**: filename 누락
- **409**: MemoryKeeper mobile client SHA is already linked to MemoryKeeper
- **500**: 저장/DB 실패 (incoming 롤백 시도)

비고: 후처리는 UploadWorker. Vision Queue는 Worker가 생성.

### `POST /api/common/upload/preflight`

Bearer-authenticated, read-only duplicate preflight for MemoryKeeper mobile
uploads. The JSON body is deliberately restricted to this scope:

```json
{
  "service_name": "MemoryKeeper",
  "upload_source": "mobile",
  "client_content_sha256": "64-character-lowercase-sha256"
}
```

An active `common_files` row is a duplicate only when the same row has a
`common_file_services` link for MemoryKeeper. An AstroJournal-only link, an
unknown SHA, and a deleted CommonFile tombstone all return the non-duplicate
shape. The response never includes file names, paths, database IDs, metadata,
or another service's membership.

```json
{
  "duplicate": true,
  "upload_allowed": false,
  "reason": "DUPLICATE_CONTENT"
}
```

Non-duplicate responses use `duplicate=false`, `upload_allowed=true`, and a
null `reason`. Invalid scope or SHA format returns `422`. A positive preflight
does not reserve the SHA: the upload endpoint performs an early client-SHA
check and the worker always calculates the actual content SHA for the final
decision. Same-`client_file_id` replay is evaluated first and returns its
original job under the existing idempotency rules.

If only AstroJournal currently owns the SHA, a MemoryKeeper mobile upload
reuses that CommonFile and physical original and creates the explicit
MemoryKeeper link/state. It does not duplicate the original or alter the
AstroJournal record. PostgreSQL serializes derivative generation and the final
storage/CommonFile insert section per SHA, and the unique constraints on
`common_files.file_id` and
`common_file_services(file_id, service_name)` resolve concurrent races.

---

## MemoryKeeper file writes, tags and pending

All endpoints below use the protected Bearer-authenticated API router.

| Method | Endpoint | Purpose |
|--------|----------|---------|
| DELETE | `/api/memorykeeper/files/{file_id}` | Unlink MemoryKeeper and clean an unreferenced physical file |
| PATCH | `/api/memorykeeper/files/{file_id}/metadata` | Update favorite, memo and raw geography with optimistic locking |
| POST | `/api/memorykeeper/files/place-state/query` | Read mutation-ready Place state for up to 500 files |
| POST | `/api/memorykeeper/files/assign-place` | Atomically assign one registered Place to up to 500 files |
| POST | `/api/memorykeeper/files/capture-date` | Atomically set or clear a date-only user capture override for up to 500 files |
| POST | `/api/memorykeeper/files/category` | Atomically classify up to 500 files as `NORMAL` or `DAILY` |
| GET | `/api/memorykeeper/place-cleanup/groups` | List authoritative Place cleanup groups with an opaque cursor |
| GET | `/api/memorykeeper/place-cleanup/groups/{group_id}/photos` | Page through one authoritative Place cleanup group |
| GET | `/api/memorykeeper/capture-date-cleanup/groups` | List authoritative capture-date cleanup groups |
| GET | `/api/memorykeeper/capture-date-cleanup/groups/{group_id}/photos` | Page through one capture-date cleanup group |
| GET/POST | `/api/memorykeeper/tags` | List/create the user tag catalog |
| PATCH/DELETE | `/api/memorykeeper/tags/{tag_id}` | Rename, favorite or delete a tag |
| POST | `/api/memorykeeper/tags/{tag_id}/merge` | Merge a source tag into a target tag |
| POST/DELETE | `/api/memorykeeper/files/{file_id}/tags/{tag_id}` | Assign/remove a user tag |
| POST/DELETE | `/api/memorykeeper/files/{file_id}/tags/catalog/{identity}` | Restore/hide one unified tag on one file |
| GET | `/api/memorykeeper/pending` | List files without a registered MemoryKeeper Place |
| POST | `/api/memorykeeper/pending/assign-place` | Assign one Place to multiple pending files atomically |

`MemoryKeeperFileMetadataUpdate.expected_revision` protects favorite, memo and
raw geography writes. Blank memo/address strings are normalized to `null`.
`gps_lat` and `gps_lon` must be supplied together. Raw geography remains common
photo metadata, while favorite/memo are stored in the MemoryKeeper-only file
state so shared AstroJournal records are not changed.

### Cleanup group queues

The legacy photo-level `GET /api/memorykeeper/place-cleanup` endpoint remains
unchanged. The additive group endpoints accept `limit` plus an opaque
`cursor`; group-photo endpoints use an independent opaque photo cursor. A
client must not parse either `group_id` or `cursor`. Cursors are scoped to the
Place/CaptureDate queue and group/photo level; cross-queue or cross-level use
is rejected with `400 INVALID_CLEANUP_CURSOR`.

Place groups reuse the legacy `place_cleanup_condition()` predicate and
exclude DAILY photos. Their
stable identity is the canonical tuple of issue type, effective capture-date
bucket, GPS coordinates, and raw location fields. Date groups are keyed by
`cleanup_reason`, `date_basis`, and effective date. Both projections are
set-based SQL aggregates; no persistent group table or client-side full-list
grouping is required. Group order is last effective capture time descending,
then the numeric file tie-breaker descending. Cursors are valid for an
unchanged queue snapshot; after a mutation clients reload page one.

Date cleanup currently emits:

- `MISSING_CAPTURE_DATE` when the effective datetime or basis is absent.
- `FALLBACK_DATE_REQUIRES_REVIEW` for `IMPORTED` or `CREATED` fallback dates.
- `INVALID_CAPTURE_DATE` is reserved for a future persisted invalid-date state
  and is not synthesized from current rows.

Canonical `date_basis` values are `USER`, `EXIF`, `IMPORTED`, and `CREATED`.
`USER` and `EXIF` are not cleanup candidates. Place and date queues are
independent, so a NORMAL file may occur in both. DAILY affects only Place
classification and remains eligible for capture-date cleanup.

Place group list example (`GET .../place-cleanup/groups?limit=5`):

```json
{
  "items": [{
    "group_id": "<opaque>",
    "issue_type": "PLACE_UNASSIGNED",
    "title": "서울숲",
    "media_count": 12,
    "first_effective_capture_datetime": "2023-10-14T08:10:00",
    "last_effective_capture_datetime": "2023-10-14T09:20:00",
    "estimated_location": "서울숲",
    "processing_status": "WAITING",
    "representative_file_id": "<SHA-256 file_id>",
    "representative_thumbnail_url": "/api/common/gallery/<SHA-256 file_id>/thumbnail"
  }],
  "next_cursor": "<opaque-or-null>",
  "has_more": true,
  "total_groups": 8,
  "total_photos": 74
}
```

`GET .../place-cleanup/groups/{group_id}/photos?limit=50` returns
`items` containing `file_id`, `thumbnail_url`,
`effective_capture_datetime`, GPS/raw location fields,
`memorykeeper_place_id`, and `place_revision`, plus `next_cursor`,
`has_more`, and authoritative `total_photos`.

Capture-date group list uses the same page envelope. Each item contains
`group_id`, `issue_type="CAPTURE_DATE_REVIEW"`, `title`, `media_count`,
first/last effective datetime, `cleanup_reason`, `date_basis`, and the
representative file/thumbnail. Its photos endpoint returns `file_id`, raw,
user, and effective capture values, `date_cleanup_required`,
`date_cleanup_reason`, `date_revision`, and the same photo-page envelope.

### Capture-date override

`POST /api/memorykeeper/files/capture-date` uses one atomic batch contract:

```json
{
  "file_ids": ["<SHA-256 file_id>"],
  "user_capture_date": "2023-10-14",
  "expected_date_revisions": {
    "<SHA-256 file_id>": 4
  }
}
```

`user_capture_date` is a calendar date. It is stored as a naive midnight value
only together with `user_capture_precision="DATE"`; clients must not present
that midnight as a known capture time. Send `user_capture_date: null` to clear
the override and restore the existing EXIF/import/created fallback projection.
Raw EXIF, GPS/location metadata, file timestamps, and the Place relation are
never changed.

The public `date_revision` is the existing MemoryKeeper file-state `revision`.
This deliberately serializes capture-date edits with favorite/memo state edits
instead of adding another persistence column. A stale item rejects the entire
batch with no partial success:

```json
{
  "detail": {
    "code": "REVISION_CONFLICT",
    "files": [
      {
        "file_id": "<SHA-256 file_id>",
        "expected_revision": 4,
        "current_revision": 5
      }
    ]
  }
}
```

Success returns canonical read-after-write state:

```json
{
  "items": [
    {
      "file_id": "<SHA-256 file_id>",
      "user_capture_datetime": "2023-10-14T00:00:00",
      "user_capture_precision": "DATE",
       "source_capture_year": null,
       "source_capture_year_basis": null,
       "effective_capture_datetime": "2023-10-14T00:00:00",
       "effective_capture_date": "2023-10-14",
       "effective_capture_year": 2023,
       "effective_capture_precision": "DATE",
      "date_basis": "USER",
      "date_revision": 5
    }
  ],
  "updated_count": 1
}
```

The mutation writes `memorykeeper_user_capture_datetime` history and a
`MemoryKeeperCaptureDate` change event in the same transaction. Fast Gallery
card rows add source/effective capture precision fields alongside
`user_capture_datetime`, `user_capture_precision`, and `date_revision`; all
year/count/filter/order projections continue to use the effective capture
columns. Clients reload both capture-date and Place group
page one after a date mutation because the Place group key contains the date
bucket. A Place-only mutation does not affect the date cleanup predicate.

For single-photo editing, `GET /api/common/gallery/{file_id}?service_name=MemoryKeeper`
additively returns `user_capture_datetime`, `user_capture_precision`,
`source_capture_year`, `source_capture_year_basis`,
`effective_capture_datetime`, `effective_capture_date`,
`effective_capture_year`, `effective_capture_precision`, `date_basis`, and
`date_revision`. For other
services these optional fields are null. `photo_category` and
`category_revision` follow the same MemoryKeeper-only rule. Existing Gallery
detail fields keep their prior meanings.

Pending is derived from `photo_category=NORMAL` and
`common_file_metadata.memorykeeper_place_id IS NULL`; GPS and reverse-geocoded
address values do not make a file complete. Gallery
list/search accept `incomplete=true|false` for the same projection.
Pending suggestions are optional (`include_suggestions=true`) and reuse only
the existing registered Place matcher; the default list performs no provider
lookup and no automatic Place creation.

### Batch Place state

`POST /api/memorykeeper/files/place-state/query` accepts one to 500 unique SHA-256
`file_ids` and returns items in the same order:

```json
{
  "file_ids": ["<SHA-256 file_id>"]
}
```

```json
{
  "items": [
    {
      "file_id": "<SHA-256 file_id>",
      "common_file_id": 123,
      "gps_lat": 37.5,
      "gps_lon": 127.0,
      "memorykeeper_place_id": null,
      "place_match_revision": 0,
      "photo_category": "NORMAL",
      "category_revision": 0
    }
  ]
}
```

The endpoint accepts both pending and registered MemoryKeeper files, including
shared assets with a MemoryKeeper service link. GPS and Place values may be
`null`. Deleted, missing, and files without a MemoryKeeper service link are
rejected as a whole with the existing `MEMORYKEEPER_FILES_NOT_FOUND` batch
error. The numeric
`common_file_id` is `common_files.id`; `file_id` remains the SHA-256 identifier.

### Generic atomic Place assignment

`POST /api/memorykeeper/files/assign-place` accepts one to 500 unique SHA-256
file IDs, one required active Place, and the current
`common_file_metadata.place_match_revision` for every file:

```json
{
  "file_ids": ["<SHA-256 file_id>"],
  "memorykeeper_place_id": "<Place UUID>",
  "expected_place_revisions": {
    "<SHA-256 file_id>": 0
  }
}
```

The revision-map keys must exactly match `file_ids`, and every revision must be
non-negative. The response keeps the existing `FilePlaceResponse` item shape
and adds `assigned_count` around the batch:

```json
{
  "items": [
    {
      "file_id": "<SHA-256 file_id>",
      "memorykeeper_place_id": "<Place UUID>",
      "place_display_name": "Example Place",
      "place_canonical_name": "Example Place",
      "geocoded_place_name": "Raw EXIF location",
      "place_match_source": "USER",
      "place_match_distance_m": 12.3,
      "place_revision": 1
    }
  ],
  "assigned_count": 1
}
```

The service locks eligible files in deterministic numeric-ID order, validates
all requested revisions before mutation, and commits the entire batch once. A
missing file or `REVISION_CONFLICT` rolls the whole batch back. It supports
pending-to-Place, registered Place A-to-B, and existing Place B-to-B changes;
the last case keeps the existing `_set_relation()` no-op revision semantics.
Manual assignment works without GPS (distance is `null`) and never enforces the
Place radius. It changes only the registered Place relation and does not modify
raw GPS/address metadata.

This generic endpoint differs from
`POST /api/memorykeeper/pending/assign-place`: the older endpoint remains
Pending-only and continues to return `FILES_NOT_PENDING` for registered files.
Its request, response, conflict, and atomicity contracts are unchanged.

### Final photo category

`POST /api/memorykeeper/files/category` accepts one to 500 unique SHA-256 file
IDs, one final category, and the current independent category revision for
every file:

```json
{
  "file_ids": ["<SHA-256 file_id>"],
  "photo_category": "DAILY",
  "expected_category_revisions": {
    "<SHA-256 file_id>": 0
  }
}
```

The revision-map keys must exactly match `file_ids`. The service locks files,
category state, and Place metadata in deterministic numeric-ID order and
validates every revision before writing. Any stale item rejects the entire
batch:

```json
{
  "detail": {
    "code": "REVISION_CONFLICT",
    "files": [{
      "file_id": "<SHA-256 file_id>",
      "expected_revision": 0,
      "current_revision": 1
    }]
  }
}
```

Success returns the canonical category and Place projection:

```json
{
  "items": [{
    "file_id": "<SHA-256 file_id>",
    "photo_category": "DAILY",
    "category_revision": 1,
    "memorykeeper_place_id": null,
    "place_match_source": "USER",
    "place_revision": 1
  }],
  "updated_count": 1
}
```

Setting DAILY clears only the registered MemoryKeeper Place relation and marks
the no-Place decision as USER-owned. It never alters raw GPS, reverse-geocoded
address, EXIF, or original file metadata. Setting DAILY back to NORMAL leaves
the relation empty, makes it eligible for Place cleanup and future automatic
matching, and does not immediately run matching. Explicitly assigning a Place
to a DAILY photo atomically returns it to NORMAL. Repeating the same category
is idempotent and does not increment `category_revision`.

Automatic upload matching, GPS reconciliation, explicit reclassification, and
the Place backfill utility preserve both USER Place decisions and DAILY
photos. Category changes append `memorykeeper_photo_category` history and a
`MemoryKeeperPhotoCategory` common change event. After mutation, clients reload
Fast Gallery photos/summary/hierarchy plus the Place cleanup/pending queues;
capture-date cleanup needs reloading only when its own date state changes.

---

## Gallery

Legacy Gallery list/search/map/timeline/statistics endpoints default to
`MemoryKeeper` when `service_name` is omitted. Supply
`service_name=AstroJournal` to query AstroJournal assets.

| Method | Endpoint | Response Model | Status |
|--------|----------|----------------|--------|
| GET | `/api/common/gallery` | `GalleryListResponse` | 200 |
| GET | `/api/common/gallery/{file_id}` | `GalleryDetailResponse` | 200 / 404 |
| GET | `/api/common/gallery/search` | `GallerySearchResponse` | 200 |
| GET | `/api/common/gallery/map` | `MapMarkerListResponse` | 200 |
| GET | `/api/common/gallery/timeline` | `TimelineResponse` | 200 |
| GET | `/api/common/gallery/statistics` | `StatisticsResponse` | 200 |

### List Query

- `page` (default 1)
- `page_size` (default 20, max 200)
- `sort` (default `capture_datetime_desc`)
- `service_name` (optional)
- `incomplete` (optional; MemoryKeeper derived Place state)

### List Item Schema

`file_id`, `filename`, `preview_url`, `thumbnail_url`, `capture_datetime`, `country`, `city`, `place_name`, `camera_model`, `favorite`, `memo`, `metadata_revision`, `photo_category`, `category_revision`, `incomplete`, `has_gps`, `has_ai_tag`, `service_name`

### Search Query

`year`, `country`, `city`, `camera`, `tag`, `favorite`, `incomplete`, `service_name`, `date_from`, `date_to`, `keyword`, `page`, `page_size`, `sort`

### Detail Schema

Metadata 전체, `ai_tags`, `user_tags`, 통합 `tags`, `storage_path`, preview/thumbnail/original URL, `history_count`, `photo_category`, `category_revision`

- `service_name=MemoryKeeper`: `ai_tags`는 curation V1의 한국어 자동 태그이며
  `tags`는 USER 우선 사용자-facing 통합 목록이다. 자동 태그에는
  `canonical`, `display_name`, `aliases`, `curation_version`이 포함된다.
- `service_name=AstroJournal`: 기존 `ai_tags` raw label 의미를 유지한다.
- MemoryKeeper의 `tag`/`keyword` 검색은 한국어 display/alias 및 영어
  canonical/raw alias를 같은 의미 cluster로 검색한다.

### MemoryKeeper Unified Tag Catalog

기존 `/api/memorykeeper/tags` USER CRUD는 호환용으로 유지한다. 일반 UI는
source를 노출하지 않는 다음 additive API를 사용한다.

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/memorykeeper/tags/catalog` | USER + curated AI 통합 목록 |
| PATCH | `/api/memorykeeper/tags/catalog/{identity}` | rename, 동일 이름이면 자동 merge |
| DELETE | `/api/memorykeeper/tags/catalog/{identity}` | USER 삭제 또는 AI canonical suppression |

Catalog item은 `identity`, `display_name`, `usage_count`, `favorite`, `revision`,
`editable`, `canonical_references`를 반환하며 `source`는 consumer contract에 없다.
PATCH body는 `name`, `revision`이다. AI identity는 `ai:{canonical}`, USER-managed
identity는 `tag:{id}`이며 mutation 결과가 USER-managed identity로 승격될 수 있다.

### MemoryKeeper file-level tag visibility

Catalog DELETE는 모든 MemoryKeeper 파일에 적용되는 전역 정책이다. 사진 한 장의
표시 태그를 제거할 때는 반드시 아래 file-level API를 사용한다.

| Method | Endpoint | Input | Result |
|--------|----------|-------|--------|
| DELETE | `/api/memorykeeper/files/{file_id}/tags/catalog/{identity}` | query `expected_revision` | 해당 파일에서 identity 숨김 |
| POST | `/api/memorykeeper/files/{file_id}/tags/catalog/{identity}` | JSON `{ "expected_revision": n }` | suppression 해제 및 identity 복원/할당 |

두 응답은 `file_id`, 요청한 `identity`, `hidden`, 새 `revision`을 반환한다.
`expected_revision`은 Gallery의 `metadata_revision`과 같은 optimistic-lock 영역이며
불일치하면 기존 `REVISION_CONFLICT` 409를 반환한다. USER relation과 같은 의미의
AI canonical이 함께 있으면 DELETE는 USER relation을 tombstone 처리하는 동시에
canonical을 파일 단위로 숨겨 refresh 시 AI가 다시 나타나지 않게 한다.

처리 순서는 raw Vision → curation → global canonical override → USER projection →
file suppression → 최종 `tags`이다. raw Vision row/confidence/Vision job은 변경하지
않는다. Gallery detail, PhotoDetail이 사용하는 detail projection, `tag`/`keyword`
검색 및 Catalog `usage_count`가 같은 suppression을 사용한다. POST restore 또는
기존 numeric USER-tag assign은 연결 가능한 canonical suppression을 해제한다.
mutation은 `MemoryKeeperFileTag` change event를 생성하며 DELETE는 tombstone이다.
MemoryKeeper service link가 없으면 404이고, shared file의 AstroJournal raw
projection에는 영향을 주지 않는다.

### MemoryKeeper automatic-tag operations

설정 화면은 공통 운영 Dashboard의 DB 용어를 해석하지 않고 다음 Bearer 보호 API를
사용한다. 모든 집계와 retry 대상은 현재 `MemoryKeeper` service link가 있는 파일로
제한되며 AstroJournal-only job은 제외된다.

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/memorykeeper/auto-tags/status` | credential, worker, queue, 월 사용량과 curation 상태 |
| GET | `/api/memorykeeper/auto-tags/failed` | 안전하게 redaction된 실패 목록; `page`, `page_size` |
| POST | `/api/memorykeeper/auto-tags/retry-failed` | retry 가능한 FAILED를 WAITING으로 재큐잉; `limit` 기본 100, 최대 500 |
| POST | `/api/memorykeeper/auto-tags/jobs/{job_id}/retry` | 같은 내부 정책으로 한 job 재시도 |
| GET | `/api/memorykeeper/auto-tags/curation-preview` | raw label을 변경하지 않는 제한형 preview; `sample_limit` 기본 200, 최대 500 |

Status 필드 의미:

- `credential_ready`: 설정된 Google Vision credential 파일이 존재한다.
- `worker_online`: `VisionWorker` heartbeat가 기존 60초 online 기준을 만족한다.
- `service_available`: credential과 worker가 준비되었는지를 뜻한다. quota 고갈은
  서비스 장애로 취급하지 않으며 이 값 대신 아래 quota 필드로 구분한다. 일부
  FAILED job의 존재만으로 false가 되지도 않는다.
- `quota_available`: 현재 월에 예약 가능한 Vision unit이 1 이상인지 나타낸다.
- `monthly_limit_reached`: 유효 월 상한에 도달했으면 true다.
- `quota_waiting_count`: 상한 도달 중인 MemoryKeeper 범위 WAITING job 수다.
- `waiting_count`, `processing_count`, `failed_count`: MemoryKeeper 범위의 활성 job 수.
- `today_completed_count`, `last_processed_at`, `last_failure_at`: UTC 기준 처리 상태.
- `monthly_usage`: 현재 월 `common_api_usage`의 실제 Vision 호출 unit.
- `monthly_limit`: 서버 설정과 무관하게 900을 넘지 않는 유효 상한. 현재 Google
  Vision 무료 1000 unit 중 100 unit은 결제 방지용 보호 버퍼다. UI는 이 값을
  하드코딩하지 않는다.
- `monthly_remaining`: `max(0, monthly_limit - monthly_usage)`.
- `curation_version`: 현재 read-time curation 정책 버전.

Failed 목록은 public SHA-256 `file_id`, numeric `job_id`, `failed_at`,
`retry_count`, `safe_error_code`, `retryable`만 반환한다. exception stack, provider
response, credential path/token과 원본 `last_error`는 반환하지 않는다. retry는 최대
실패 3회이며 성공/PROCESSING/WAITING job은 skip한다. usage limit pre-check에 걸린
job은 FAILED가 되지 않고 WAITING과 기존 retry count를 그대로 유지한다. retry는
raw AI tag와 성공 결과를 먼저 지우지 않는다.

현재 Vision 기능은 Google Cloud Vision `LABEL_DETECTION`만 호출하며 사진 한 장의
한 번 분석을 1 unit으로 예약한다. `common_api_usage`는 service별로 나뉘지 않은
`GOOGLE/VISION/year/month` 행이므로 MemoryKeeper와 AstroJournal 호출을 합산한다.
Worker의 사전 잔여량 검사는 빠른 대기 판단용이며, 실제 provider 호출 직전 DB의
조건부 UPDATE로 unit을 원자적으로 예약한다. 동시 worker가 마지막 한 unit을
관찰해도 하나만 900번째 unit을 예약할 수 있다. 예약에 실패한 job은 FAILED로
바뀌지 않고 WAITING, 기존 `retry_count`, raw tag를 유지한다. 월 키가 UTC
`year/month`이므로 다음 달에는 별도 reset 작업 없이 새 월 사용량으로 자동
재개한다. provider가 예약 후 실패한 경우에는 안전을 위해 예약 unit을 반환하지
않는다.

Curation V1은 raw Vision row에서 매 조회 시 계산되므로 별도의 재정리 mutation은
없다. Preview는 전체 raw file/tag count를 가벼운 aggregate로 계산하고 최대
`sample_limit` 파일만 현재 규칙으로 평가한다. `evaluated_file_count`, `has_more`로
sample 범위를 표시하며 `projected_curated_tag_count`, `zero_tag_file_count`,
`mapped_percentage`는 평가 sample 기준이다. Catalog override/file suppression을
변경하지 않는 순수 read-only curation-stage preview다.
따라서 preview는 Vision quota가 소진되어도 호출 가능하고 외부 API unit을
소비하지 않는다.

Vision 성공 시 MemoryKeeper service link가 있으면 기존 `MemoryKeeperFileTag`
UPDATE change event를 생성하여 Gallery/PhotoDetail/Catalog 캐시를 갱신할 수 있다.
이번 계약은 MemoryKeeper 전용 ON/OFF나 적게/보통/많이 정책을 추가하지 않는다.
공통 Vision queue가 AstroJournal에도 사용되므로 global OFF는 허용하지 않으며,
현재 0~5개 유용한 태그 정책을 설정 개수를 위해 확장하지 않는다.

### MemoryKeeper semantic reset

Reset은 MemoryKeeper PC의 "처음부터 다시 구성"을 위한 MemoryKeeper-only semantic
초기화다. **원본 사진 삭제 기능이 아니다.** 두 endpoint 모두 기존 Bearer 인증을
요구한다.

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/memorykeeper/reset/preview` | 현재 영향과 보존 범위를 read-only로 계산 |
| POST | `/api/memorykeeper/reset/execute` | 명시적 확인 후 하나의 DB transaction으로 실행 |

Preview body는 없으며 다음 필드를 반환한다.

- 초기화 규모: `memorykeeper_file_count`, `place_count`, `user_tag_count`,
  `favorite_count`, `memo_count`, `file_tag_relation_count`,
  `file_tag_suppression_count`, `pending_count`, `upload_job_count`.
- 보존 규모: `preserved_common_file_count`, `preserved_raw_vision_count`,
  `shared_with_other_service_count`.
- 실행 차단: `active_upload_job_count`, `processing_vision_job_count`,
  `reset_blocked`.

`preserved_raw_vision_count`는 raw AI label이 있거나 COMPLETED 분석 이력이 있는
MemoryKeeper 파일 수다. 정상적인 zero-label 완료 결과도 재사용 대상으로 포함한다.

Execute request:

```json
{ "confirmation": "RESET_MEMORYKEEPER" }
```

다른 값이나 필드 누락은 `422`다. 성공 응답은 `reset_completed`,
`affected_file_count`, `removed_place_count`, `removed_user_tag_count`,
`cleared_state_count`, `preserved_common_file_count`,
`preserved_raw_vision_count`, `reset_event_cursor`를 반환한다.

MemoryKeeper `WAITING`/`PROCESSING` upload job 또는 다른 service link가 없는
MemoryKeeper-only `PROCESSING` Vision job이 있으면 실행하지 않고 다음 `409`를
반환한다.

```json
{
  "detail": {
    "code": "MEMORYKEEPER_RESET_BLOCKED",
    "active_upload_job_count": 1,
    "processing_vision_job_count": 0
  }
}
```

실행은 MemoryKeeper service link, per-file favorite/memo, Place relation/master,
USER tag relation/master, file suppression, canonical override, MemoryKeeper semantic
history와 이전 MemoryKeeper upload idempotency job을 제거한다. 기존 upload job을
제거하는 이유는 의도적인 재등록이 이전 `client_file_id` replay에 가로막히지 않게
하기 위해서다. CommonFile, SHA-256, raw metadata, raw AI label/confidence, 완료된
Vision 결과, 물리 asset, AstroJournal link/ObservationRecord는 보존한다.

다른 service 소비자가 없는 MemoryKeeper-only WAITING/FAILED Vision job은 reset 후
불필요한 Google 호출을 막기 위해 비활성화한다. shared/Astro job과 COMPLETED 결과는
보존한다. 동일 SHA 재등록 시 완료/raw 결과가 있으면 재사용하고, 결과가 전혀 없을
때만 새 WAITING job을 만든다. 모든 변경은 단일 transaction이며 마지막에
`MemoryKeeperReset` high-level change event 하나를 기록한다. 클라이언트는 이 event로
Gallery/Home/Visit/Travel/Tags/Pending/Places cache 전체를 invalidate해야 한다.

### Map Item Schema

`file_id`, `latitude`, `longitude`, `place_name`, `thumbnail`, `year`, `service_name`

---

## Monitoring

### `GET /api/common/health`

**200**
```json
{
  "status": "OK",
  "version": "1.0.0",
  "database": "OK",
  "storage": "OK",
  "vision": "OK",
  "weather": "OK",
  "geocoding": "OK",
  "places": "OK",
  "astrometry": "OK",
  "time": "ISO-8601"
}
```

### `GET /api/common/dashboard`

**200**: `version`, `upload`, `vision`, `api_usage`, `storage`, `workers[]`

Worker 항목: `name`, `status` (`RUNNING`/`STOPPED`/`OFFLINE`), `last_heartbeat`, `processed_today`, `failed_today`, `current_job_id`, `version`

---

## API Keys

| Method | Endpoint | Status | Description |
|--------|----------|--------|-------------|
| GET | `/api/common/api-keys/` | 200 | 목록 |
| POST | `/api/common/api-keys/` | 200 | 생성 (암호화 저장) |
| PATCH | `/api/common/api-keys/{key_id}` | 200 | key/description/enabled 갱신 |
| DELETE | `/api/common/api-keys/{key_id}` | 200 | 삭제 |

Request (`POST`): `{ "service_name", "api_key", "description?", "enabled?" }`.
Supported service names are `GOOGLE_GEOCODING`, `GOOGLE_PLACES`, `WEATHER`, and
`ASTROMETRY`. Read/write responses expose `configured`, `enabled`, metadata,
and `masked="****"`; they never expose stored ciphertext or plaintext.

---

## Vision Queue / Worker (HTTP 아님)

| Component | Entry | Notes |
|-----------|-------|-------|
| UploadWorker | `python -m worker.background_worker` | UploadJob → Plugins → Vision Queue |
| VisionWorker | `python -m worker.vision_worker` | VisionJob → VisionPlugin |
| Folder Watcher | `python -m watcher.folder_watcher` | PC 폴더 → Upload API |

Vision Queue 테이블: `common_vision_jobs`  
상태: `WAITING` → `PROCESSING` → `COMPLETED` / `FAILED`
