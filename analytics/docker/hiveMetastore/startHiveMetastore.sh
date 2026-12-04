#!/usr/bin/env bash
# =============================================================================
# MediCitas · Etapa 2 · Arranque del Hive Metastore
# =============================================================================
set -euo pipefail

export HIVE_CONF_DIR="$HIVE_HOME/conf"
export HADOOP_CLIENT_OPTS="${HADOOP_CLIENT_OPTS:-} -Xmx1G"

if "$HIVE_HOME/bin/schematool" -dbType postgres -info >/dev/null 2>&1; then
    echo "startHiveMetastore: existing metastore schema found, skipping initialization"
else
    echo "startHiveMetastore: initializing metastore schema"
    "$HIVE_HOME/bin/schematool" -dbType postgres -initSchema
fi

exec "$HIVE_HOME/bin/hive" --skiphadoopversion --skiphbasecp --service metastore
