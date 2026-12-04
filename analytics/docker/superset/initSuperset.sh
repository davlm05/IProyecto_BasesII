#!/usr/bin/env bash
# =============================================================================
# MediCitas · Etapa 2 · Inicialización de Superset
# =============================================================================
set -euo pipefail

superset db upgrade

superset fab create-admin \
    --username "$SUPERSET_ADMIN_USER" \
    --password "$SUPERSET_ADMIN_PASSWORD" \
    --firstname "Evaluador" \
    --lastname "MediCitas" \
    --email "evaluador@medicitas.local"

superset init

superset set-database-uri \
    --database_name "medicitasWarehouse" \
    --uri "hive://sparkThriftServer:10000/default"

echo "initSuperset: Superset ready"
