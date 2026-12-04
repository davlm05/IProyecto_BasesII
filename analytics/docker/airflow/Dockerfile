# =============================================================================
# MediCitas · Etapa 2 · Airflow con PySpark en modo local
# =============================================================================
FROM apache/airflow:2.10.5-python3.11

USER root

RUN apt-get update \
 && apt-get install -y --no-install-recommends default-jre-headless \
 && apt-get clean \
 && rm -rf /var/lib/apt/lists/*

ENV JAVA_HOME=/usr/lib/jvm/default-java

RUN useradd --uid 185 --gid 0 --home-dir /home/airflow --no-create-home --shell /bin/bash lakehouse

COPY --chmod=755 initAirflow.sh /opt/medicitas/initAirflow.sh

USER airflow

RUN pip install --no-cache-dir \
        "apache-airflow==2.10.5" \
        "pyspark==3.5.5" \
        "psycopg[binary]==3.2.3"
