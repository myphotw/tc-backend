# TC-Backend Architecture (v1.0.0 Freeze)

MemoryKeeper / AstroJournal 공통 Backend와 오늘의KBL 데이터 API.

## 개요

- FastAPI HTTP API
- PostgreSQL + SQLAlchemy ORM
- UploadWorker / VisionWorker Plugin Pipeline
- Storage Rule Engine (MemoryKeeper)
- PC Folder Watcher (선택)

## 레이어

```
Router → Service → Repository → Model(DB)
                ↘ StorageService / API Clients
Worker → PluginManager → Plugins → Repository / Clients
```

## 디렉터리

```
app/
  common/
    config.py
    database.py
    models/
    repositories/
    routers/
    schemas/
    services/
    security/
  astrojournal/  # 관측, Gallery, Plate Solve
  memorykeeper/  # 사진, 장소, 태그
  kbl/           # KBL 클라이언트, 매핑, DB 저장 및 관리자 조회
  main.py
worker/
  background_worker.py
  vision_worker.py
  worker_monitor.py
  plugins/
watcher/
docs/
```

KBL은 기존 DB 세션과 관리자 인증을 재사용하되, 데이터는 migration-owned
`kbl_*` 테이블에 분리한다. 수집은 `scripts/sync_kbl_data.py`를 수동 실행하며
Upload/Vision/Plate Solve Worker와 두 사진 서비스의 Reset에는 연결하지 않는다.
경기 조회는 저장 데이터만 읽고, 외부 호출은 수동 수집에서만 발생한다.

## 버전

- `settings.VERSION = "1.0.0"`
- Health / Dashboard / WorkerStatus / FastAPI OpenAPI에 노출

## 관련 문서

- [API_REFERENCE.md](./API_REFERENCE.md)
- [DATABASE_ERD.md](./DATABASE_ERD.md)
- [PLUGIN_GUIDE.md](./PLUGIN_GUIDE.md)
- [WORKER_GUIDE.md](./WORKER_GUIDE.md)
