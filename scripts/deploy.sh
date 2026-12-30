#!/usr/bin/env bash
set -Eeuo pipefail

# Запускается из подготовленного Git-клона; .env и тома остаются на месте.
commit=${1:?Укажите полный SHA проверенного коммита}
[[ "$commit" =~ ^[0-9a-f]{40}$ ]] || { echo 'Некорректный SHA' >&2; exit 1; }
git fetch --no-tags origin main
test "$(git rev-parse origin/main)" = "$commit" || { echo 'Коммит уже не является последним в main' >&2; exit 1; }
test -z "$(git status --porcelain --untracked-files=no)" || { echo 'В клоне есть незакоммиченные изменения' >&2; exit 1; }
git checkout --detach "$commit"

docker compose config -q
# Compose видит и прежние контейнеры проекта. Останавливаем их по ID,
# поскольку старые имена уже отсутствуют в новом файле Compose.
running=$(docker compose ps --status running --orphans -q)
active=()
declare -A enabled=()
for id in $running; do
  role=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.service"}}' "$id")
  case "$role" in
    leasing|mail-search)
      enabled[mail-search]=1
      command=$(docker inspect --format '{{json .Config.Cmd}}' "$id")
      if [[ $command == *'"app.mail.worker"'* ]]; then
        enabled[mail-inbox]=1
        enabled[mail-delivery]=1
        enabled[mail-reports]=1
      fi
      ;;
    leasing-inbox|mail-inbox) enabled[mail-inbox]=1 ;;
    leasing-delivery|mail-delivery) enabled[mail-delivery]=1 ;;
    leasing-reports|mail-reports) enabled[mail-reports]=1 ;;
    quote_worker|quote-worker) enabled[quote-worker]=1 ;;
    *) continue ;;
  esac
  active+=("$id")
done

workers=()
for role in mail-inbox mail-search mail-delivery mail-reports quote-worker; do
  if [[ -v enabled[$role] ]]; then workers+=("$role"); fi
done

# Собираем каждый вариант образа один раз до остановки процессов.
docker compose build api frontend
if [[ -v enabled[mail-search] || -v enabled[quote-worker] ]]; then
  docker compose build mail-search
fi
docker compose up -d --wait --no-recreate postgres redis
backup_dir=/var/backups/ast-leasing
install -d -m 700 "$backup_dir"
backup="$backup_dir/$(date -u +%Y%m%dT%H%M%SZ)-$commit.dump"
docker compose exec -T postgres sh -ec 'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$backup"
docker compose exec -T postgres pg_restore --list < "$backup" > /dev/null
if ((${#active[@]})); then docker stop "${active[@]}"; fi
docker compose run -T --rm --no-deps api alembic upgrade head
docker compose up -d --wait --no-build --no-deps api
docker compose up -d --wait --no-build --no-deps frontend "${workers[@]}"
frontend_address=$(docker compose port frontend 80)
curl --fail --silent --show-error --output /dev/null "http://${frontend_address}/"
curl --fail --silent --show-error --retry 5 --retry-all-errors --output /dev/null "http://${frontend_address}/openapi.json"
