#!/usr/bin/env bash
# =============================================================================
# MediCitas · Etapa 2 · Bases de metadatos de la capa analítica
# =============================================================================
set -euo pipefail

missingVariables=()
for variableName in \
    HIVE_METASTORE_DB_PASSWORD \
    AIRFLOW_DB_PASSWORD \
    SUPERSET_DB_PASSWORD \
    ANALYTICS_CONTROL_DB_PASSWORD
do
    if [ -z "${!variableName:-}" ]; then
        missingVariables+=("$variableName")
    fi
done

if [ "${#missingVariables[@]}" -gt 0 ]; then
    echo "initMetadataDatabases ERROR: Missing environment variables: ${missingVariables[*]}" >&2
    exit 1
fi

createServiceDatabase() {
    local roleName="$1"
    local rolePassword="$2"
    local databaseName="$3"

    echo "initMetadataDatabases: creating role $roleName and database $databaseName"
    psql -v ON_ERROR_STOP=1 --no-psqlrc --username "$POSTGRES_USER" --dbname postgres \
         -v roleName="$roleName" -v rolePassword="$rolePassword" -v databaseName="$databaseName" <<'SQL'
CREATE ROLE :"roleName" LOGIN PASSWORD :'rolePassword'
    NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
CREATE DATABASE :"databaseName" OWNER :"roleName";
REVOKE ALL ON DATABASE :"databaseName" FROM PUBLIC;
SQL
}

createServiceDatabase "hiveMetastoreService" "$HIVE_METASTORE_DB_PASSWORD" "hiveMetastore"

createServiceDatabase "airflowService" "$AIRFLOW_DB_PASSWORD" "airflowMetadata"

createServiceDatabase "supersetService" "$SUPERSET_DB_PASSWORD" "supersetMetadata"

createServiceDatabase "analyticsPipelineService" "$ANALYTICS_CONTROL_DB_PASSWORD" "analyticsControl"

echo "initMetadataDatabases: metadata databases ready"
