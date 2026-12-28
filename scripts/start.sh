#!/bin/sh
# Start OpsVerity and the example apps. Stop it with Ctrl+C.
#   ./scripts/start.sh                  Miniflux
#   ./scripts/start.sh miniflux umami   both
set -e
cd "$(dirname "$0")/.."
[ $# -gt 0 ] || set -- miniflux
for app in "$@"; do
  [ -f "examples/$app/opsverity.yaml" ] || { echo "There is no example called $app."; exit 1; }
done
docker info >/dev/null 2>&1 || { echo "Start Docker Desktop first."; exit 1; }
if [ ! -f .env ]; then
  umask 077
  { echo "OPSVERITY_DB_PASSWORD=$(openssl rand -hex 16)"; echo "OPSVERITY_PASSWORD=$(openssl rand -hex 8)"; } > .env
  echo "Created .env with new random passwords."
fi
[ -d .venv ] || python3 -m venv .venv
.venv/bin/python -c "import opsverity, streamlit, fastembed" 2>/dev/null || .venv/bin/pip install -q -e ".[dev]"
docker image inspect curlimages/curl:latest >/dev/null 2>&1 || docker pull -q curlimages/curl:latest
docker compose up -d --wait
for app in "$@"; do
  if [ -z "$(docker ps -q --filter "label=com.docker.compose.project=ov-$app")" ]; then
    docker compose -f "examples/$app/docker-compose.yml" up -d --wait
  fi
done
# The dashboard starts before the passwords are loaded, so it never holds them.
.venv/bin/python -m streamlit run src/opsverity/ui/dashboard.py &
ui=$!
set -a; . ./.env; set +a
export OPSVERITY_DATABASE_URL="postgresql://opsverity:$OPSVERITY_DB_PASSWORD@127.0.0.1:55432/opsverity"
echo "Dashboard: http://127.0.0.1:8501   (password: OPSVERITY_PASSWORD in .env)"
configs=""
for app in "$@"; do
  configs="$configs examples/$app/opsverity.yaml"
  echo "$app: http://$(docker compose -f "examples/$app/docker-compose.yml" ps --format '{{range .Publishers}}{{if .PublishedPort}}{{.URL}}:{{.PublishedPort}}{{end}}{{end}}' "$app")"
done
.venv/bin/python -m opsverity $configs &
api=$!
trap 'trap "" INT TERM; kill $ui $api 2>/dev/null; wait; exit 0' INT TERM
status=0; wait $api || status=$?
kill $ui 2>/dev/null; wait; exit $status
