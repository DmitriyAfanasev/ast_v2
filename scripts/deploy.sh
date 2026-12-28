#!/usr/bin/env bash
set -Eeuo pipefail

# Запускается из подготовленного Git-клона; .env и тома остаются на месте.
commit=${1:?Укажите полный SHA проверенного коммита}
[[ "$commit" =~ ^[0-9a-f]{40}$ ]] || { echo 'Некорректный SHA' >&2; exit 1; }
git fetch --no-tags origin main
test "$(git rev-parse origin/main)" = "$commit" || { echo 'Коммит уже не является последним в main' >&2; exit 1; }
test -z "$(git status --porcelain --untracked-files=no)" || { echo 'В клоне есть незакоммиченные изменения' >&2; exit 1; }
git checkout --detach "$commit"

running=$(docker compose ps --status running --services)
active=()
for worker in leasing leasing-inbox leasing-delivery leasing-reports quote_worker; do
  if grep -Fxq "$worker" <<< "$running"; then active+=("$worker"); fi
done
workers=("${active[@]}")
# Единственный старый воркер обслуживал все четыре роли. При последующих
# обновлениях сохраняем выбор запущенных ролей, включая отключённую почту.
if grep -Fxq leasing <<< "$running"; then
  command=$(docker inspect --format '{{json .Config.Cmd}}' "$(docker compose ps -q leasing)")
  if [[ $command == *'"app.mail.worker"'* ]]; then
    for role in leasing-inbox leasing-delivery leasing-reports; do
      if ! grep -Fxq "$role" <<< "$running"; then workers+=("$role"); fi
    done
  fi
fi

docker compose config -q
# API и воркеры используют один Dockerfile. Сначала распаковываем общие слои
# один раз, иначе при холодной сборке containerd пишет копию для каждой роли.
docker compose build api frontend
for worker in "${workers[@]}"; do
  docker compose build "$worker"
done
docker compose up -d --wait --no-recreate postgres redis
backup_dir=/var/backups/ast-leasing
install -d -m 700 "$backup_dir"
backup="$backup_dir/$(date -u +%Y%m%dT%H%M%SZ)-$commit.dump"
docker compose exec -T postgres sh -ec 'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$backup"
docker compose exec -T postgres pg_restore --list < "$backup" > /dev/null
if ((${#active[@]})); then docker compose stop "${active[@]}"; fi
docker compose run -T --rm --no-deps api uv run --no-sync alembic upgrade head
docker compose up -d --wait --no-deps api
docker compose up -d --wait --no-deps frontend "${workers[@]}"
frontend_address=$(docker compose port frontend 80)
curl --fail --silent --show-error --output /dev/null "http://${frontend_address}/"
curl --fail --silent --show-error --retry 5 --retry-all-errors --output /dev/null "http://${frontend_address}/openapi.json"
