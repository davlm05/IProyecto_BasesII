# =============================================================================
# MediCitas · Etapa 2 · Superset con driver para Spark Thrift Server
# =============================================================================
FROM apache/superset:4.1.2

USER root

RUN pip install --no-cache-dir \
        "psycopg2-binary==2.9.10" \
        "pyhive[hive_pure_sasl]==0.7.0"

COPY --chmod=644 supersetConfig.py /app/pythonpath/supersetConfig.py
COPY --chmod=755 initSuperset.sh /app/docker/initSuperset.sh

USER superset

ENV SUPERSET_CONFIG_PATH=/app/pythonpath/supersetConfig.py
