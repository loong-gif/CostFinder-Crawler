#!/bin/sh
# 在监控主机上以 root 运行（scripts/deploy_firecrawl_monitor.py 解包本目录后调用）：
# 构建打过补丁的 Firecrawl 镜像，启动 monitor 的数据库与 GCS 模拟服务，建表，换用新镜像并等 /v2/monitor 可用。
# 可重复执行：密钥只在缺少时生成，建表与建 bucket 都可重复。
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
FIRECRAWL=/home/loong/firecrawl
DATA=/home/loong/firecrawl_monitor_data
ENV_FILE=$FIRECRAWL/.env
COSTFINDER_ENV=/home/loong/costfinder_monitor/.env

# 数据库密码只在第一次部署时生成；判定模型的密钥与监控项目的 CPA_API_KEY 保持一致
grep -q '^MONITOR_PG_PASSWORD=' "$ENV_FILE" || \
  echo "MONITOR_PG_PASSWORD=$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')" >> "$ENV_FILE"
JUDGE_KEY=$(/home/loong/costfinder_monitor/.venv/bin/python -c \
  "from dotenv import dotenv_values; print(dotenv_values('$COSTFINDER_ENV')['CPA_API_KEY'])")
grep -v '^MONITOR_JUDGE_API_KEY=' "$ENV_FILE" > "$ENV_FILE.new"
echo "MONITOR_JUDGE_API_KEY=$JUDGE_KEY" >> "$ENV_FILE.new"
mv "$ENV_FILE.new" "$ENV_FILE"
chmod 600 "$ENV_FILE"

mkdir -p "$DATA/pg" "$DATA/gcs"
# postgres 镜像里 postgres 用户的 uid/gid 是 999，容器以该用户运行，数据目录须归它所有且仅它可访问
chown 999:999 "$DATA/pg"
chmod 700 "$DATA/pg"
sh "$HERE/build.sh" costfinder/firecrawl-monitor:current
cp "$HERE/docker-compose.override.yaml" "$FIRECRAWL/docker-compose.override.yaml"
cd "$FIRECRAWL"
docker compose up -d monitor-postgres fake-gcs

tries=0
until docker compose exec -T monitor-postgres pg_isready -q -h 127.0.0.1 -p 5434 -U monitor -d firecrawl_monitor; do
  tries=$((tries + 1)); [ "$tries" -le 60 ] || { echo monitor_postgres_not_ready; exit 1; }; sleep 2
done
docker compose exec -T monitor-postgres psql -q -v ON_ERROR_STOP=1 -h 127.0.0.1 -p 5434 -U monitor \
  -d firecrawl_monitor < "$HERE/monitor_schema.sql"

tries=0
until curl -s -o /dev/null http://127.0.0.1:4443/storage/v1/b; do
  tries=$((tries + 1)); [ "$tries" -le 60 ] || { echo fake_gcs_not_ready; exit 1; }; sleep 2
done
# 已存在时返回 409，同样视为就绪
status=$(curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:4443/storage/v1/b \
  -H 'Content-Type: application/json' -d '{"name":"firecrawl-monitor"}')
case "$status" in 200|409) ;; *) echo "create_bucket_failed: $status"; exit 1;; esac

docker compose up -d api

# 换镜像之后立即检查现有接口：任一失败就把 api 换回官方镜像（移走 override），抓取不因 monitor 中断
rollback() {
  echo "smoke_test_failed: $1; rolling back to the official image"
  mv docker-compose.override.yaml docker-compose.override.yaml.failed
  docker compose up -d api
  exit 1
}
tries=0
until [ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:3002/v2/monitor)" = 200 ]; do
  tries=$((tries + 1)); [ "$tries" -le 90 ] || rollback "GET /v2/monitor"; sleep 2
done
# 重启后的前几次抓取在引擎预热完成前会超时（官方镜像同样如此，实测前两次各 30 秒超时），每项最多试 8 次
check() {
  attempt=0
  until curl -s -m 120 -X POST "http://127.0.0.1:3002$1" -H 'Content-Type: application/json' -d "$2" | grep -q "$3"; do
    attempt=$((attempt + 1)); [ "$attempt" -lt 8 ] || rollback "POST $1"; sleep 10
  done
}
# 只检查项目实际使用的 fastMode（监控抓取与 Firecrawl 监控检查都只用 fastMode）：本主机的浏览器引擎不可用，
# 经出网代理（PROXY_SERVER）时默认抓取会卡在浏览器引擎上 30 秒超时
check /v1/scrape '{"url":"https://example.com","formats":["markdown"],"fastMode":true}' '"markdown":"[^"]'
check /v2/scrape '{"url":"https://example.com","formats":["markdown"],"fastMode":true}' '"markdown":"[^"]'
check /v1/map '{"url":"https://example.com"}' '"success":true'
echo firecrawl_monitor_ready
