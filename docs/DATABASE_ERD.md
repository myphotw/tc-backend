# Database ERD (v1.0.0 Freeze)

SQLAlchemy Model 기준. 물리 DB는 PostgreSQL.

## ER Diagram

The Astro Gallery read model joins `astro_observation_records.file_id` to
`common_files.id` and requires an `AstroJournal` row in `common_file_services`.
It is a query projection only and introduces no additional table.

MemoryKeeper semantic reset also introduces no table or column. It deletes the
`MemoryKeeper` edges and MemoryKeeper-owned projection rows shown below while
preserving the `common_files` node, common raw metadata/tag rows and every
AstroJournal edge/record. A single `MemoryKeeperReset` row is appended to the
existing `common_change_events` feed.

BookManager 관리 스키마 (`20261223_0027` 기준):

```mermaid
erDiagram
    bookmanager_series |o--o{ bookmanager_books : groups
    bookmanager_books ||--o{ bookmanager_book_tags : tags
    bookmanager_books ||--o{ bookmanager_reading_records : recorded_for
    bookmanager_profiles ||--o{ bookmanager_reading_records : writes
    bookmanager_books ||--o{ bookmanager_book_recommendations : recommended_as
    bookmanager_profiles ||--o{ bookmanager_book_recommendations : recommends
    bookmanager_primary_categories |o--o{ bookmanager_books : classifies
    bookmanager_original_countries |o--o{ bookmanager_books : originates
    bookmanager_kdc_classifications |o--o{ bookmanager_books : classifies
    bookmanager_kdc_classifications |o--o{ bookmanager_kdc_classifications : contains
    bookmanager_tags |o--o{ bookmanager_book_tags : catalogs
    bookmanager_books ||--o| bookmanager_book_covers : displays
```

- `bookmanager_books`: numeric PK; nullable unique `isbn`; nullable series FK
  with RESTRICT; `unowned_at` distinguishes removed and currently owned books.
- `bookmanager_book_tags`: composite PK `(book_id, tag_key)`, with original
  display name. Book-owned tags cascade only on permanent deletion.
- `bookmanager_primary_categories`, `bookmanager_tags`,
  `bookmanager_original_countries`: integer PK, unique normalized name,
  activation flag and sort order. `0024` adds nullable `primary_category_id`,
  `original_country_id`, `kdc_code` to books and `tag_id` to book tags.
  Catalog FKs use RESTRICT; the unique `(book_id, tag_id)` prevents duplicate
  catalog tag links. Legacy display strings remain in place.
- `bookmanager_kdc_classifications`: three-digit KDC code PK, official name,
  nullable parent code FK, and activation flag independent of the parent.
  Revision `0026` seeds 887 KDC 6 codes across three levels, plus 16 default
  original countries, without altering existing rows or schema.
- `bookmanager_book_covers`: UUID PK, unique book FK (RESTRICT), original SHA-256,
  plus relative paths, MIME types, byte counts and dimensions for three variants.
  `bookmanager_book_cover_cleanup` uses an independent UUID key to retain
  publication reservations and post-commit cleanup requests.
- `bookmanager_reading_records`: composite PK `(profile_id, book_id)`, both FKs
  RESTRICT. Holds `is_read`, `read_on`, `rating`, `review`, and timestamps.
  An index on `book_id` supports deletion checks; `(profile_id, read_on)`
  supports statistics and year filtering. Profile deactivation or book removal
  does not delete records.
- `bookmanager_book_recommendations`: composite PK `(profile_id, book_id)`,
  `created_at` (timezone-aware); profile FK RESTRICT, book FK CASCADE, index
  on `book_id`. Independent of reading records and preserved on profile
  deactivation or book removal. Permanent deletion still checks the existing
  reading-record restriction before the book and recommendations are deleted.

```mermaid
erDiagram
    common_files ||--o| common_file_metadata : has
    common_files ||--o{ common_file_tags : has
    common_files ||--o{ common_metadata_history : has
    common_files ||--o{ common_vision_jobs : queues
    common_files ||--o{ common_file_services : linked_to
    common_files ||--o{ astro_observation_records : observed_as
    astro_equipment ||--o{ astro_observation_records : captured_with
    common_files ||--o| astro_plate_solve_jobs : solved_by
    astro_observation_records ||--o| astro_plate_solve_jobs : queues
    astro_equipment ||--o{ astro_equipment_eyepieces : owns
    astro_equipment ||--o{ astro_equipment_exposure_capabilities : owns
    astro_equipment_exposure_capabilities ||--o{ astro_equipment_exposure_values : owns
    astro_equipment ||--o{ astro_observation_sites : default_for
    astro_observation_sites ||--o{ astro_observation_site_horizon_points : owns
    astro_observation_sites ||--o{ astro_observation_site_blocked_azimuth_ranges : owns
    astro_equipment ||--o{ astro_multi_night_framing_references : frames_with
    astro_observation_sites ||--o{ astro_multi_night_framing_references : frames_at
    common_files ||--o| memorykeeper_file_states : has_memorykeeper_state
    common_files ||--o{ mk_file_tag_suppressions : suppresses_for_memorykeeper
    mk_tags ||--o{ common_file_tags : catalogs
    mk_tags ||--o{ mk_tag_canonical_overrides : overrides

    common_files {
        int id PK
        string file_id UK
        string original_name
        string extension
        string mime_type
        bigint file_size
        int width
        int height
        text original_path
        text preview_path
        text thumb_path
        bool favorite
        string service_name
        datetime created_at
        datetime updated_at
        bool deleted
    }

    common_file_services {
        int id PK
        int file_id FK
        string service_name
        datetime created_at
        datetime updated_at
    }

    memorykeeper_file_states {
        int file_id PK_FK
        bool favorite
        text memo
        int revision
        string photo_category
        int photo_category_revision
        datetime user_capture_datetime
        string user_capture_precision
        datetime effective_capture_datetime
        date effective_capture_date GENERATED
        int effective_capture_year GENERATED
        string date_basis
        datetime created_at
        datetime updated_at
    }

    mk_tags {
        int id PK
        string tag_name UK
        string normalized_name UK
        string tag_type
        string source
        bool favorite
        int revision
        bool deleted
        datetime created_at
        datetime updated_at
    }

    mk_tag_canonical_overrides {
        int id PK
        string canonical_key UK
        int memorykeeper_tag_id FK
        bool suppressed
        int revision
        datetime created_at
        datetime updated_at
    }

    mk_file_tag_suppressions {
        int id PK
        int file_id FK
        string canonical_key
        int revision
        bool deleted
        datetime created_at
        datetime updated_at
    }

    astro_observation_records {
        uuid id PK
        int file_id FK
        string service_name
        uuid client_record_id
        string catalog_object_id
        datetime captured_at
        float latitude
        float longitude
        string location_name
        string equipment_id
        uuid equipment_ref_id FK
        string equipment_name_snapshot
        int integration_seconds
        string address
        text memo
        bool favorite
        bool representative
        string plate_solve_status
        datetime created_at
        datetime updated_at
        datetime deleted_at
        int revision
    }

    astro_plate_solve_jobs {
        uuid id PK
        int common_file_id UK_FK
        uuid observation_record_id FK
        string status
        int attempts
        int provider_submission_id
        int provider_job_id
        string worker_id
        datetime lease_expires_at
        float ra
        float dec
        float rotation
        float pixel_scale
        float field_width
        float field_height
        float parity
        text last_error
        datetime created_at
        datetime started_at
        datetime completed_at
        datetime updated_at
    }

    astro_equipment {
        uuid id PK
        string name
        string kind
        string purpose
        bool is_active
        float focal_length_mm
        float aperture_mm
        float fov_width_degrees
        float fov_height_degrees
        jsonb capture_capability
        int sort_order
        int revision
        datetime created_at
        datetime updated_at
        datetime deleted_at
    }

    astro_equipment_eyepieces {
        uuid id PK
        uuid equipment_id FK
        string name
        float focal_length_mm
        float afov_degrees
        int sort_order
    }

    astro_equipment_exposure_capabilities {
        int id PK
        uuid equipment_id FK
        string tracking_mode
        string capability_type
        numeric min_seconds
        numeric max_seconds
        numeric step_seconds
    }

    astro_equipment_exposure_values {
        int id PK
        int capability_id FK
        numeric value_seconds
        int sort_order
    }

    astro_observation_sites {
        uuid id PK
        string name
        float latitude
        float longitude
        string address
        int bortle
        float sqm
        string brightness_grade
        bool is_favorite
        string tracking_mode
        uuid default_equipment_id FK
        float default_min_altitude
        float default_max_altitude
        string preferred_start
        string preferred_end
        text memo
        int revision
        datetime created_at
        datetime updated_at
        datetime deleted_at
    }

    astro_observation_site_horizon_points {
        uuid id PK
        uuid observation_site_id FK
        float azimuth
        float min_altitude
        float max_altitude
        int sort_order
        string source
    }

    astro_observation_site_blocked_azimuth_ranges {
        uuid id PK
        uuid observation_site_id FK
        float start_azimuth
        float end_azimuth
        string reason
        string source
    }

    astro_multi_night_framing_references {
        uuid id PK
        string catalog_object_id
        datetime reference_captured_at
        uuid site_id FK
        uuid equipment_id FK
        float reference_hour_angle_deg
        float reference_parallactic_angle_deg
        string reference_branch
        int revision
        datetime created_at
        datetime updated_at
        datetime deleted_at
    }

    common_change_events {
        bigint id PK
        string service_name
        string resource_type
        string resource_id
        string operation
        int revision
        bool tombstone
        datetime changed_at
    }

    common_file_metadata {
        int id PK
        int file_id UK_FK
        string camera_make
        string camera_model
        string lens
        datetime datetime_original
        float gps_lat
        float gps_lon
        float gps_alt
        string country
        string city
        string place_name
        string reserved
        bool locked
    }

    common_file_tags {
        int id PK
        int file_id FK
        int memorykeeper_tag_id FK
        string tag
        enum tag_type
        enum source
        float confidence
        bool deleted
    }

    common_upload_jobs {
        int id PK
        string job_id UK
        string source_type "UPLOAD or UPLOAD_MOBILE"
        string status
        text incoming_path
        string file_id
        int retry_count
        text processing_log
    }

    common_vision_jobs {
        int id PK
        int file_id FK
        int priority
        enum status
        int retry_count
        enum vision_provider
        bool deleted
    }

    common_api_usage {
        int id PK
        enum provider
        string api_name
        int year
        int month
        int used_unit
        int limit_unit
        int remaining_unit
    }

    common_geocode_cache {
        int id PK
        float latitude
        float longitude
        string country
        string city
        string place_name
    }

    common_metadata_history {
        int id PK
        int file_id FK
        string field_name
        text old_value
        text new_value
        string source
        int priority
    }

    common_worker_status {
        string worker_name PK
        string status
        datetime last_started
        datetime last_heartbeat
        int processed_count
        int failed_count
        string current_job_id
        string version
    }
```

## Table Details

### common_files
| Column | Constraints |
|--------|-------------|
| id | PK, index |
| file_id | UNIQUE, NOT NULL, index (SHA256) |
| favorite | NOT NULL, default false, index |
| service_name | NOT NULL, default MemoryKeeper, index |
| deleted | NOT NULL, default false |

### common_file_metadata
| Column | Constraints |
|--------|-------------|
| id | PK |
| file_id | FK → common_files.id, UNIQUE |
| datetime_original / gps_* / location / camera / astro_* | nullable |
| locked | NOT NULL default false |

### memorykeeper_file_states
| Column | Constraints / meaning |
|--------|-----------------------|
| file_id | PK, FK → common_files.id |
| favorite / memo | MemoryKeeper-only user state |
| revision | optimistic revision; exposed as `date_revision` by capture-date contracts |
| photo_category | `NORMAL` or `DAILY`; NOT NULL default `NORMAL`, CHECK constrained |
| photo_category_revision | independent category optimistic revision; NOT NULL default 0 |
| user_capture_datetime | nullable naive wall-clock user override |
| user_capture_precision | nullable; `DATE` marks a date-only override |
| effective_capture_datetime | nullable precedence projection: USER → EXIF → IMPORTED → CREATED |
| effective_capture_date / effective_capture_year | PostgreSQL GENERATED STORED projections |
| date_basis | `USER`, `EXIF`, `IMPORTED`, `CREATED`, or null |

Cleanup groups are query projections over this table, `common_files`,
`common_file_services`, `common_file_metadata`, and `memorykeeper_places`.
They do not add a group table. Capture-date override history is appended to
`common_metadata_history`; sync notification is appended to
`common_change_events` as `MemoryKeeperCaptureDate`.

Photo-category mutations append `memorykeeper_photo_category` history and a
`MemoryKeeperPhotoCategory` change event. DAILY is orthogonal to capture-date
state: it removes the effective registered Place projection and is excluded
from Place cleanup/pending/hierarchy, but raw GPS/address metadata and
capture-date cleanup eligibility remain unchanged.

### common_file_tags
| Column | Constraints |
|--------|-------------|
| id | PK |
| file_id | FK → common_files.id, index |
| memorykeeper_tag_id | nullable FK 모델 → mk_tags.id, index; 운영 실제 constraint는 별도 검증 필요 |
| tag | NOT NULL, index |
| tag_type | Enum AI/ASTRO/USER/SYSTEM |
| source | Enum AI/USER |
| deleted | NOT NULL, index |

### mk_tag_canonical_overrides
| Column | Constraints |
|--------|-------------|
| id | PK |
| canonical_key | UNIQUE, stable curated AI identity |
| memorykeeper_tag_id | nullable FK → mk_tags.id, index |
| suppressed | NOT NULL default false, index |
| revision | NOT NULL default 1 |

`canonical_key → memorykeeper_tag_id`는 AI tag rename/merge의 USER override이고,
`memorykeeper_tag_id=NULL, suppressed=true`는 raw Vision row를 보존한 suppression이다.

### mk_file_tag_suppressions
| Column | Constraints |
|--------|-------------|
| id | PK |
| file_id | FK → common_files.id, index |
| canonical_key | stable curated semantic identity, index |
| revision | NOT NULL default 1 |
| deleted | NOT NULL default false, index; true는 restore/file-delete tombstone |

`UNIQUE(file_id, canonical_key)`는 같은 파일/semantic identity의 중복 suppression을
막는다. 이 테이블은 MemoryKeeper read projection에만 적용된다. 전역 정책인
`mk_tag_canonical_overrides.suppressed`와 독립적이고 raw `common_file_tags` AI row를
수정하지 않는다. 신규 테이블이므로 schema sync의 `create_all`에서 생성되며 기존
데이터 backfill은 필요 없다.

### common_upload_jobs
| Column | Constraints |
|--------|-------------|
| id | PK |
| job_id | UNIQUE UUID |
| status | index (WAITING/PROCESSING/COMPLETED/FAILED) |
| file_id | nullable SHA256 string, index |

### common_vision_jobs
| Column | Constraints |
|--------|-------------|
| id | PK |
| file_id | FK → common_files.id, index |
| priority | index |
| status | Enum WAITING/PROCESSING/COMPLETED/FAILED/SKIPPED |
| vision_provider | Enum GOOGLE/AZURE/AWS/LOCAL |

### common_api_usage
| Column | Constraints |
|--------|-------------|
| id | PK |
| provider+api_name+year+month | UNIQUE |
| used_unit / limit_unit / remaining_unit | NOT NULL |

### common_geocode_cache
| Column | Constraints |
|--------|-------------|
| id | PK |
| latitude+longitude | UNIQUE |
| latitude / longitude | index |

### common_metadata_history
| Column | Constraints |
|--------|-------------|
| id | PK |
| file_id | FK → common_files.id, index |
| field_name | index |

### common_worker_status
| Column | Constraints |
|--------|-------------|
| worker_name | PK |
| status | index |
| last_heartbeat | index |
| version | nullable (Worker VERSION) |

## MemoryKeeper Reset Boundary

Reset delete/clear order follows existing FK direction:

1. Block active MemoryKeeper upload and MemoryKeeper-only PROCESSING Vision jobs.
2. Disable non-completed MemoryKeeper-only Vision jobs; preserve completed/shared jobs.
3. Clear only `common_file_metadata.memorykeeper_place_*` projection columns.
4. Delete `mk_file_tag_suppressions` and `mk_tag_canonical_overrides`.
5. Delete MemoryKeeper USER `common_file_tags`, legacy `mk_photo_tags`, then `mk_tags`.
6. Delete `memorykeeper_file_states` and `memorykeeper_places`.
7. Delete MemoryKeeper upload idempotency history and `common_file_services` links.
8. Append one `MemoryKeeperReset` event and commit.

The transaction never updates `common_files.deleted`, never deletes
`common_file_metadata`, raw AI `common_file_tags`, `common_vision_jobs` COMPLETED
results, `astro_observation_records`, or AstroJournal/other service links. No
filesystem path is resolved or removed by Reset.

## AstroJournal Reset Boundary

AstroJournal Reset bulk-deletes `astro_observation_records`, removes only
AstroJournal `common_file_services` links, and deletes AstroJournal
`common_upload_jobs`. For files without another service link, the existing
physical cleanup policy removes original/preview/thumb, deletes dead common
metadata/tags, soft-deletes Vision jobs, and retains `common_files` as a
restorable tombstone. Shared FileAssets and all MemoryKeeper-owned rows remain.
One append-only `AstroJournalReset` event invalidates the client projection. No
additional table or migration is introduced.
