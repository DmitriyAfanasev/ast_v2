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
workers=()
for worker in leasing quote_worker; do
  if grep -Fxq "$worker" <<< "$running"; then workers+=("$worker"); fi
done

docker compose build api frontend "${workers[@]}"
if ((${#workers[@]})); then docker compose stop "${workers[@]}"; fi
docker compose up -d --wait postgres
docker compose run --rm --no-deps api uv run --no-sync alembic upgrade head
docker compose up -d --wait --no-deps api frontend
if ((${#workers[@]})); then docker compose up -d --no-deps "${workers[@]}"; fi
frontend_address=$(docker compose port frontend 80)
curl --fail --silent --show-error --output /dev/null "http://${frontend_address}/"
