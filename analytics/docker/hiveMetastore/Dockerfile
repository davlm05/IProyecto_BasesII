# =============================================================================
# MediCitas · Etapa 2 · Hive Metastore standalone (catálogo del warehouse)
# =============================================================================
FROM apache/hive:3.1.3

USER root

RUN rm -f /opt/hive/lib/postgresql-9.4.1208.jre7.jar
ADD --chmod=644 https://repo1.maven.org/maven2/org/postgresql/postgresql/42.7.4/postgresql-42.7.4.jar /opt/hive/lib/

COPY --chmod=644 hive-site.xml /opt/hive/conf/hive-site.xml
COPY --chmod=755 startHiveMetastore.sh /opt/hive/startHiveMetastore.sh

RUN useradd --uid 185 --gid 0 --no-create-home --shell /usr/sbin/nologin lakehouse
USER 185:0

ENTRYPOINT ["/opt/hive/startHiveMetastore.sh"]
