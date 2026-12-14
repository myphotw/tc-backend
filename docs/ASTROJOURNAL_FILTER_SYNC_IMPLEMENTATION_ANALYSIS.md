# AstroJournal 필터 및 촬영 기록 동기화 확장 사전 분석

## 1. 분석 기준 및 범위

- **백엔드:** `D:/999. etc/tc-backend`, `main` / `02353e147c27bf85e223ba1fe6b130f25d84a130`. 로컬 `origin/main` 추적 참조도 같은 커밋이며 시작 시 작업 트리는 깨끗했다. 원격 조회는 하지 않았다.
- **앱 교차 확인:** `D:/999. etc/astro_journal`, `main` / `14383a08d97477ecf12181842f92c0cfbc106bcd`. 클라이언트가 실제 전송·복원하는 필드를 확인하기 위해 소스만 읽었다. 이하 `lib/`는 이 앱 체크아웃 기준이다. 설치된 앱이나 NAS의 버전·데이터는 미확인이다.
- **결론:** 장비의 필터 정의는 이미 `capture_capability`로 공유되지만, 촬영마다 실제 사용한 필터와 사용자 확정 촬영 설정은 공유되지 않는다. 공용 필터 원본, 장비 연결, 기록의 촬영 당시 스냅샷을 구분하고, 기록 Push와 **Gallery** Pull 계약을 함께 확장해야 한다. 업로드 Worker에서 EXIF를 더 읽는 것만으로는 동일한 기록을 복원할 수 없다.
- 이 문서 외 파일 변경, 테스트·빌드·서버·마이그레이션 실행, DB/NAS 접속, Git commit/push는 하지 않았다. 아래 설계와 검증 항목은 모두 제안이며 구현·통과 결과가 아니다.

## 2. 현재 백엔드 구조

`app/main.py::protected_api_router`에 Astro 도메인과 공통 API가 등록된다. 세션은 `app/common/database.py::get_db`, 모델 메타데이터는 `app/common/model_registry.py::Base` 등록 체계를 쓴다. `app/common/security/auth.py::require_backend_auth`는 `TC_BACKEND_AUTH_TOKEN` 설정 시 공유 Bearer 토큰을 검증하고 실패하면 `401 UNAUTHORIZED`를 반환한다. 비설정/공백일 때 우회되는 기존 정책이며, 이 경로에 사용자별 권한·테넌트 구분은 없다.

| 계약 | Router → 주요 구현 | 실제 역할 |
|---|---|---|
| `GET/POST /api/astro/equipment`, `GET/PATCH/DELETE /{equipment_id}` | `app/astrojournal/routers/equipment.py` → `services/equipment_service.py::EquipmentService` → `repositories/equipment_repository.py::EquipmentRepository` | 장비 aggregate. POST 201, PATCH/DELETE revision 입력 계약은 `expected_revision`(DELETE는 쿼리). |
| `GET/POST /api/astro/records`, `GET/PATCH/DELETE /{record_id}` | `app/astrojournal/routers/observation_records.py` → `services/observation_record_service.py::ObservationRecordService` → `repositories/observation_record_repository.py::ObservationRecordRepository` | 기록 쓰기·활성 기록 읽기. POST 201, PATCH 본문 `revision`, DELETE에는 revision 인자 없음. 목록은 배열로 대상·즐겨찾기·대표 필터, 촬영시각/ID 내림차순. |
| `GET /api/astro/gallery`, `GET /{record_id}` | `app/astrojournal/routers/gallery.py` → `services/gallery_service.py::AstroGalleryService` → `repositories/gallery_repository.py::AstroGalleryRepository` | 앱의 사진 목록·상세/Pull 투영. 목록 `items/page/page_size/total`, 대상·즐겨찾기·날짜 필터. 상세만 Plate Solve 본문 포함. |
| `POST /api/common/upload`, `GET /api/common/upload/jobs[/{job_id}]` | `app/common/routers/upload.py::upload_file`, `routers/upload_jobs.py` → `services/upload_job_service.py::UploadJobService` / `repositories/upload_job_repository.py::UploadJobRepository` → `worker/background_worker.py::process_upload_job` | 파일 업로드·후처리·Job 상태. 촬영 기록 저장과는 별도. |
| `GET /api/common/changes` | `app/common/routers/changes.py::list_changes` → `services/changes_service.py::ChangesService` → `repositories/change_event_repository.py::ChangeEventRepository` | 서비스 필터가 있는 증분 변경 피드. 리소스 본문이 아니라 ID/revision/상태 전달. |
| 기타 Astro 라우트 | `app/astrojournal/routers/{observation_sites,multi_night_framing_references,catalog_favorites,events,plate_solve,reset}.py` | `/api/astro` 아래 각각 `observation-sites`, `multi-night-framing-references`, `catalog-favorites`, `events`, `plate-solve`, `reset/{preview,execute}`. 이 라우트에 공용 필터나 필터 스냅샷 API는 없다. |

경로가 짧은 `services/`, `repositories/`, `schemas/` 표기는 해당 Router와 같은 도메인 디렉터리 기준이다. 응답 DTO는 `app/astrojournal/schemas/{equipment,observation_record,gallery}.py`, `app/common/schemas/{changes,upload_job}.py`에 있다.

### 촬영 기록의 생명주기 — 확인된 동작

1. **Create** — `ObservationRecordService.create`는 Astro reset 공유 잠금을 잡고, `client_record_id`가 있으면 기존 결과를 조회한다. 기존 tombstone도 재사용 경로에서 반환될 수 있으며 레코드를 새로 만들거나 요청 본문으로 덮어쓰지 않는다. 신규는 `file_id`로 활성 CommonFile을 잠그고 Astro 링크 보장, 대표사진 강등, 기록 flush, 파일 cleanup 취소, Plate Solve enqueue, 선택적 `upload_job_id` hold 소비, 이벤트를 한 DB 트랜잭션에서 처리한다. Job ID는 완료된 동일 파일 Astro 업로드여야 한다(위반 422). `catalog_object_id` 없는 대표사진도 422. 동시에 같은 client ID가 들어오면 DB 부분 UNIQUE와 rollback 후 조회로 재사용한다.
2. **Patch** — `ObservationRecordService.update` → `ObservationRecordRepository.update_if_revision`: `model_dump(exclude_unset=True)`로 누락값 보존, `WHERE id AND deleted_at IS NULL AND revision = :revision`로 조건부 갱신. 성공 시 기록과 연쇄 대표 강등에 각각 revision/UPDATE; 이벤트와 같이 commit. 불일치 `409`의 `detail`은 `code=REVISION_CONFLICT`, `record_id`, `expected_revision`, `current_revision`; 대표사진 제약 경로에는 별도 `REPRESENTATIVE_CONFLICT`가 있다. `captured_at`, `favorite`, `representative`에 명시적 null은 거부한다. 서버 DTO가 허용하는 필드와 앱에서 실제 보내는 필드는 다르다(§5).
3. **Read** — `ObservationRecordRepository.get/list`는 기본적으로 `deleted_at IS NULL`을 적용한다. Gallery는 여기에 Astro 서비스명, 활성 CommonFile, Astro 서비스 링크를 요구하고 metadata/equipment/Plate Solve를 외부 조인한다(`AstroGalleryRepository._base_query`). 즉 **기록 API에서 보이지만 Gallery에서 404일 수 있다**. Record detail은 `PlateSolveReadService.for_file`, Gallery detail은 `.from_job`을 사용한다. Gallery 목록과 상세 공통 매핑은 `AstroGalleryService._to_item`이다.
4. **Delete** — `ObservationRecordService.soft_delete`는 파일 락 아래 재확인, soft delete 및 revision 증가, DELETE tombstone, 필요 시 durable cleanup 요청을 commit한 뒤 파일 cleanup을 시도한다. 재삭제는 기존 tombstone을 반환하며 cleanup을 다시 시작하지 않는다. 마지막 기록이라는 사실만으로 즉시 원본 삭제를 보장하지 않으며, `AstroJournalFileCleanupService`의 공유 링크·진행 작업·업로드 hold 조건을 따른다. `AstroJournalResetService.execute`는 별도 경로로 기록을 하드 삭제하고 `AstroJournalReset` 이벤트를 남긴다. 일반 DELETE와 reset을 같은 것으로 설계하면 안 된다.

## 3. 기존 장비 및 필터 데이터 구조

**확인:** `app/astrojournal/models/equipment.py::AstroEquipment` → `astro_equipment`: 문자열 UUID PK, `name`, `kind`, `purpose`, `is_active`, `focal_length_mm`, `aperture_mm`, `fov_width_degrees`, `fov_height_degrees`, `sort_order`, `revision`, timestamps/`deleted_at`. 자식은 `astro_equipment_eyepieces`, `astro_equipment_exposure_capabilities`, `astro_equipment_exposure_values`. AZ/EQ 노출 헤더는 장비+tracking mode UNIQUE, `discrete`/`range`, 초 단위 `NUMERIC(12,6)` 및 이산 값 자식. `EquipmentRepository.capabilities/replace_capability`가 조립·교체한다.

- `astro_equipment.capture_capability`는 nullable PostgreSQL JSONB(SQLite 테스트용 JSON variant, Alembic `20261028_0011`). `EquipmentCreate/Update/Response`에 들어간다. `schemas/capture_capability.py::EquipmentCaptureCapability`의 `version=1`, `modes`, `gain_capability`, `filters`, `channel_combinations`과 Dart `lib/data/models/equipment_capture_capability.dart`의 JSON 직렬화가 대응한다.
- **장비 전용 필터의 실제 데이터는 `filters[]` 안 `id: str`, `type`, `name: str`뿐**이다. 유형 `off`, `broadband`, `dualBand`, `narrowBand`, `custom`; `id` 유일성은 해당 프로필의 필터 배열 안에서만 검증한다. 전역 ID, 제조사, 제품명 별도 필드, 통과대역, 연결 테이블, 사용 기록 FK는 없다. 같은 `id`가 다른 장비에서 같은 제품이라는 보장도 없다.
- `CaptureModeCapability`는 `id/type/label/exposure_capability`를 가진다. `altAz`, `equatorial`, `altAzDerotated`, `custom`별 `discrete/range/free_input_range`(또는 null); gain은 `discrete/range`. `ChannelCombinationCapability`는 라벨·primary 허용 범위/step을 저장한다. 모드가 특정 필터를 참조하거나 실제 촬영 노출·gain·혼합 비율을 저장하는 구조는 아니다. Strict Pydantic, unknown key 금지, finite/범위/step, 공백·중복 ID, UTF-8 JSON 64 KiB 제한이 있다. 기존 AZ/EQ 자식과 이 일반화 프로필은 독립적이다.
- `EquipmentService.create`는 활성 UUID 재전송에 기존 aggregate, tombstone UUID에 409. `update/soft_delete`는 `EquipmentRepository.get(lock=True)`의 `FOR UPDATE`, `expected_revision`, `409 REVISION_CONFLICT`를 사용한다. PATCH에서 `capture_capability` 누락 보존 / null 해제 / 객체 전체 교체, 변경 이벤트와 같은 트랜잭션. 삭제는 장비 tombstone, 기존 자식 삭제 및 기본 장비를 가리킨 관측지 변경 이벤트가 발생한다. 촬영 기록 연결을 이름 일치로 유추하지 않는다. `20261012_0009` FK는 **물리적** 장비 삭제 때만 `SET NULL`; Gallery는 soft-deleted 장비가 조인되면 현재 이름과 삭제 플래그도 제공한다. 이름 스냅샷은 별도 필드다.
- **앱 Push/Pull:** `lib/data/models/equipment.dart::Equipment.toMap/fromMap` → SQLite `equipment.capture_capability_json`; `EquipmentLocalDataSource._enqueueSnapshot` → `equipment_sync_outbox`/`equipment_sync_state` → `EquipmentSyncCoordinator._process` → `TcBackendEquipmentService.create/update/delete`. 동일 UUID를 서버 계약에 사용한다. Pull은 coordinator의 목록/상세 및 `applyChange` → `EquipmentLocalDataSource.applyRemoteAggregate/applyRemoteDelete`; revision 비교, canonical snapshot과 후속 outbox rebase, 충돌 기록이 있다. `EquipmentRemoteAggregate.captureCapabilityIncluded`는 응답 키 존재를 구분하고, `prepareCaptureCapabilityBootstrap`은 과거 canonical 스냅샷에 키가 없던 특정 기존 로컬 값만 보정한다. 이미 서버가 null을 반환한 기록을 임의로 되살리는 방식은 아니다. 이를 신규 필터에도 무조건 적용하거나 전체 재전송하면 안 된다.

## 4. 공용 외장필터 신규 구조 제안

다음은 **가칭**이며 기존 테이블/필드가 아니다.

| 객체 | 최소 스키마 / 영향 |
|---|---|
| `astro_external_filters` | 장비와 독립된 UUID PK, `manufacturer`, `product_name`, `filter_type`, `revision`, `created_at`, `updated_at`, `deleted_at`; AstroJournal 공유 리소스로 운영. 새 이름을 바꾸어도 UUID 유지. 제조사·제품명으로 기존 기록이나 장비 전용 필터를 자동 연결하지 않는다. 제품명 중복 정책은 아직 미정. |
| `astro_external_filter_bands` | `filter_id` FK + `sort_order` 복합 PK(또는 별도 PK와 위치 UNIQUE), `center_wavelength_nm`, `bandwidth_nm`을 명시 단위의 유한 양수로 저장. DB와 DTO에서 범위·유효 자릿수·최대 항목·정렬을 검증. `bandwidth`의 물리 정의와 광대역/불명 대역을 빈 배열로 허용할지 먼저 확정. 필터와 함께 한 aggregate 안에서 변경; 별도 sync 이벤트 불필요. |
| `astro_equipment_external_filters` | `(equipment_id, filter_id)` 복합 PK/FK, 필요 시 장비별 표시 순서. 장비·필터 FK는 기본 `RESTRICT`/`NO ACTION` 검토, 역방향 `filter_id` 인덱스. 같은 필터를 여러 장비에서 연결 가능. 참조가 남아 있어도 필터 soft delete 시 **활성 선택 목록**에서 제외; 링크를 조용히 대량 삭제하거나 각 Equipment의 revision을 암묵적으로 바꾸지 않는다. 관리 화면에 삭제된 연결을 표시하고 해제할 수 있다. |

Equipment 조회에는 `capture_capability.filters`를 그대로 두고 별도 선택 필드 `external_filter_ids`를 추가하는 것을 권장한다. 실제 표시값은 공용 필터 목록/상세와 합성한다. 필요한 경우 배치 projection을 별도 제공하되 장비당 추가 SELECT와 장비 응답의 캐시 무효화 혼동을 피한다. PATCH 누락은 유지, `[]`는 전체 해제, null은 422로 정의한다. 신규 연결은 활성 ID만 허용하되 기존 tombstoned 연결을 그대로 유지·해제하는 요청까지 실패시키지 않는다. `EquipmentService._parent_values`는 신규 child 필드를 따로 제외해야 한다(현재는 DB 루트 필드 자동 매핑). 연결 관련 변경만 기존 Equipment event/revision을 사용하고, 필터 이름·대역 변경은 별도 `ExternalFilter` 이벤트로 반영한다.

삭제와 링크 추가/기록 스냅샷 작성의 경쟁은 DB FK만으로 막을 수 없다(soft delete는 행을 남김). 필터 활성 확인과 저장을 같은 트랜잭션에서 수행하고 필터 행 락, 정렬된 ID 락 순서 및 기존 reset/피드 fence와 lock order를 설계·검증한다. 저장 후 이름 변경·삭제가 발생해도 이전 스냅샷은 그대로다.

장비 전용 필터의 제조사·스펙을 확장해야 한다면 기본값은 **기존 strict v1 JSON을 그대로 두고 장비 UUID + 전용 필터 ID로 식별하는 별도 opt-in 확장**이다. v1 필터 사양에 새 키를 넣으면 현행 서버 검증이 거부하며, 신형 서버가 받아도 구형 앱의 `fromJson/toJson` 전체 교체 시 모르는 키가 유실될 수 있다. 향후 v2 JSON을 택하려면 이전 앱의 round-trip 및 protocol negotiation을 함께 설계한다.

## 5. 촬영 기록 전체 필드 조사표

### 5.1 NAS 기록 (`astro_observation_records`) — DB 전체 컬럼

근거: `app/astrojournal/models/observation_record.py::ObservationRecord`, `schemas/observation_record.py::{ObservationRecordCreate,ObservationRecordUpdate,ObservationRecordResponse,ObservationRecordDetailResponse}`, `ObservationRecordService.create/update/soft_delete` 및 `AstroGalleryService._to_item`. 표의 C/P는 현재 서버 Create/Patch 입력이며, 기록 List/Detail은 아래 모든 DB 컬럼을 응답한다. 앱 Push는 `PhotoRegistrationService.registerPhotoRecord`, `TcBackendUploadService.observationRecordPayload`, `GalleryShootingRecordRepositoryAdapter.update`; Pull은 `RemoteGalleryDataSource.getDetail`과 `GalleryObservationProjection.toShootingRecord` 기준이다.

| 실제 필드 / DB 타입 | NAS API 공유·생성 | 수정·Push/Pull 및 비고 |
|---|---|---|
| `id` / String(36) PK | 서버 UUID, 응답 `id`와 `record_id` 동일 | 변경 불가. Gallery·피드 `record_id`/`resource_id`; 앱 `backendRecordId`. |
| `file_id` / Integer FK NOT NULL | C 필수. **CommonFile numeric PK** | P 없음. 앱 Job `common_file_id` → C `file_id`; Gallery `common_file_id`이고 Gallery `file_id`는 SHA. |
| `service_name` / String(50) NOT NULL | 서버 `AstroJournal` | C/P 입력 없음. Record 응답/피드; Gallery에는 별도 키 없음. |
| `client_record_id` / String(36) null | C 선택 UUID, `(service_name,client_record_id)` 부분 UNIQUE | P 없음. 앱 outbox 생성 시 별도 UUID. Record 응답에는 있고 Gallery에는 없음. |
| `catalog_object_id` / String(255) null | C, 앱 `celestialObjectId` → C | P·Push·Gallery Pull. 백엔드 카탈로그 FK가 아님. 대표사진이면 필수. |
| `captured_at` / timezone DateTime NOT NULL | C 필수, 앱 UTC ISO 직렬화 | P·Push·Gallery Pull. 파일 EXIF `capture_datetime`과 별도. |
| `latitude` / Float null | C, `exif.lat`, DTO ±90 | P·Push·Gallery Pull. |
| `longitude` / Float null | C, `exif.lng`, DTO ±180 | P·Push·Gallery Pull. |
| `location_name` / String(255) null | C, `location` 또는 `exif.locationName` | P·Push·Gallery Pull. |
| `equipment_id` / String(255) null | C, 장비 UUID가 없을 때 앱의 기존 장비명 문자열 | 서버 P 가능, 현행 앱 일반정보 diff는 이 키를 보내지 않음. Gallery에서 조인 장비/스냅샷이 없을 때 표시명 fallback. UUID 아님. |
| `equipment_ref_id` / String(36) null | C UUID, 활성 장비 검증 | P·Push·Gallery Pull. migration FK, 장비 미연결(null) 허용. |
| `equipment_name_snapshot` / String(200) null | C/P 스키마에 있으나 링크가 있으면 서버 관리. 생성 때 현재 장비명 사용 | 앱은 직접 Push하지 않음. Gallery Pull. 연결 변경/해제 정책에 따라 서버가 보존/갱신; 연결된 상태에서 독립 주입은 422. |
| `integration_seconds` / Integer null | C, strict 정수 초 ≥0. 앱 canonical 값 또는 표시 문자열 변환 | P·Push·Gallery Pull. 개별 노출시간 또는 스택 수와 다른 값. |
| `address` / String(500) null | C, `exif.address` | P·Push·Gallery Pull. 클라이언트는 서버 키 누락과 null을 구분하고 로컬 주소 호환 fallback도 둔다. |
| `memo` / Text null | C, 로컬 메모 기본 `''` | P·Push·Gallery Pull. 서버 null/앱 표시 기본 빈 문자열 차이. |
| `favorite` / Boolean NOT NULL | C, 기본 false | P·Push·Gallery Pull. 자산의 `CommonFile.favorite`와 별도. |
| `representative` / Boolean NOT NULL | C, 기본 false | P·Push·Gallery Pull. 활성 대표는 같은 `catalog_object_id`에 한 건; 강등에도 event/revision. |
| `plate_solve_status` / String(30) NOT NULL | C DTO 기본 `PENDING`, 신규 기록에는 enqueue한 job 상태가 설정됨 | P DTO에는 있지만 앱 일반정보 Push는 안 함. Worker가 상태/기록 revision/UPDATE를 갱신; Gallery/Record 상세는 job 우선. 사용자 촬영 설정과 분리. |
| `created_at` / timezone DateTime NOT NULL | DB `now()` | 요청 없음. Record 응답; Gallery 앱 투영 `createdAt`은 로컬 값 또는 촬영시각 fallback이라 서버 생성 시각을 복원하지 않는다. |
| `updated_at` / timezone DateTime NOT NULL | DB `now()` | 수정 timestamp 및 ORM onupdate, Record 응답; Gallery에 별도 키 없음. |
| `deleted_at` / timezone DateTime null | 신규 null | DELETE에서 설정, 응답에 포함. 활성 GET/List/Gallery 제외, 피드 `tombstone`. |
| `revision` / Integer NOT NULL | 기본 1, 응답 | PATCH 조건, event/Record/Gallery 응답, 앱 Outbox 및 cache 버전 비교. |

비컬럼: C의 `upload_job_id`는 pending Astro upload hold 소비용 UUID, 상세의 `plate_solve_job_id`(opaque 문자열)와 `plate_solve_result`는 `astro_plate_solve_jobs` 조회 결과다. `AstroPlateSolveJob`은 numeric CommonFile 기준 UNIQUE이며 RA/Dec·rotation/pixel scale/시야·parity·WCS를 저장한다. 기록의 촬영 설정, 로컬 EXIF RA/Dec, 공유 WCS는 서로 다른 데이터다(`models/plate_solve_job.py`, `services/plate_solve_read_service.py::PlateSolveReadService`).

### 5.2 앱 로컬 기록과 파일 메타데이터 — 실제 차이

근거: `lib/data/models/shooting_record.dart::ShootingRecord.toMap/fromMap`, `lib/data/database/app_database.dart`의 `shooting_records`, `lib/data/models/exif_info.dart::ExifInfo.toJson/fromJson`, `lib/data/datasources/shooting_record_local_datasource.dart::ShootingRecordLocalDataSource`, `lib/services/photo_registration_service.dart::buildSaveData`, `lib/features/photo_first/models/registration_session.dart::_seedFromExif`, `lib/features/gallery/view/gallery_detail_screen.dart::_save`. 아래 `EXIF JSON`은 원본 파일 자체가 아니라 **기록 SQLite `shooting_records.exif_json`의 앱 확정값**이다. 초점거리/ISO/F값처럼 서버에 유사 컬럼이 있어도 사용자 확정 기록값이 공유됨을 의미하지 않는다.

| 실제 앱 필드 / 타입·저장 | 생성 / 수정 경로 | 현재 공유 여부 및 확장 판단 |
|---|---|---|
| `id` String → `id TEXT`; `celestialObjectId` String → `celestial_object_id TEXT`; `capturedAt` DateTime → `captured_at TEXT` | `PhotoSaveData.toRecord`, Gallery 편집/target 변경 | 로컬 ID 자체 미전송; 대상/시각은 §5.1 매핑으로 공유. |
| `memo` String, `location` String?, `isFavorite`/`isRepresentative` bool → `memo/location TEXT`, `is_favorite/is_representative INTEGER` | 등록, Gallery 편집·액션 | §5.1 매핑으로 공유. SQLite bool 0/1. |
| `photoUri` String?, `originalFilename` String? → `photo_uri/original_filename TEXT` | 사진 저장, `PhotoSaveData.toRecord` | 경로는 로컬 전용, 공유 금지 권장. 이름은 파일 업로드 → `CommonFile.original_name` → Gallery `filename`으로 제공(Record 필드 아님). |
| `createdAt` DateTime → `created_at TEXT` | 등록 시 앱 시각, 원격 projection은 fallback 사용 | 별도의 서버 생성시각이 존재하나 앱 생성시각은 Push되지 않음. |
| `exif.date`, `equipment`, `equipmentId`, `equipmentNameSnapshot`, `equipmentIsActive`, `equipmentDeleted` (문자열/nullable bool), `lat/lng` double?, `locationName/address` String?, `addressIsCanonical` bool, `integrationSeconds` int? | 추출 + 등록 확정, 상세 일반정보 편집, 원격 합성 | 시각·장비 ID/이름 정책·좌표·주소·위치·적분은 §5.1 필드로 공유. 활성/삭제는 Gallery 조인 결과; `addressIsCanonical`은 로컬 출처 플래그이지 서버 필드가 아님. `exif.date` 원래 문자열과 사용자 확정 시각을 동일시하지 말 것. |
| `exif.focal`, `exif.fstop`, `exif.iso` / String | EXIF 추출 → 등록에서 수정·확정, 상세 `_save`는 기존 값 복사 | **Record Push/Pull 없음.** `CommonFileMetadata.focal_length`/`f_number` String, `.iso` Integer는 파일 EXIF 추출값으로 별도. 새 기기에서 사용자 확정값을 복원하려면 기록 확장 필요. |
| `exif.stackNum` / int? | 추출(예: MakerNote/파일명) 또는 등록 확정; 상세에서 유지 | 기록 DTO/DB·Push/Pull 없음. 새 기록 확장 대상. |
| `exif.singleExpSec` / String? | 추출·등록 확정, 상세에서 유지; `SeestarMetadata.expSec`의 파서 내부 타입은 double? | 기록 DTO/DB·Push/Pull 없음. 원본 `CommonFileMetadata.exposure_time` String은 EXIF 태그이며 확정 개별값을 대체하지 못함. 새 DTO 단위는 초, 소수 및 기존 표시 문자열 처리 필요. |
| `exif.exposure` / String | 통합 표시 문자열, 등록/상세 적분 입력 및 포맷 | 정수 `integration_seconds`만 공유. 문자열·원본 정밀도 그대로는 공유되지 않는다. 적분 중복 필드보다 단위/포맷 정책을 먼저 확정. |
| `exif.filter` / String? | 메타데이터/Seestar 파일명 추출 또는 `ConfirmedMetadata.filter` 입력; 상세 편집은 기존 값 복사 | **로컬 자유 문자열 한 개**. 기록 필터 ID, 다중 선택, 스펙 스냅샷 없음. 등록 및 일반정보 PATCH 어디에도 전송하지 않는다. |
| `exif.targetName` / String? | 추출/사용자 표시명 보정, `buildSaveData` | `catalog_object_id`와 표시 문자열은 별개. 초기 업로드의 `target_display_name` 힌트는 가능하지만 Record DTO에는 없고 Gallery projection은 이름을 카탈로그/ID/파일명으로 합성한다. 임의 라벨을 모든 기기에 유지해야 한다면 별도 명시. |
| `exif.filename/originalFilename/size/resolution` / String 또는 String?, `imageWidth/imageHeight` / int? | 파일 추출, `ExifInfo.placeholder`/projection | `common_files` 이름·크기·크기 픽셀 및 `common_file_metadata` 추출값은 파일 사실; Gallery는 파일명/mime 등을 제공하지만 상세의 모든 `ExifInfo` 표시값을 복원하지 않는다. 파일 사실을 Record로 복제할지보다 필요한 read projection을 정의. |
| `exif.ownerNameJson`, `exif.makerNoteJson`, `metadataJson` / String? | 파서/원본 태그; `buildSaveData`가 `makerNoteJson ?? ownerNameJson`을 `metadata_json`에 보관 | Record 동기화 없음. 원본 vendor blob과 임시 `PhotoMetadata.exifRaw/filenameRaw`·출처 값은 선택된 촬영 필드와 구분. 필요·개인정보·크기 확인 전 원문 업로드하지 않는다. |
| `exif.ra/dec` / double? | EXIF/XMP 추출, 상세 편집은 유지 | 확정 기록 DTO 없음. 파일 모델의 `astro_ra/astro_dec` 존재만으로 해당 앱 값을 수집·전송한다고 볼 수 없음. 공유 WCS 중심좌표와도 다름. |
| `plateSolve` / PlateSolveResult? → `plate_solve_json TEXT`; `detectMethod` / enum? → `detect_method TEXT`; `analysisStatus` / enum → `analysis_status TEXT` | 등록/로컬 분석; 기본 `COMPLETED`, 앱 projection에서 job 상태 변환 | NAS WCS/상태의 별도 읽기 가능, 로컬 결과 전체·대상 식별 방법·로컬 진행 상태 자체의 Push는 없음. 계산/표시 상태는 별도 정책. |
| `backendRecordId`, `backendRevision`, `backendFileId`, `commonFileId`, `plateSolveQueueStatus`, `plateSolveJobId`, `thumbnailUrl`, `previewUrl`, `originalUrl`, `syncState`, `remoteTargetName` / nullable 투영 필드 | `GalleryObservationProjection.toShootingRecord` 및 원격 캐시/Outbox 매핑 | `ShootingRecord.toMap`에 쓰지 않는 transient 필드. 서버 ID/revision·asset/URL·job을 합성하고 `syncState`·target 명칭 일부는 로컬 파생. 원격 전용은 `remote:<record_id>`. |

`PhotoObject`는 별도 **로컬** `photo_objects`의 WCS 기반 포함 천체 투영(id, photoId, catalogId/type, displayName, ra/dec, angularDistance/confidence, primary/visible, pixelX/Y, createdAt)이다(`lib/data/models/photo_object.dart`, `PhotoObjectLocalDataSource`, `AppDatabase` DDL). 이 백엔드에 대응 PhotoObject aggregate/API나 `celestial_objects` 모델·migration은 확인되지 않았다. Gain·온도·binning·복수 노출 설정을 저장하는 현재 `ShootingRecord`/`ExifInfo` 필드 역시 확인되지 않았다. `gain_capability`는 장비 사양이지 촬영 gain 값이 아니다. Vendor 파싱 임시 모델 `SeestarMetadata`의 `eqmode/imgType/isWide/headerDate/bayerPat/isSolved`는 종류가 다른 원본/파생 데이터이며 자동 공유 대상이라고 가정하지 않는다.

## 6. 촬영 당시 필터 스냅샷 설계 제안

**현재 관계:** 장비를 참조할 수 있지만 기록이 필터를 참조하지 않는다. `ExifInfo.filter` 문자열에서 장비 필터나 공용 제품을 이름으로 자동 매칭하는 근거가 없다.

- 관측 레코드 소유 `capture_metadata`(가칭, 버전 있는 DTO/JSONB)의 `filters` 배열에 촬영 당시 순서와 값 불변 스냅샷을 넣는 것을 권장한다. 예: `source` 분기 `external`, `equipment`, `legacy_label`(가칭). 외장에는 공용 ID와 제조사/제품명/유형/통과대역; 장비 전용은 **촬영 당시 장비 UUID + 문자열 필터 ID**와 당시 이름/유형, 사양이 실제 확정된 경우에만 사양; 레거시 입력은 표시명만 보존. 당시 필터 사양의 누락은 null/미제공으로 유지하며 추정해서 채우지 않는다.
- 신규 선택은 서버가 활성 master/장비 전용 정의로 검증하고 snapshot을 조립한다. 오프라인 등록 시 선택 이후 편집/삭제가 있을 수 있으므로 선택 시 본 master revision 또는 snapshot token을 outbox에 같이 고정하고, revision mismatch는 조용히 현재 값으로 교체하지 않는다. 실패 후 사용자 재선택 또는 명시적인 역사적/자유 문자열 입력을 구분하는 정책이 필요하다.
- 필터 master와 snapshot 사이에 삭제 cascade 금지. 읽기는 master가 아닌 스냅샷에서 하고 ID는 provenance/탐색용이다. 같은 기록을 메모·시각만 수정하거나 다른 장비로 정정해도 미제공 snapshot을 재검증·재생성·삭제하지 않는다. 필터 자체를 명시적으로 정정하는 경우에만 기록의 revision과 이벤트를 증가시킨다.
- 복수 필터는 일단 **정렬된 배열**을 지원한다. 필터별 적분·스택 집계를 원하면 필터 배열만으로는 부족하므로 향후 `exposure_groups` 등의 별도 모델을 결정해야 한다. 프레임/밴드 관계는 현재 자료에서 확인되지 않는다. `off`(선택한 무필터), `[]`(명시적으로 필터를 제거/없음), null/미제공(미상/구버전) 의미를 고정한다.

## 7. 전체 촬영 메타데이터 동기화 구조

### 확인: 파일 처리, Push와 Pull의 경계

**파일 처리:** `TcBackendUploadService.startUpload`는 Astro 서비스명/파일/client 식별자 및 저장 규칙용 `observation_date`, `canonical_target_id`, `target_display_name`을 보내는 흐름이다. 서버 `upload_file`은 `incoming`과 `WAITING` Job을 만들고, `app/common/services/upload_metadata.py::encode_upload_metadata/decode_upload_metadata`는 이 세 키만 `processing_log` marker로 넘긴다. `client_file_id`는 서비스 단위 업로드 재전송 식별자이고 SHA는 바이트 정체성이다. Job 상태는 `WAITING/PROCESSING/FAILED/COMPLETED`, 상태 응답의 `backend_file_id`(SHA)와 `common_file_id`(PK)를 구분한다. 모바일 MemoryKeeper 전용 SHA 사전 차단은 Astro의 기록 생성 정책이 아니다.

`worker/background_worker.py::process_upload_job` 및 `worker/plugins/plugin_manager.py::PluginManager.run`에서 새 파일의 upload 플러그인은 Hash(10) → Preview(20) → Storage(30) → Metadata(40) → EXIF(50) → GPS(60); 기존 파일 재사용 분기는 조기 종료할 수 있고 Vision은 별도 처리 경로가 있다. `StoragePlugin`/`HashPlugin`/`UploadJobRepository`가 Astro 파일 게시·Job claim·pending record hold를 관리한다. `ExifReader.read/_read_basic_fields`와 `ExifPlugin.run`, `MetadataPlugin.run`, `MetadataRepository.upsert_fields`는 파일별 사실을 `common_file_metadata`에 저장한다. `common_files.id`/`common_files.file_id`(SHA), `common_file_services`의 공통 파일 링크는 사진 자산 계층이며 동일 파일을 참조하는 여러 기록이 서로 다른 확정 설정을 가질 수 있다. 신규 촬영 설정을 upload marker, EXIF 원본, 공통 metadata의 임의 컬럼에 넣지 않는다.

**Record Push:** `PhotoRegistrationService.registerPhotoRecord`가 로컬 기록 저장 후 `SyncOutboxItem`을 생성하며 작업 UUID, `local_record_id`, `client_file_id`, `client_record_id`는 용도가 다르다. `sync_outbox`에는 업로드+기록/`RECORD_PATCH`/`RECORD_DELETE`와 `payload_json`, `upload_job_id`, 서버 파일·기록 ID, 상태/재시도 정보가 들어간다(`lib/data/models/sync_outbox_item.dart`, `AppDatabase`, `SyncOutboxRepositoryImpl`). `TcBackendSyncCoordinator._processUpload`는 저장된 Job ID로 재개하고 `common_file_id`를 확보하여 기록 POST를 한다. **현재 실제 POST는 durable payload 전체를 직렬화하지 않고 `localRecordId`로 다시 읽은 `ShootingRecord`를 `TcBackendUploadService.observationRecordPayload`에서 매핑**한다. Outbox가 없는 등록에서는 `PhotoRegistrationService`의 서비스 직접 호출도 확인된다. 따라서 outbox에 새 키만 추가해도 전송되지 않는다. PATCH는 `GalleryShootingRecordRepositoryAdapter.update/_queuePatch`가 diff를 만들고 `TcBackendRecordService.patchRecord`가 `revision`과 함께 전송한다. `_processRecordPatch`는 성공 canonical 응답을 캐시에 적용하고 뒤따르는 queued PATCH를 재기준화한다. 409는 `current_revision`을 기록하고 실패 경로로 가며, 같은 변경을 무조건 새 revision으로 재전송하는 구조는 아니다. DELETE는 로컬 projection을 낙관적으로 제거한 후 `deleteRecord`를 호출한다.

**Change Feed / Pull:** `ChangeEventRepository.append/list_after` + `CommonChangeEvent`는 서비스/리소스 ID, operation, revision, tombstone, 시각을 저장한다. `GET /api/common/changes`의 `cursor >= 0`, `limit 1..500`(기본 100), AstroJournal 서비스 필터; 배타적 `id > cursor`, 오름차순 `limit+1`, 마지막 ID 또는 기존 cursor, `has_more`. `common_change_events`의 PG BIGINT는 앱에서 문자열 cursor로 다룬다. `change_feed_fence.py`는 PostgreSQL에서 이벤트 ID 할당 전에 writer 공유 트랜잭션 락, reader는 독립 READ COMMITTED 트랜잭션의 try-exclusive; 경합 시 `503 CHANGE_FEED_BUSY` + `Retry-After: 1`로 cursor를 전진시키지 않는다. `ChangesService.list_changes`는 `ObservationRecord`와 `AstroGalleryVisibility`만 현재 `ACTIVE/DELETED/MISSING/UNAVAILABLE` 및 `current_revision`으로 배치 보강한다. 이벤트의 원래 revision과 현재 상태 revision을 구분해야 한다.

`lib/services/tc_backend_pull_sync_coordinator.dart::_drainExclusive/_apply/_applyVisibility`는 `TcBackendChangesService.getChanges`로 `service_name=AstroJournal`을 조회하고, 활성 변경은 `getObservationRecord`라는 이름의 메서드지만 **실제로 `RemoteGalleryDataSource.getDetail` → `/api/astro/gallery/{id}`**를 조회한다. `/records/{id}`는 numeric ID 및 Plate Solve 부족분을 채우는 제한적 fallback이고 일반 필드 전체를 합치지 않는다. `GalleryItem.fromJson/toJson` → `HybridGalleryRepository` 목록·상세 cache → `GalleryObservationProjection.toShootingRecord`로 복원한다. 촬영 스펙 누락 시 기존 로컬 `ExifInfo` 또는 빈 placeholder를 사용할 뿐, 새 기기에서 동일 촬영 정보가 생기지 않는다. 로컬↔서버 연결은 `SyncOutboxGalleryRecordLinkDataSource.localIdsByBackendRecordId`; 순수 원격은 `remote:<id>`다. Tombstone/visibility watermark와 revision으로 오래된 응답을 제외한다. 숨김/부재 신호와 권위 있는 DELETE는 구분한다. 페이지 적용 후 checkpoint 저장, 상세 실패 시 전진 금지(404는 기존 부재 처리), 다른 리소스는 coordinator로 분기한다. 재사용할 구조이며 새로운 공용 sync 엔진은 필요 없다.

### 제안: 다른 기기에서 동일하게 복원할 조건

1. **서버 canonical 저장** — 새 nullable typed `capture_metadata`에 최소 `focal_length_mm`, `f_number`, `iso`, `stack_count`, `single_exposure_seconds`, `filters`(모두 가칭), 버전 및 필요 시 명시적 출처/표시명만 넣는다. 최종 적분은 기존 `integration_seconds`가 권위값. 원본 EXIF와 장비 기본 초점거리로 사용자 설정을 덮어쓰지 않는다. 값 타입과 단위 검증, 소수 정밀도, 빈 문자열/값 미상/명시 제거 규칙을 문서화한다. 최초에는 표준 필드의 범위를 확정하고 원시 JSON 무제한 동기화는 하지 않는다.
2. **쓰기/응답 양쪽 확장** — `ObservationRecordCreate/Update/Response`와 `AstroGalleryItem/DetailItem`에 같은 canonical 형식. `ObservationRecordService`에서 authoritative 필터 resolution을 수행하고 `update_if_revision` 및 동일 트랜잭션의 event를 유지한다. Gallery List에서 가벼운 요약만 싣는다면 상세 본문 누락과 명시적 삭제를 구분하고 같은 revision 목록 갱신이 상세 cache를 지우지 않게 한다. 단순한 첫 릴리스는 크기 제한된 동일 필드를 두 경로에 넣고 payload 크기를 측정한다.
3. **클라이언트 Push** — `ShootingRecord/ExifInfo`와 `PhotoRegistrationService` 신규 모델/입력, `TcBackendUploadService.observationRecordPayload`, `TcBackendSyncCoordinator._processUpload`, `SyncOutboxRepositoryImpl` 및 `GalleryShootingRecordRepositoryAdapter.update`의 트랜잭션·직렬화 모두 확인. 최초 POST 전에 의도한 canonical 요청 스냅샷을 Outbox에 저장하고 응답 유실 후 동일 `client_record_id`와 동일 내용으로 재전송한다. 이미 생성되어 replay로 돌아온 레코드에서 값 누락을 발견하면 새 POST로 덮지 말고 GET/revision 검증 후 명시적 PATCH. 최초 POST 이후의 로컬 변경은 후속 PATCH로 분리한다. 서버 기능 확인 전 새 필드가 무시되어도 성공/동기화 완료로 표시하지 않도록, 선택적인 지원 버전 또는 canonical echo 검증을 추가한다.
4. **클라이언트 Pull** — `GalleryItem.fromJson/toJson/copyWith`, `RemoteGalleryDataSource`, `HybridGalleryRepository._applyFields/_upsertPulledItemLocked`, `GalleryObservationProjection.toShootingRecord`, Gallery 표시/editor의 새 필드 매핑을 같이 변경한다. 서버 값이 있으면 로컬 임의 복원보다 우선; 오래된 서버/목록에서 키가 없으면 기존 로컬/상세 값 유지. canonical 명시적 null/빈 배열은 삭제 의도에 맞게 적용하고 stale payload/tombstone으로 복구되지 않게 한다. 같은 revision cache가 구형 포맷이면 새 필드 hydration을 막지 않게 일회성 cache 재조회/버전 적용을 설계한다(기존 로컬 기록 전체 변환은 하지 않음).
5. **신규 독립 리소스** — 공용 필터는 `ExternalFilter` 이벤트(가칭)와 CRUD 상세 GET을 사용한다. `ChangesService`의 Gallery 상태 계산 대상에 추가하지 않는다. `TcBackendPullSyncCoordinator`는 현행 미지원 리소스를 건너뛰므로 신형 앱에 dispatch와 최초 전체 목록 bootstrap을 넣어야 한다. 기존 cursor가 이미 지나간 이벤트가 있어도 현재 활성 목록을 얻고 이후 변경을 놓치지 않는 순서를 설계한다. Equipment 연결 변경은 `Equipment` event, 촬영 스냅샷 변경은 `ObservationRecord` event만 사용. 필터 변경이 모든 기록 revision을 증가시키거나 Gallery visibility 이벤트를 만드는 구조는 피한다.

## 8. 기존 데이터 보존 및 호환성

| 기존 상태/요청 | 권장 보존 계약 |
|---|---|
| 기존 장비 `capture_capability`와 AZ/EQ 자식 | 값·필터 ID·이름·JSON 그대로. 자동 마이그레이션, 이름 매칭, 링크 생성, seed 없음. 구형 장비 PATCH의 누락 키는 유지. |
| 기존 NAS 기록과 로컬-only/Pending/V1 기록 | DB 확장 전의 기록은 새 컬럼 NULL 그대로. 자동 snapshot, 재업로드, revision bump/피드 발행 없음. 로컬 자유 문자열은 읽기/편집 때 그대로. 사용자가 신규 구조를 의도적으로 작성할 때만 교체. |
| 구형 앱의 기록 PATCH | 기존 키 의미 변경 없음. `capture_metadata` 키 누락은 유지, 새 앱의 객체/부분 갱신/해제 정책은 §11로 한정. 구형 앱이 다른 필드를 고쳐도 server-side snapshot 유지. |
| 필터 및 장비 master 삭제/해제 | 새 선택에서는 제외. 과거 기록은 복사된 값으로 읽고 master 변경과 무관. 기존 링크만 남는 경우 표현·해제 가능. ID 재사용과 물리 삭제는 제한. |
| Record DELETE, reset, 사진 공유 | 기존 tombstone 및 cleanup 유지. reset은 촬영 데이터만 대상으로 하고 공용 필터/장비 연결은 남기는 방향. 레코드 JSONB는 reset과 함께 제거됨; child 방식으로 바꾸면 별도 cascade·reset 책임을 명시. |
| 기존 사진·EXIF·공유 링크 | 수정·재생성하지 않음. MemoryKeeper/업로드/파일 metadata와 별도; 같은 SHA에 다른 기록 스냅샷 허용. |

새 기능 활성화 이전의 pending outbox는 신규 값이 없다고 실패시키면 안 된다. 구형 서버로 보내는 신규 수정은 협상/echo 없이는 저장됐다고 표시하지 않는다. 구형 앱은 새 값 자체를 표시할 수 없지만 새 값을 덮어쓰지 않는 것을 호환성 기준으로 한다.

## 9. 기존 기능 영향 및 위험 요소

- **최우선 — 읽기 투영/캐시 누락:** Write 성공/DB 값 존재와 다른 기기의 표시가 같지 않다. 응답 DTO, Gallery, Flutter cache codec, merge/copy, patch canonical echo 모두 검증해야 한다. 다른 기기의 필터 수정이 기존 WCS 결과를 지우거나, WCS 자동 상태 갱신이 촬영 snapshot을 바꾸면 안 된다. `PlateSolveQueueService._sync_observation_status`도 기록 revision/UPDATE를 증가시키므로 409가 사용자 동시 편집만 의미하지 않는다.
- **참조와 역사 혼동:** 마스터 조인으로 과거 스펙을 표시하면 삭제·이름 수정 후 과거가 변한다. ID 충돌(전용 ID의 장비 범위), stale 링크/오프라인 선택, 이름 일치 자동 매핑을 피한다. `equipment_ref_id`와 legacy `equipment_id`를 재사용해 필터를 식별하지 않는다.
- **트랜잭션/이벤트 경합:** Create/Patch의 대표사진 변경과 pending Astro hold가 snapshot 검증 실패 시 함께 rollback되어야 한다. master 변경·삭제와 링크/snapshot 생성의 경쟁, 대표사진/Plate Solve와 metadata 수정의 revision 경합은 실제 PostgreSQL에서 확인한다. 이벤트는 같은 트랜잭션에서 일반 ORM append를 써서 commit-gap fence를 보존한다. 기록 API GET과 Gallery의 가시성 차이는 기존 동작을 유지하고, 새 필터 join으로 기록 자체가 숨겨지지 않게 한다.
- **장비/관측지/MultiNight:** `EquipmentService.soft_delete`의 default-equipment 제거와 `ObservationSite` 이벤트 유지. `ObservationSiteService`, `MultiNightFramingReferenceService`와 앱 coordinator는 기존 리소스 타입/응답 변경 불필요. FK 대상 장비를 임의로 삭제하지 않는다. 홈 추천, 미리보기·원본·업로드 SHA·queue·lease·Worker는 범위 밖이다. 공용 필터 권한은 현재 공유 토큰의 모든 사용자가 쓸 수 있다는 의미이므로 별도 관리자 권한이 필요하면 계약 확정이 선행되어야 한다.
- **read/write 크기:** Record LIST는 현재 배열 전체이며 Gallery만 페이징된다. 대형 JSON/리스트와 N+1 join을 피하고 DTO 크기와 페이지 payload 예산을 고정한다. 정규화된 광학 값과 사용자 포맷의 원본을 둘 다 보존할지, `exposure_time` EXIF와 수동 값을 어떤 조건에서 fallback할지 결정한다. 현재 parse 결과를 통해 확정값을 재구성할 수 있다고 가정하지 않는다.

## 10. DB migration 계획

**확인:** `migrations/versions/`의 선언을 따라 단일 head는 `20261125_0013`(`0012` → `0013`). 그 이전 `20260909_0005` 장비·관측지, `20261012_0009` 기록 일반정보, `20261028_0011` 장비 JSONB, `20261125_0012` Astro 파일 cleanup 요청 및 `20261125_0013` reset incoming cleanup. `migrations/env.py::_configure_context`는 `public.alembic_version`과 revision별 transaction, `scripts/db_migrate.py::run_upgrade/session_advisory_lock/verify_ownership_boundary`는 분리된 운영자 실행과 lock/검증을 제공한다. 기존 `schema_sync.py::bootstrap_metadata_projection`은 migration-managed 객체를 startup DDL에서 빼며, 미관리 객체만 부트스트랩한다. 운영 DB 적용 revision은 미확인이다.

**제안:** `0013`에서 연속된 단일 그래프를 추가한다. (1) 외장필터와 대역 자식, (2) 장비 링크와 필요한 인덱스, (3) `astro_observation_records`에 nullable JSONB 추가. 번호/날짜는 구현 시 최신 head 기준으로 확정. 새 모델은 `app/common/model_registry.py`에 명시 등록하고 새 테이블은 migration ownership marker, 기록의 혼합 관리 테이블에는 **신규 컬럼만** marker로 표시한다. FK/체크를 기존 부트스트랩 projection에서 빠지는 컬럼에 추가해야 한다면 `20261012_0009`처럼 revision에서 수동 관리한다. SQLite 테스트의 JSON variant를 PostgreSQL JSONB·FK·경합 검증으로 간주하지 않는다.

기존 데이터 backfill·index sweep·seed·startup 자동 migration 없음. 기록 컬럼은 무기본값 nullable expand, 새 인덱스는 새 테이블/링크 조회에만 먼저 적용. DB 업데이트는 새 코드가 조회하기 전 별도 migration 단계. 앱/백엔드 롤백은 확장 스키마를 남기는 방식을 우선한다. 필터 행·snapshot 삭제를 유발하는 downgrade는 새 데이터가 없는 격리 검증 또는 백업·별도 승인 후만 고려한다.

## 11. API 변경 계획

아래는 **권장 계약 초안**이며 현재 등록된 API가 아니다. 모든 신규 API는 기존 보호 Router를 재사용한다.

| 범위 | 제안 | 호환/오류 |
|---|---|---|
| 공용 필터 | `GET/POST /api/astro/external-filters`, `GET/PATCH/DELETE /api/astro/external-filters/{id}`. Create UUID + 제조사/제품명/유형/`bands[]`; response에 UUID, revision, timestamps. 일반 목록은 활성만. | Equipment와 같은 active UUID replay, `expected_revision` PATCH/DELETE, 404 미존재, 422 사양 오류, 409 stale/tombstoned UUID. DELETE soft + tombstone; 필요하면 관리 응답에서 연결된 삭제 상태 조회. |
| 장비 링크 | 현행 Equipment DTO에 선택 `external_filter_ids`; 목록/상세에 동일 ID 계약, 식별자는 opaque UUID. | 미제공=보존, `[]`=해제, null=422. 기존 capture capability 형식·장비 revision 제약 유지. |
| 기록 설정 | 현행 Record C/P/응답 및 Gallery list/detail의 additive `capture_metadata` 가칭. 예: `{"version":1,"iso":800,"stack_count":36,"single_exposure_seconds":20.5,"filters":[...]}`. | PATCH 미제공=보존. 권장: 버전 있는 full-object 저장, partial UI는 마지막 canonical 값+의도한 변경으로 구성 후 기존 `revision` 검증. 기존 필터를 내포한 객체를 빠뜨려 암묵 삭제하지 않도록 편집 계약을 명확히 한다(별도 키 부분 수정이 필요하면 nested field presence를 DTO에서 검증). 명시 삭제는 null/빈 배열 정책과 UI 확인을 거쳐야 한다. 새로운 필터 검증 422 또는 stale master 409는 기존 `REVISION_CONFLICT`와 구분. |
| 변경 피드 | 기존 엔드포인트/envelope/cursor 그대로. 새 리소스 `ExternalFilter` CREATE/UPDATE/DELETE, 기록 확장은 기존 `ObservationRecord` UPDATE. | 다른 리소스와 독립; 구버전은 모르는 리소스 건너뜀. 새 앱은 bootstrap 후 새 resource 처리. records DELETE에 기존과 다른 필수 revision을 추가하지 않는다. |

서버가 신규 payload 전체를 검증하되, 과거 저장 스냅샷을 현재 활성 master에 다시 검증하여 기존 행 조회/일반 PATCH를 막지 않는다. 장비 링크 목록이나 기록 객체를 통으로 보내는 구형 코드가 없는지 호환 fixture로 확인한다.

## 12. 단계별 구현 순서와 검증 계획

| 순서 | 변경 후보/추가 계약 | Migration·의존·검증 |
|---|---|---|
| 1. 공용 외장필터 | 신규 `app/astrojournal/{models,schemas,repositories,services,routers}/external_filter*.py`, `app/main.py`, 모델 registry. CRUD, 대역, soft delete, revision/event. | 새 테이블 revision. 이름·밴드 잘못된 입력, UUID replay, 동시 PATCH/DELETE, 원본 보존, 인증/rollback. 다른 리소스 변경 없음. |
| 2. Equipment 연결 | `models/equipment.py` 또는 독립 link 모델, `equipment_repository.py`, `equipment_service.py`, `schemas/equipment.py`; 앱 `equipment_remote.dart`/로컬 sync codec는 후속. | 링크 revision. 1 의존; 두 장비 공유, 삭제 선택 제외, 명시 해제와 누락의 차이, stale 연결 경쟁, AZ/EQ와 v1 round-trip, SELECT 배치. |
| 3. 장비 전용 스펙(별도 결정) | v1 `schemas/capture_capability.py`를 그대로 두고 새 확장 DTO/모델 후보. | 사양 편집이 필요할 때만 별도 revision; 2 이후. 검증은 기존 필터 문자열 그대로/구형 앱 read-write 보존; snapshot 구축을 막는 필수 단계는 아님. |
| 4. 촬영 기록 메타데이터 | `models/observation_record.py`, `schemas/observation_record.py`, `observation_record_service.py`, `schemas/gallery.py`, `gallery_service.py`; repo는 기존 optimistic UPDATE 재사용. | nullable expand revision. 기본 숫자·단위·null·omitted, Record 및 Gallery create/patch/list/detail round-trip, 옛 기록 그대로, 같은 SHA 두 기록 독립. |
| 5. 촬영 당시 필터 snapshot | 1/2의 repo 조회와 4의 `ObservationRecordService` 검증/정규화. | 기본 JSONB 안에 포함하면 추가 revision 불필요. 공용 수정/삭제, 전용 변경, 복수 순서, 장비 교체·메모 PATCH에서도 과거값 보존. 실패 시 대표 강등/hold/event rollback. |
| 6. 앱 Push/Pull | `PhotoRegistrationService`, `TcBackendUploadService`, 양 sync coordinator, `TcBackendRecordService`, `SyncOutboxRepositoryImpl`, `GalleryItem`, `HybridGalleryRepository`, `GalleryObservationProjection`, 로컬 DTO/editor (§7). | 서버 1/2/4/5 의존, 앱 SQLite 변경 검토. 중단/응답 유실 후 재개, 새 기기 모든 canonical 필드, 요청 replay, stale 409, 503·checkpoint, 구버전 cursor 이후 초기 필터 동기화. |
| 7. 호환/출시 단위 검증 | 서버 API/DB 문서, 새 unit/PG 통합/Flutter 테스트. | read/write 혼용, 구버전 앱 PATCH 보존, old server new app, tombstone/visibility/reset, 파일 링크·Plate Solve, 관측지/MultiNight/MemoryKeeper 무회귀. 운영 전 격리 DB upgrade/downgrade·single head·startup ownership 검증. |

회귀 기준 소스: 서버 `tests/test_equipment_capture_capability.py`, `tests/test_astrojournal_master_data.py`, `tests/test_astro_gallery_general_info.py`, `tests/test_changes_current_resource_state.py`, `tests/test_sprint_b5_01.py`, `tests/test_sprint_b6_01.py`, `tests/test_astrojournal_reset.py`, `tests/test_upload_claim_ownership.py`; PG `tests/integration/postgresql/test_sync_transaction_safety.py`, `test_equipment_capture_capability_migration.py`, `test_astro_file_cleanup_request_migration.py`. 이 파일들을 회귀 대상으로 식별했으며 실행하지 않았다.

## 13. 미확인 사항 및 추가 확인 필요 항목

1. **제품/API 정책:** 외장필터 타입 열거값(장비 v1의 `off`를 공용 제품에 허용할지 포함), 제조사/제품 변형 중복 정책, 밴드 폭 정의·범위·수치 정밀도, 광대역/범위 미상 표시, 표준 명칭/장비별 표시 순서, 삭제된 연결의 관리 표시를 확정해야 한다.
2. **촬영 정보 전체의 범위:** 실제 보유 값의 단위·정밀도(특히 소수초·ISO·F값·초점거리), `targetName` 사용자 입력/원본 EXIF RA·Dec·대상 식별 방식·사진 크기까지 공유할지, 개별 노출 그룹까지 지원할지 결정 필요. 원시 MakerNote/OwnerName이나 로컬 경로가 필수라는 근거 없음. 실제 장비와 운영 데이터 표본은 확인하지 않았다.
3. **오프라인과 권한:** 삭제/수정 전 선택된 공용 필터의 snapshot을 재연결 없이 허용할 조건, 충돌 시 사용자 정정 UX, 전역 쓰기에 공유 Bearer token보다 강한 권한이 필요한지 미정. 신형 앱의 서버 기능 감지 및 초기 목록 동기화 버전도 결정 필요.
4. **운영 미확인:** NAS의 실제 DB revision, 데이터 분포·NULL/장비 JSON 형식, 운영 중인 앱 빌드, payload 크기·latency·트랜잭션 경합/EXPLAIN은 확인하지 않았다. 이 문서는 지정 커밋의 정적 근거이며 실행 결과가 아니다.
