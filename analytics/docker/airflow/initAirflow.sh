#!/usr/bin/env bash
# =============================================================================
# MediCitas · Etapa 2 · Inicialización de Airflow
# =============================================================================
set -euo pipefail

airflow db migrate

if airflow users list --output plain | awk '{print $2}' | grep -qx "$AIRFLOW_ADMIN_USER"; then
    echo "initAirflow: admin user already exists"
else
    airflow users create \
        --role Admin \
        --username "$AIRFLOW_ADMIN_USER" \
        --password "$AIRFLOW_ADMIN_PASSWORD" \
        --firstname Evaluador \
        --lastname MediCitas \
        --email evaluador@medicitas.local
fi

echo "initAirflow: Airflow ready"
