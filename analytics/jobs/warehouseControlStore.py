# =============================================================================
# E2-2, E2-6, E2-8 · Estado de aplicación al warehouse (base analyticsControl)
# =============================================================================
# Toda transición de una publicación pasa por aquí. Las dos reglas que
# sostienen la pregunta rectora:
#   - una publicación solo se vuelve visible si se preparó y validó completa;
#   - el estado de dimensiones avanza en la MISMA transacción que marca la
#     publicación como publicada, así no puede quedar uno sin el otro.
import json
import os
from datetime import datetime
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

# E2-6 · Candado consultivo por origen: dos tareas del warehouse no se solapan.
warehouseAdvisoryLockBase = 2_026_000_100

activeStatuses = ("staging", "staged", "validated", "publishing")


class WarehouseConcurrencyError(RuntimeError):
    pass


def connectControlDatabase(applicationName: str) -> psycopg.Connection:
    return psycopg.connect(
        host=os.environ.get("ANALYTICS_CONTROL_DB_HOST", "analyticsMetadataDB"),
        port=int(os.environ.get("ANALYTICS_CONTROL_DB_PORT", "5432")),
        dbname="analyticsControl",
        user="analyticsPipelineService",
        password=os.environ["ANALYTICS_CONTROL_DB_PASSWORD"],
        autocommit=True,
        application_name=applicationName,
        row_factory=dict_row,
    )


def ensureWarehouseControlSchema(connection: psycopg.Connection) -> None:
    schemaPath = Path(__file__).with_name("warehouseControlSchema.sql")
    with connection.transaction():
        connection.execute(schemaPath.read_text(encoding="utf-8"))


def acquireWarehouseLock(connection: psycopg.Connection, sourceName: str) -> None:
    lockKey = warehouseAdvisoryLockBase + sum(sourceName.encode())
    if not connection.execute("SELECT pg_try_advisory_lock(%s) AS acquired", (lockKey,)).fetchone()["acquired"]:
        raise WarehouseConcurrencyError(f"Ya hay una tarea del warehouse en curso para {sourceName}.")


# -----------------------------------------------------------------------------
# Lotes candidatos (E2-2: el ETL solo lee lotes "committed")
# -----------------------------------------------------------------------------
def readCommittedBatch(connection: psycopg.Connection, sourceName: str, batchID: str) -> dict | None:
    return connection.execute(
        'SELECT "batchID", "toChangeSequenceInclusive", "batchPath" FROM "extractionBatches" '
        "WHERE \"sourceName\" = %s AND \"batchID\" = %s AND \"status\" = 'committed'",
        (sourceName, batchID),
    ).fetchone()


def readNextPendingBatch(connection: psycopg.Connection, sourceName: str) -> dict | None:
    # Orden de corte: los lotes se aplican en el orden en que se extrajeron.
    return connection.execute(
        'SELECT b."batchID", b."toChangeSequenceInclusive", b."batchPath" FROM "extractionBatches" b '
        "WHERE b.\"sourceName\" = %s AND b.\"status\" = 'committed' AND NOT EXISTS ("
        '  SELECT 1 FROM "warehousePublications" p WHERE p."batchID" = b."batchID" '
        "  AND p.\"sourceName\" = b.\"sourceName\" AND p.\"status\" = 'published') "
        'ORDER BY b."toChangeSequenceInclusive", b."startedAt" LIMIT 1',
        (sourceName,),
    ).fetchone()


def isBatchPublished(connection: psycopg.Connection, sourceName: str, batchID: str) -> bool:
    return connection.execute(
        'SELECT EXISTS (SELECT 1 FROM "warehousePublications" WHERE "sourceName" = %s '
        "AND \"batchID\" = %s AND \"status\" = 'published') AS published",
        (sourceName, batchID),
    ).fetchone()["published"]


# -----------------------------------------------------------------------------
# Publicaciones
# -----------------------------------------------------------------------------
def readActivePublication(connection: psycopg.Connection, sourceName: str) -> dict | None:
    return connection.execute(
        'SELECT * FROM "warehousePublications" WHERE "sourceName" = %s AND "status" = ANY(%s)',
        (sourceName, list(activeStatuses)),
    ).fetchone()


def readPublication(connection: psycopg.Connection, publicationID: str) -> dict:
    return connection.execute(
        'SELECT * FROM "warehousePublications" WHERE "publicationID" = %s', (publicationID,)
    ).fetchone()


def readPublicationItems(connection: psycopg.Connection, publicationID: str) -> list[dict]:
    return connection.execute(
        'SELECT * FROM "warehousePublicationItems" WHERE "publicationID" = %s '
        'ORDER BY "tableName", "partitionValue"',
        (publicationID,),
    ).fetchall()


def readWarehouseState(connection: psycopg.Connection, sourceName: str) -> dict | None:
    return connection.execute(
        'SELECT * FROM "warehouseState" WHERE "sourceName" = %s', (sourceName,)
    ).fetchone()


def registerPublicationStarted(connection: psycopg.Connection, publication: dict) -> None:
    connection.execute(
        'INSERT INTO "warehousePublications" ("publicationID", "sourceName", "batchID", "isReprocess", '
        '"status", "batchToChangeSequence", "batchCutAt", "stagingPath", "runLabel") '
        "VALUES (%(publicationID)s, %(sourceName)s, %(batchID)s, %(isReprocess)s, 'staging', "
        "%(batchToChangeSequence)s, %(batchCutAt)s, %(stagingPath)s, %(runLabel)s)",
        publication,
    )


def registerPublicationStaged(connection: psycopg.Connection, publicationID: str, summary: dict,
                              items: list[dict]) -> None:
    # La lista de particiones y el paso a "staged" van juntos: no existe una
    # publicación preparada sin su registro completo de particiones.
    with connection.transaction():
        for item in items:
            connection.execute(
                'INSERT INTO "warehousePublicationItems" ("publicationID", "tableName", "partitionValue", '
                '"action", "expectedRowCount", "stagingPath", "targetPath") '
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (publicationID, item["tableName"], item["partitionValue"], item["action"],
                 item["expectedRowCount"], item.get("stagingPath"), item.get("targetPath")),
            )
        connection.execute(
            'UPDATE "warehousePublications" SET "status" = \'staged\', "stagedAt" = now(), '
            '"appliesDimensions" = %s, "readCount" = %s, "rejectedCount" = %s, "duplicateCount" = %s, '
            '"validCount" = %s, "appliedCount" = %s, "affectedPartitions" = %s '
            "WHERE \"publicationID\" = %s AND \"status\" = 'staging'",
            (summary["appliesDimensions"], summary["readCount"], summary["rejectedCount"],
             summary["duplicateCount"], summary["validCount"], summary["appliedCount"],
             summary["affectedPartitions"], publicationID),
        )


def transitionPublication(connection: psycopg.Connection, publicationID: str, fromStatus: str,
                          toStatus: str, timestampColumn: str | None = None, reason: str | None = None) -> None:
    timestampAssignment = f', "{timestampColumn}" = now()' if timestampColumn else ""
    changed = connection.execute(
        f'UPDATE "warehousePublications" SET "status" = %s, "failureReason" = coalesce(%s, "failureReason")'
        f'{timestampAssignment} WHERE "publicationID" = %s AND "status" = %s',
        (toStatus, reason[:2000] if reason else None, publicationID, fromStatus),
    ).rowcount
    if changed != 1:
        raise WarehouseConcurrencyError(
            f"La publicación {publicationID} no estaba en {fromStatus}; no pasa a {toStatus}.")


def markItemCompleted(connection: psycopg.Connection, publicationID: str, tableName: str,
                      partitionValue: str) -> None:
    connection.execute(
        'UPDATE "warehousePublicationItems" SET "status" = \'completed\', "completedAt" = now() '
        'WHERE "publicationID" = %s AND "tableName" = %s AND "partitionValue" = %s',
        (publicationID, tableName, partitionValue),
    )


def completePublication(connection: psycopg.Connection, publication: dict) -> None:
    # E2-8 · Publicación y estado de dimensiones en una sola transacción.
    with connection.transaction():
        transitionPublication(connection, publication["publicationID"], "publishing", "published", "publishedAt")
        if publication["appliesDimensions"]:
            connection.execute(
                'INSERT INTO "warehouseState" ("sourceName", "dimensionToChangeSequence", "dimensionCutAt", '
                '"dimensionBatchID", "lastPublicationID") VALUES (%s, %s, %s, %s, %s) '
                'ON CONFLICT ("sourceName") DO UPDATE SET "dimensionToChangeSequence" = EXCLUDED."dimensionToChangeSequence", '
                '"dimensionCutAt" = EXCLUDED."dimensionCutAt", "dimensionBatchID" = EXCLUDED."dimensionBatchID", '
                '"lastPublicationID" = EXCLUDED."lastPublicationID", "updatedAt" = now()',
                (publication["sourceName"], publication["batchToChangeSequence"], publication["batchCutAt"],
                 publication["batchID"], publication["publicationID"]),
            )
        else:
            connection.execute(
                'UPDATE "warehouseState" SET "lastPublicationID" = %s, "updatedAt" = now() WHERE "sourceName" = %s',
                (publication["publicationID"], publication["sourceName"]),
            )


def emitRunSummary(stage: str, payload: dict) -> None:
    """E2-6 · Una línea JSON por tarea: leídos, válidos, rechazados, aplicados, tiempos y estado."""
    def serialize(value):
        return value.isoformat() if isinstance(value, datetime) else str(value)
    print(f"warehouseRunSummary {json.dumps({'stage': stage, **payload}, default=serialize, ensure_ascii=False)}",
          flush=True)
