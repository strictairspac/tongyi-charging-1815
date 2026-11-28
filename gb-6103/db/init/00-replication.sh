#!/bin/sh
# 主库首次初始化：创建流复制角色并允许 replication 连接，供 db-replica 取基础备份。
set -eu

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v pwd="$REPLICATOR_PASSWORD" <<'SQL'
SELECT format('CREATE ROLE replicator WITH LOGIN REPLICATION PASSWORD %L', :'pwd')\gexec
SQL

cat >> "$PGDATA/pg_hba.conf" <<'EOF'
host replication replicator 0.0.0.0/0 scram-sha-256
EOF
