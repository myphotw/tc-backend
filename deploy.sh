#!/bin/sh

set -eu

PROJECT_NAME="tc-backend"
MAIN_BRANCH="main"
BACKEND_SERVICE="backend"
WORKER_SERVICE="upload-worker"
AUTOMATION_SERVICE="kbl-automation"
POSTGRES_CONTAINER="postgres"
BACKEND_IMAGE="tc-backend-backend:latest"
WORKER_IMAGE="tc-backend-upload-worker:latest"

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ENV_FILE="$SCRIPT_DIR/.env"
COMPOSE_FILE="$SCRIPT_DIR/docker-compose.nas.yml"
MODE="deploy"
RUNNING_AUTOMATION_ID=""
AUTOMATION_MODE="compare"
AUTOMATION_IMAGE="$BACKEND_IMAGE"

usage() {
  echo "Usage: $0 [deploy] --confirm-dsm-kbl-stopped | $0 --check" >&2
}

case "${1-}" in
  --check)
    if [ "$#" -ne 1 ]; then
      usage
      exit 2
    fi
    MODE="--check"
    ;;
  deploy)
    shift
    ;;
esac

if [ "$MODE" = "deploy" ]; then
  if [ "$#" -ne 1 ] || [ "${1-}" != "--confirm-dsm-kbl-stopped" ]; then
    usage
    echo "Disable DSM tasks 'KBL Game Watch' and 'KBL Push Dispatcher' and confirm all in-flight runs have exited." >&2
    exit 2
  fi
fi

compose() {
  sudo env "KBL_AUTOMATION_MODE=$AUTOMATION_MODE" "KBL_AUTOMATION_IMAGE=$AUTOMATION_IMAGE" docker compose \
    --project-directory "$SCRIPT_DIR" \
    --env-file "$ENV_FILE" \
    --project-name "$PROJECT_NAME" \
    -f "$COMPOSE_FILE" \
    "$@"
}

service_container_id() {
  if ! service_ids=$(compose ps -q "$1"); then
    echo "Cannot query Compose container IDs for service '$1'." >&2
    return 1
  fi
  service_id_count=$(printf '%s\n' "$service_ids" | awk '{ count += NF } END { print count + 0 }')
  if [ "$service_id_count" -ne 1 ]; then
    echo "Expected exactly one container ID for Compose service '$1', found $service_id_count." >&2
    return 1
  fi
  printf '%s\n' "$service_ids" | awk 'NF { print $1 }'
}

container_health() {
  sudo docker inspect --type container \
    --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' \
    "$1"
}

container_state() {
  sudo docker inspect --type container --format '{{.State.Status}}' "$1"
}

automation_mode() {
  sudo docker inspect --type container \
    --format '{{index .Config.Labels "io.tc-backend.kbl-automation-mode"}}' "$1"
}

automation_matches_image_and_mode() {
  inspected_image=$(sudo docker inspect --type container --format '{{.Image}}' "$1") || return 1
  inspected_mode=$(automation_mode "$1") || return 1
  [ "$inspected_image" = "$2" ] && [ "$inspected_mode" = "$AUTOMATION_MODE" ]
}

require_container_ready() {
  container_ref=$1
  container_label=${2:-$container_ref}
  if ! health=$(container_health "$container_ref"); then
    echo "Cannot inspect container for '$container_label' ($container_ref)." >&2
    return 1
  fi
  case "$health" in
    healthy|running)
      echo "READY: $container_label ($health)"
      ;;
    *)
      echo "NOT READY: $container_label ($health)" >&2
      return 1
      ;;
  esac
}

require_service_ready() {
  ready_container_id=$(service_container_id "$1") || return 1
  require_container_ready "$ready_container_id" "$1"
}

running_automation_id() {
  automation_ids=$(sudo docker ps -a \
    --filter "label=com.docker.compose.project=$PROJECT_NAME" \
    --filter "label=com.docker.compose.service=$AUTOMATION_SERVICE" --format '{{.ID}}') || return 1
  active_automation_id=""
  for automation_id in $automation_ids; do
    automation_status=$(container_state "$automation_id") || return 1
    case "$automation_status" in
      running|restarting|paused)
        if [ -n "$active_automation_id" ]; then
          echo "Multiple KBL automation containers are active." >&2
          return 1
        fi
        active_automation_id="$automation_id"
        ;;
      created|exited|dead)
        ;;
      *)
        echo "Cannot confirm KBL automation state: $automation_status." >&2
        return 1
        ;;
    esac
  done
  printf '%s\n' "$active_automation_id"
}

require_automation_ready() {
  automation_ready_id=$(running_automation_id) || return 1
  [ -n "$automation_ready_id" ] || return 1
  [ "$(container_state "$automation_ready_id")" = "running" ] || return 1
  [ "$(container_health "$automation_ready_id")" = "healthy" ] || return 1
  expected_automation_image=$(sudo docker image inspect --format '{{.Id}}' "$AUTOMATION_IMAGE") || return 1
  automation_matches_image_and_mode "$automation_ready_id" "$expected_automation_image" || return 1
  echo "READY: $AUTOMATION_SERVICE ($AUTOMATION_MODE)"
}

recreate_automation() {
  compose --profile "$AUTOMATION_SERVICE" up -d --no-deps --no-build --force-recreate \
    --wait --wait-timeout 120 "$AUTOMATION_SERVICE" && require_automation_ready
}

restore_previous_image_tags() {
  tag_restore_failed=0
  sudo docker tag "$OLD_BACKEND_IMAGE_ID" "$BACKEND_IMAGE" || tag_restore_failed=1
  sudo docker tag "$OLD_WORKER_IMAGE_ID" "$WORKER_IMAGE" || tag_restore_failed=1
  return "$tag_restore_failed"
}

abort_before_rollout() {
  echo "$1 Existing Backend and Worker containers were not recreated." >&2
  if ! restore_previous_image_tags; then
    echo "Could not restore every image tag; the rollback tags are retained." >&2
  fi
  exit 1
}

automation_is_quiet() {
  remaining_automation_id=$(running_automation_id) || return 1
  [ -z "$remaining_automation_id" ]
}

stop_automation_before_migration() {
  automation_to_stop=$(running_automation_id) || return 1
  if [ -n "$automation_to_stop" ]; then
    [ "$automation_to_stop" = "$RUNNING_AUTOMATION_ID" ] || return 1
    compose --profile "$AUTOMATION_SERVICE" stop "$AUTOMATION_SERVICE" || return 1
  fi
  if [ -n "$RUNNING_AUTOMATION_ID" ]; then
    [ "$(container_state "$RUNNING_AUTOMATION_ID")" = "exited" ] || return 1
  fi
  automation_is_quiet
}

saved_automation_is_ready() {
  restored_automation_id=$(running_automation_id) || return 1
  [ "$restored_automation_id" = "$RUNNING_AUTOMATION_ID" ] &&
    [ "$(container_state "$RUNNING_AUTOMATION_ID")" = "running" ] &&
    [ "$(container_health "$RUNNING_AUTOMATION_ID")" = "healthy" ] &&
    automation_matches_image_and_mode "$RUNNING_AUTOMATION_ID" "$OLD_AUTOMATION_IMAGE_ID"
}

recover_automation_before_migration() {
  if [ -z "$RUNNING_AUTOMATION_ID" ]; then
    automation_is_quiet
    return $?
  fi
  automation_matches_image_and_mode "$RUNNING_AUTOMATION_ID" "$OLD_AUTOMATION_IMAGE_ID" || return 1
  saved_automation_state=$(container_state "$RUNNING_AUTOMATION_ID") || return 1
  case "$saved_automation_state" in
    running)
      saved_automation_is_ready
      ;;
    exited)
      automation_is_quiet || return 1
      # Start the original container, never recreate it with the newly built image.
      sudo docker start "$RUNNING_AUTOMATION_ID" >/dev/null || return 1
      recovery_wait=0
      until saved_automation_is_ready; do
        [ "$recovery_wait" -lt 120 ] || return 1
        [ "$(container_state "$RUNNING_AUTOMATION_ID")" = "running" ] || return 1
        sleep 2
        recovery_wait=$((recovery_wait + 2))
      done
      ;;
    *) return 1 ;;
  esac
}

abort_before_migration() {
  if recover_automation_before_migration; then
    abort_before_rollout "$1 Pre-migration automation state verified. No migration was run."
  fi
  abort_before_rollout "$1 MANUAL RECOVERY REQUIRED: could not verify or restore the original KBL automation. No migration was run."
}

env_matches_deploy_start() {
  current_env_hash=$(sha256sum "$ENV_FILE") || return 1
  [ "$ENV_HASH_BEFORE" = "${current_env_hash%% *}" ]
}

run_backend_migration() {
  compose run --rm --no-deps -T \
    -e PYTHONDONTWRITEBYTECODE=1 \
    --entrypoint python "$BACKEND_SERVICE" -m scripts.db_migrate "$@"
}

restore_previous_images() {
  echo "Checking that KBL automation is stopped before Backend and Worker rollback." >&2
  if ! automation_is_quiet; then
    if ! compose --profile "$AUTOMATION_SERVICE" stop "$AUTOMATION_SERVICE"; then
      echo "KBL automation stop returned an error; checking container state." >&2
    fi
    if ! automation_is_quiet; then
      echo "Backend and Worker rollback was not attempted: current containers and image tags are unchanged by rollback; their health is not confirmed." >&2
      echo "MANUAL RECOVERY REQUIRED: stop KBL automation and confirm no instance is active, then inspect Backend and Worker before restoring their images. Keep the DSM KBL tasks disabled." >&2
      return 1
    fi
  fi
  echo "KBL automation is stopped. Restoring previous Backend and Worker images." >&2
  restore_previous_image_tags || return 1
  if ! env_matches_deploy_start; then
    echo "MANUAL RECOVERY REQUIRED: .env changed; refusing to recreate Backend and Worker with it." >&2
    return 1
  fi
  compose up -d \
    --no-deps \
    --no-build \
    --force-recreate \
    --wait \
    --wait-timeout 120 \
    "$BACKEND_SERVICE" "$WORKER_SERVICE" || return 1
  require_service_ready "$BACKEND_SERVICE" && require_service_ready "$WORKER_SERVICE"
}

abort_after_rollout_started() {
  echo "$1 No database downgrade was attempted. Keep the DSM KBL tasks disabled." >&2
  if ! restore_previous_images; then
    echo "MANUAL RECOVERY REQUIRED: automatic rollback could not be fully verified." >&2
  fi
  exit 1
}

cd "$SCRIPT_DIR"

if [ ! -f "$ENV_FILE" ]; then
  echo "Missing required file: $ENV_FILE" >&2
  exit 1
fi

if [ ! -f "$COMPOSE_FILE" ]; then
  echo "Missing required file: $COMPOSE_FILE" >&2
  exit 1
fi

if [ "$(git rev-parse --is-inside-work-tree 2>/dev/null)" != "true" ]; then
  echo "Not a Git working tree: $SCRIPT_DIR" >&2
  exit 1
fi

CURRENT_BRANCH=$(git symbolic-ref --short HEAD)
if [ "$CURRENT_BRANCH" != "$MAIN_BRANCH" ]; then
  echo "Expected branch '$MAIN_BRANCH', found '$CURRENT_BRANCH'" >&2
  exit 1
fi

if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "Tracked files have local changes; deployment stopped." >&2
  git status --short
  exit 1
fi

sudo -v
sudo docker version >/dev/null
sudo docker compose version >/dev/null
compose config --quiet

ENV_HASH_BEFORE=$(sha256sum "$ENV_FILE" | awk '{print $1}')

require_service_ready "$BACKEND_SERVICE"
require_service_ready "$WORKER_SERVICE"
RUNNING_AUTOMATION_ID=$(running_automation_id)
if [ -n "$RUNNING_AUTOMATION_ID" ]; then
  if [ "$(container_state "$RUNNING_AUTOMATION_ID")" != "running" ] ||
     [ "$(container_health "$RUNNING_AUTOMATION_ID")" != "healthy" ]; then
    echo "Existing KBL automation is not healthy; verify or explicitly stop it before deployment." >&2
    exit 1
  fi
  AUTOMATION_MODE=$(automation_mode "$RUNNING_AUTOMATION_ID")
  case "$AUTOMATION_MODE" in
    compare|active) ;;
    *) echo "Cannot determine running KBL automation mode; stopping deployment." >&2; exit 1 ;;
  esac
  OLD_AUTOMATION_IMAGE_ID=$(sudo docker inspect --type container --format '{{.Image}}' "$RUNNING_AUTOMATION_ID")
fi
require_container_ready "$POSTGRES_CONTAINER"
sudo docker exec "$POSTGRES_CONTAINER" pg_isready -q
echo "READY: PostgreSQL accepts connections"

echo "Fetching origin/$MAIN_BRANCH..."
git fetch origin "$MAIN_BRANCH"

LOCAL_COMMIT=$(git rev-parse HEAD)
REMOTE_COMMIT=$(git rev-parse "origin/$MAIN_BRANCH")
echo "LOCAL=$LOCAL_COMMIT"
echo "REMOTE=$REMOTE_COMMIT"

if [ "$MODE" = "--check" ]; then
  if [ "$LOCAL_COMMIT" != "$REMOTE_COMMIT" ]; then
    echo "Local and remote commits differ; deploy with ./deploy.sh --confirm-dsm-kbl-stopped after stopping the DSM KBL tasks." >&2
    exit 2
  fi
  echo "CHECK_OK: repository, Compose, containers, PostgreSQL, and .env"
  exit 0
fi

if ! git merge-base --is-ancestor "$LOCAL_COMMIT" "$REMOTE_COMMIT"; then
  echo "origin/$MAIN_BRANCH is not a fast-forward from the local commit." >&2
  exit 1
fi

git merge --ff-only "$REMOTE_COMMIT"

if [ -n "$RUNNING_AUTOMATION_ID" ]; then
  configured_services=$(compose --profile "$AUTOMATION_SERVICE" config --services)
  if ! printf '%s\n' "$configured_services" | grep -Fqx "$AUTOMATION_SERVICE"; then
    echo "The running KBL automation service is missing from the new Compose definition." >&2
    exit 1
  fi
fi

ENV_HASH_AFTER_PULL=$(sha256sum "$ENV_FILE" | awk '{print $1}')
if [ "$ENV_HASH_BEFORE" != "$ENV_HASH_AFTER_PULL" ]; then
  echo ".env changed during Git update; deployment stopped." >&2
  exit 1
fi

DEPLOY_COMMIT=$(git rev-parse HEAD)
DEPLOY_SHORT=$(git rev-parse --short=7 HEAD)
DEPLOY_STAMP=$(date +%Y%m%d-%H%M%S)

BACKEND_CONTAINER_ID=$(service_container_id "$BACKEND_SERVICE")
WORKER_CONTAINER_ID=$(service_container_id "$WORKER_SERVICE")
OLD_BACKEND_IMAGE_ID=$(sudo docker inspect --type container --format '{{.Image}}' "$BACKEND_CONTAINER_ID")
OLD_WORKER_IMAGE_ID=$(sudo docker inspect --type container --format '{{.Image}}' "$WORKER_CONTAINER_ID")

sudo docker tag "$OLD_BACKEND_IMAGE_ID" "tc-backend-backend:rollback-$DEPLOY_STAMP"
sudo docker tag "$OLD_WORKER_IMAGE_ID" "tc-backend-upload-worker:rollback-$DEPLOY_STAMP"
if [ -n "$RUNNING_AUTOMATION_ID" ]; then
  AUTOMATION_ROLLBACK_IMAGE="tc-backend-backend:rollback-automation-$DEPLOY_STAMP"
  sudo docker tag "$OLD_AUTOMATION_IMAGE_ID" "$AUTOMATION_ROLLBACK_IMAGE"
fi

echo "Building commit $DEPLOY_COMMIT..."
compose build "$BACKEND_SERVICE" "$WORKER_SERVICE"

sudo docker tag "$BACKEND_IMAGE" "tc-backend-backend:git-$DEPLOY_SHORT"
sudo docker tag "$WORKER_IMAGE" "tc-backend-upload-worker:git-$DEPLOY_SHORT"

if ! compose run --rm --no-deps \
  -e PYTHONDONTWRITEBYTECODE=1 \
  --entrypoint python \
  "$BACKEND_SERVICE" \
  -c 'from app.main import app; print("BACKEND_IMPORT_OK")'; then
  abort_before_rollout "Backend smoke test failed."
fi

if ! compose run --rm --no-deps \
  -e PYTHONDONTWRITEBYTECODE=1 \
  --entrypoint python \
  "$WORKER_SERVICE" \
  -c 'import worker.background_worker; print("UPLOAD_WORKER_IMPORT_OK")'; then
  abort_before_rollout "Worker smoke test failed."
fi

if ! env_matches_deploy_start; then
  abort_before_rollout ".env changed before the database migration."
fi

if ! stop_automation_before_migration; then
  abort_before_migration "Could not confirm KBL automation stopped."
fi
if ! env_matches_deploy_start; then
  abort_before_migration ".env changed while stopping KBL automation."
fi

# Only Backend and Worker are still running. From this point onward never
# restart the old KBL automation against a potentially upgraded schema.
echo "Applying database migrations to the new Backend image's Alembic head..."
if ! run_backend_migration upgrade head; then
  abort_before_rollout "Database migration failed. Keep KBL automation and DSM tasks stopped. No downgrade was attempted; check the applied revision before manual recovery."
fi
if ! run_backend_migration verify; then
  abort_before_rollout "Database verification failed after upgrade. Keep KBL automation and DSM tasks stopped. No downgrade was attempted; check the applied revision before manual recovery."
fi
if ! env_matches_deploy_start; then
  abort_before_rollout ".env changed after migration. Keep KBL automation and DSM tasks stopped; check the applied revision and configuration."
fi

if ! compose up -d \
  --no-deps \
  --no-build \
  --force-recreate \
  --wait \
  --wait-timeout 120 \
  "$BACKEND_SERVICE"; then
  abort_after_rollout_started "Backend rollout failed."
fi

if ! compose up -d \
  --no-deps \
  --no-build \
  --force-recreate \
  --wait \
  --wait-timeout 120 \
  "$WORKER_SERVICE"; then
  abort_after_rollout_started "Worker rollout failed."
fi

if [ -n "$RUNNING_AUTOMATION_ID" ] && ! recreate_automation; then
  abort_after_rollout_started "KBL automation rollout failed."
fi

if ! require_service_ready "$BACKEND_SERVICE" || \
   ! require_service_ready "$WORKER_SERVICE" || \
   ! require_container_ready "$POSTGRES_CONTAINER" || \
   ! sudo docker exec "$POSTGRES_CONTAINER" pg_isready -q || \
   { [ -n "$RUNNING_AUTOMATION_ID" ] && ! require_automation_ready; }; then
  abort_after_rollout_started "Post-deployment health verification failed."
fi

if ! env_matches_deploy_start; then
  abort_after_rollout_started ".env changed during deployment."
fi

echo "DEPLOY_OK: $DEPLOY_COMMIT"
sudo docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'
