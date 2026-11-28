#!/bin/sh
# 备用库引导：数据目录为空时从主库取基础备份并写入流复制配置，随后交给官方入口启动。
set -eu

if [ ! -s "$PGDATA/PG_VERSION" ]; then
  until PGPASSWORD="$REPLICATOR_PASSWORD" pg_basebackup -h db -p 5432 -U replicator -D "$PGDATA" -R -X stream -P; do
    echo "replica: waiting for primary base backup" >&2
    sleep 2
  done
  echo "primary_conninfo = 'host=db port=5432 user=replicator password=$REPLICATOR_PASSWORD application_name=db-replica'" \
    >> "$PGDATA/postgresql.auto.conf"
  chown -R postgres:postgres "$PGDATA"
  chmod 0700 "$PGDATA"
fi

exec docker-entrypoint.sh postgres
