# Worker Guide (v1.0.0 Freeze)

## Cooperative shutdown (NAS)

The three worker entry points handle SIGTERM/SIGINT with `WorkerShutdown`.
The handler only sets a flag; it never acquires Event locks, logs, accesses
storage or calls the DB. Cooperative Event waits check signals at most every
100ms, including on Windows Python where a long lock wait can defer handlers.
No further claim is started after a
shutdown checkpoint. A claim already in progress is allowed to return safely.
Handlers are installed before initialization and restored on exit.

- Upload/Vision finish the claimed pipeline, its existing success/failure or
  quota-WAITING commits, close sessions, and explicitly mark the monitor STOPPED.
  Shutdown never interrupts file writes, tag-event publication or completion.
- Plate Solve returns unfinished polling work using `requeue_transient()`:
  WAITING, cleared started/completed timestamps, owner and lease, retained
  provider IDs and attempts, and `last_error="Worker shutdown requested"`.
  No failure counter is incremented. Claim-time attempts retain existing
  semantics when there are no saved provider IDs.
- A submitted request is not cancelled: submit and provider-ID persistence
  finish before honoring shutdown. Submission lookups also save a discovered
  job ID before yielding. Completed results (including an in-flight WCS fetch
  and the completion commit) are finalized rather than discarded.
- Restart polls saved provider work without another login/upload. Only the
  existing explicit-provider-404 replacement policy permits a replacement.
- Explicit monitor stop unregisters atexit and is idempotent. If the status DB
  is unavailable, failure is logged without masking shutdown; heartbeat expiry
  is the OFFLINE fallback, not proof that STOPPED was persisted.

`docker-compose.nas.yml` uses configurable stop budgets:

| Service | Variable | Default | Budget rationale |
|---------|----------|---------|------------------|
| backend | BACKEND_STOP_GRACE_PERIOD | 90s | Native Uvicorn graceful timeout 60s plus exit margin |
| upload-worker | UPLOAD_STOP_GRACE_PERIOD | 5m | ffprobe 15s, ffmpeg thumbnail 30s, HTTP 30s x 3 retries per request, local pipeline/DB margin |
| vision-worker | VISION_STOP_GRACE_PERIOD | 12m | Existing Google Vision SDK default RPC timeout/retry deadline 600s plus pipeline/DB margin |
| plate-solve-worker | PLATE_SOLVE_STOP_GRACE_PERIOD | 5m | Current login/upload budget about 180s at default HTTP settings, ID commit/return margin; no need to wait the 1800s polling deadline |

These are operational budgets, not hard upper bounds: slow storage, SDK retries,
custom API timeouts and DB lock waits can exceed them. Reassess against actual
NAS per-job durations before stopping busy workers. Do not shorten with `stop -t`.
SIGKILL cannot run cleanup: Upload uses its existing stale recovery, Vision its
existing six-hour stale threshold/live-worker guard, and Plate Solve its existing
lease expiry. Previously committed plugin/file side effects are not undone.
Provider success followed by response loss, a DB failure before ID persistence,
or SIGKILL in that gap still cannot guarantee exactly-once external submission;
this change adds no provider idempotency protocol or schema migration.

Deployment: block requests and new maintenance writers, signal all worker
replicas, wait for exit/DB transaction release, then stop the API and switch all
event publishers/readers together. Use project `tc-backend` and compose file
`docker-compose.nas.yml`; do not stop PostgreSQL or use an unqualified stack down.
Old running images do not acquire graceful shutdown by updating the checkout:
the first rollout still needs a separately verified old-worker drain procedure.
No forced queue edits, cursor reset, provider cancellation or quota reset is part
of this procedure. Inspect job/provider IDs and startup recovery before resuming.

## UploadWorker

Entry: `python -m worker.background_worker`

```
UploadJob WAITING
  → Hash(10)
  → Preview(20)
  → Storage(30)  # StorageRuleEngine + move
  → Metadata(40)
  → Exif(50)
  → Gps(60)
  → Vision Queue enqueue (common_vision_jobs)
  → COMPLETED
```

Monitor:
- start → `RUNNING`
- heartbeat 30초
- success/fail 카운트
- stop → `STOPPED`
- heartbeat 60초 초과 → Dashboard `OFFLINE`

PostgreSQL Upload Job lease는 Dashboard heartbeat와 별개다. 활성 선점의
`job_id` / generation으로만 갱신하며, 백그라운드 갱신은 잠긴 Job을 건너뛴다.
처리 트랜잭션은 Job row 잠금을 해제하기 전에 같은 트랜잭션에서 lease를 갱신한다.
플러그인 경계에는 별도 Job UPDATE가 없다.

- 시작 시와 Worker 루프의 `UPLOAD_STALE_RECOVERY_INTERVAL`(기본 30초)마다
  `UPLOAD_JOB_STALE_SECONDS`(기본 300초)가 지난 선점을 회수한다.
- 갱신 간격은 최대 10초이며 stale 기준과 무진행 허용 시간 각각의 1/3을 넘지 않는다.
- `UPLOAD_JOB_NO_PROGRESS_TIMEOUT_SECONDS`(기본 1800초) 동안 media probe 완료 또는
  플러그인 경계가 없으면 갱신을 중단한다. 정상 단일 단계가 이보다 오래 걸리는
  환경은 이 값을 별도로 설정해야 한다. 종료된 프로세스는 갱신하지 않으며,
  열린 DB 트랜잭션이 계속 잠금을 보유하면 회수는 잠금 해제까지 보류된다.

AstroJournal 업로드는 incoming을 완료 커밋까지 보존한다. 원본을 최종 경로와
같은 디렉터리의 `.astro-upload.tmp` 작업 파일에 복사하고, 크기와 SHA-256을
검증한 뒤 현재 claim에서만 최종 경로로 교체한다. 같은 경로의 다음 시도는
남은 작업 파일을 버리고, 완전한 최종 원본이 있으면 다시 복사하지 않는다.
CommonFile·AstroJournal 링크·Job 보호가 이미 커밋된 선점은 재저장하지 않고
메타데이터와 Vision Queue부터 이어간다.

강제 종료 후 재시도되지 않은 작업 파일, 완료 커밋 후 정리되지 않은 incoming은
자동 삭제 대상이 아니다. 조사 시 먼저 해당 UploadJob 상태와 최종 원본을 확인한다.
기존 버전에서 이미 incoming을 잃은 업로드는 이 절차로 자동 복구되지 않는다.

AstroJournal Reset은 DB 변경과 원본/파생 이미지 및 incoming 정리 요청을 먼저
커밋한다. 응답의 삭제 개수는 요청 중 실제 삭제한 파일 수이며, 남은 정리 요청
개수는 `pending_file_cleanup_count`와 `pending_incoming_cleanup_count`로 구분한다.
Plate Solve Worker가 미완료 요청을 재시도하므로 Reset을 다시 호출할 필요는 없다.

Version: `settings.VERSION` (`1.0.0`)

## VisionWorker

Entry: `python -m worker.vision_worker`

```
common_vision_jobs WAITING
  → priority DESC, requested_at DESC
  → ApiUsageRepository.can_use(VISION)  # advisory pre-check
      초과: WAITING 유지 + 30분 재시도 (종료하지 않음)
  → PROCESSING
  → VisionPlugin → provider 호출 직전 reserve_usage(VISION)
      예약 실패/동시 경합: WAITING 복귀, retry_count 유지
  → COMPLETED / FAILED (+ retry_count)
```

Vision 유효 월 상한은 최대 900 unit이다. Google 무료 1000 unit 중 100 unit을
보호 버퍼로 남기며 설정값이 더 작으면 그 값을 사용한다. 사용량은
MemoryKeeper/AstroJournal 공통이고 UTC 월 변경 시 자동으로 새 월 행을 사용한다.
현재 `LABEL_DETECTION` 한 번을 1 unit으로 예약한다.

실패 로그: `VISION_FAILED`  
성공 로그: `VISION_COMPLETE`

## Vision Queue

| Field | Notes |
|-------|-------|
| file_id | FK common_files.id |
| priority | PriorityCalculator |
| status | WAITING/PROCESSING/COMPLETED/FAILED/SKIPPED |
| vision_provider | default GOOGLE |

Upload API는 Queue를 만들지 않는다. UploadWorker가 Metadata/EXIF/GPS 후 enqueue.

## PlateSolveWorker

Entry: `python -m worker.plate_solve_worker`

```
ObservationRecord CREATE
  → astro_plate_solve_jobs WAITING (common_file_id UNIQUE)
  → short claim transaction + lease
  → PROCESSING
  → Astrometry submit/poll (no DB transaction)
  → short result transaction
  → COMPLETED / FAILED
```

The canonical identity is numeric `common_files.id`; SHA `common_files.file_id`
is never used as the queue FK. Expired PROCESSING leases are reclaimable. A
reclaimed row with `provider_submission_id` resumes polling without uploading
the physical file again. Heartbeat and lease updates use independent short
sessions. Retry is explicit through the Plate Solve retry API and preserves the
attempt count. `POST /api/astro/plate-solve` only creates or reuses this queue;
legacy encrypted job IDs remain GET-only compatibility data.
Each worker uses `PlateSolveWorker-{hostname}-{pid}` by default so scaled
containers have distinct heartbeat and lease-owner identities.

## EXIF / GPS persistence and maintenance

신규 업로드는 `MetadataPlugin → ExifPlugin → GpsPlugin` 순서로 처리한다.
`ExifPlugin`은 EXIF 결과를 `common_file_metadata`에 commit하고, `GpsPlugin`은
기존 `common_geocode_cache`, `KeyResolver`, `GeocodingClient`를 재사용하여
`country/province/city/district/place_name`을 저장한다. Gallery와 PhotoDetail은
같은 metadata row를 projection한다.

기존 파일의 누락값은 기본 dry-run 관리 스크립트로 점검한다.

```shell
python -m scripts.backfill_photo_metadata --service MemoryKeeper --dry-run
python -m scripts.backfill_photo_metadata --service MemoryKeeper --execute
```

`--filename`과 `--limit`으로 범위를 제한할 수 있다. Dry-run은 provider를
호출하지 않으며 DB/스토리지/Vision 상태를 변경하지 않는다. Execute도
null/empty 필드만 채우고 raw GPS와 MemoryKeeper Place relation은 변경하지
않는다. Google의 formatted address는 현재 schema의 `place_name`에 저장한다.

## Media derivative regeneration

신규 이미지 업로드는 긴 변 최대 480 px thumbnail과 긴 변 최대 2560 px
preview를 생성한다. 종횡비와 현재 형식을 유지하고 작은 이미지를 확대하지
않는다. JPEG quality는 85이며 HEIC/HEIF 파생 이미지는 JPEG다. 동영상은 현재
poster 선택 정책을 유지한 480 px JPEG thumbnail만 생성한다. 모든 파생 이미지는
임시 파일에 완전히 기록된 뒤 같은 경로로 원자적으로 교체되며 authoritative
original은 읽기만 한다.

기존 active `common_files`의 파생 이미지는 공통 maintenance runner로 재생성한다.
파생 이미지가 공통 FileAsset 계약이고 서비스 간 동일 SHA 파일을 공유하므로 이
작업은 MemoryKeeper 링크만으로 제한하지 않는다. 삭제된 파일은 대상에서 제외하며,
original 경로가 없거나 파일을 찾을 수 없는 active 행은 dry-run 오류 후보로
집계한다.

```shell
# 기본값도 dry-run이다. 파일이나 DB를 변경하지 않는다.
python -m scripts.regenerate_media_derivatives --dry-run

# 소량 검증
python -m scripts.regenerate_media_derivatives --dry-run --limit 100
python -m scripts.regenerate_media_derivatives --execute --limit 100

# 전체 실행
python -m scripts.regenerate_media_derivatives --execute
```

`--file-id <SHA-256>`로 단일 파일을 검증할 수 있다. Execute는 이미지의
preview/thumbnail과 동영상 thumbnail을 기존 canonical 경로에 교체하고, 기존 DB
경로와 달라진 경우에만 `common_files` 경로를 갱신한다. 한 파일의 실패는 집계 후
다음 파일 처리를 계속하며, 실패가 있으면 프로세스가 non-zero로 종료된다. 대상
snapshot 조회 transaction은 파일 변환 전에 종료하고, 필요한 경로 갱신만 파일별
짧은 transaction으로 commit한다.

운영에서는 먼저 전체 dry-run과 제한 execute를 수행하고 결과·Gallery 표시를
확인한 다음 전체 execute를 실행한다. 동일한 DB와 `PHOTO_PLATFORM_ROOT`를 사용하는
애플리케이션 환경에서 실행해야 하며, 실행 전 DB/스토리지 백업과 여유 공간을
확인한다. 이 runner는 schema migration, Vision 작업, 서비스 링크 또는 original을
변경하지 않는다. 이미지별 preview와 thumbnail 교체는 각각 원자적이지만 두 파일을
하나의 filesystem transaction으로 묶지는 않는다. 중단 시 같은 명령을 다시 실행할
수 있다.

## Folder Watcher (PC)

Entry: `python -m watcher.folder_watcher`

```
watchdog → stable size → SHA256 cache
  → skip duplicate
  → copy2 temp → POST /api/common/upload
```

기존 Upload API / Worker를 그대로 사용.

## Repository 사용 위치 (요약)

| Repository | Worker/API |
|------------|------------|
| UploadJobRepository | Upload API, UploadWorker, Dashboard |
| VisionJobRepository | UploadWorker, VisionWorker, Dashboard |
| MetadataRepository | Metadata/Exif/Gps/Vision plugins |
| TagRepository | VisionPlugin, Gallery |
| ApiUsageRepository | Gps/Vision, Dashboard |
| GeocodeCacheRepository | GpsPlugin |
| HistoryRepository | Metadata updates, plugin failure |
| WorkerStatusRepository | WorkerMonitor, Dashboard |
| GalleryRepository | Gallery API |
