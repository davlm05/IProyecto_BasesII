# =============================================================================
# E2-2, E2-3 · Punto de control y registro de lotes (base analyticsControl)
# =============================================================================
# Toda escritura de estado pasa por aquí. La regla que sostiene E2-2 está en
# commitBatchAndAdvanceCheckpoint: el lote pasa a "committed" y el punto de
# control avanza en UNA transacción, y solo si el punto de control sigue donde
# empezó la ventana; un extractor atrasado o duplicado no puede retrocederlo ni
# saltarse cambios.
import os
from pathlib import Path

import psycopg

oltpSourceName = "medicitasOltp"

# Clave del candado consultivo que impide dos extracciones simultáneas (E2-6).
extractionAdvisoryLockKey = 2_026_000_001


class ExtractionAlreadyRunningError(RuntimeError):
    pass


class CheckpointMovedError(RuntimeError):
    pass


def connectControlDatabase() -> psycopg.Connection:
    return psycopg.connect(
        host=os.environ.get("ANALYTICS_CONTROL_DB_HOST", "analyticsMetadataDB"),
        port=int(os.environ.get("ANALYTICS_CONTROL_DB_PORT", "5432")),
        dbname="analyticsControl",
        user="analyticsPipelineService",
        password=os.environ["ANALYTICS_CONTROL_DB_PASSWORD"],
        autocommit=True,
        application_name="extractAppointmentsBatch",
    )


def ensureControlSchema(connection: psycopg.Connection) -> None:
    schemaPath = Path(__file__).with_name("controlSchema.sql")
    with connection.transaction():
        connection.execute(schemaPath.read_text(encoding="utf-8"))


def acquireExtractionLock(connection: psycopg.Connection) -> None:
    # E2-6 · Candado de sesión: se libera solo al cerrar la conexión, también
    # si el proceso muere. No espera: una segunda ejecución falla de inmediato.
    isAcquired = connection.execute(
        "SELECT pg_try_advisory_lock(%s)", (extractionAdvisoryLockKey,)
    ).fetchone()[0]
    if not isAcquired:
        raise ExtractionAlreadyRunningError("Ya hay una extracción en curso; se rechaza la ejecución solapada.")


def readLastChangeSequence(connection: psycopg.Connection) -> int:
    row = connection.execute(
        'SELECT "lastChangeSequence" FROM "extractionCheckpoints" WHERE "sourceName" = %s',
        (oltpSourceName,),
    ).fetchone()
    return row[0] if row else 0


def registerBatchStarted(connection: psycopg.Connection, batchID: str, batchKind: str,
                         fromChangeSequence: int) -> None:
    connection.execute(
        'INSERT INTO "extractionBatches" '
        '("batchID", "sourceName", "batchKind", "fromChangeSequenceExclusive", "status") '
        "VALUES (%s, %s, %s, %s, 'started')",
        (batchID, oltpSourceName, batchKind, fromChangeSequence),
    )


def registerBatchWritten(connection: psycopg.Connection, batchID: str, toChangeSequence: int,
                         appointmentCount: int, batchPath: str, manifestSha256: str,
                         writePauseMilliseconds: int) -> None:
    connection.execute(
        'UPDATE "extractionBatches" SET "status" = \'written\', "toChangeSequenceInclusive" = %s, '
        '"appointmentCount" = %s, "batchPath" = %s, "manifestSha256" = %s, '
        '"writePauseMilliseconds" = %s WHERE "batchID" = %s AND "status" = \'started\'',
        (toChangeSequence, appointmentCount, batchPath, manifestSha256, writePauseMilliseconds, batchID),
    )


def commitBatchAndAdvanceCheckpoint(connection: psycopg.Connection, batchID: str,
                                    fromChangeSequence: int, toChangeSequence: int) -> None:
    # E2-2 · Única transacción que vuelve un lote visible para el ETL y mueve
    # el punto de control. El UPDATE condicionado al valor previo es un
    # control optimista: si otro proceso lo movió, no se avanza nada.
    with connection.transaction():
        connection.execute(
            'INSERT INTO "extractionCheckpoints" ("sourceName", "lastChangeSequence", "lastBatchID") '
            "VALUES (%s, 0, 'none') ON CONFLICT (\"sourceName\") DO NOTHING",
            (oltpSourceName,),
        )
        advanced = connection.execute(
            'UPDATE "extractionCheckpoints" SET "lastChangeSequence" = %s, "lastBatchID" = %s, '
            '"updatedAt" = now() WHERE "sourceName" = %s AND "lastChangeSequence" = %s',
            (toChangeSequence, batchID, oltpSourceName, fromChangeSequence),
        ).rowcount
        if advanced != 1:
            raise CheckpointMovedError(
                f"El punto de control ya no está en {fromChangeSequence}; el lote {batchID} no se confirma."
            )
        connection.execute(
            'UPDATE "extractionBatches" SET "status" = \'committed\', "finishedAt" = now() '
            "WHERE \"batchID\" = %s AND \"status\" = 'written'",
            (batchID,),
        )


def markBatchTerminal(connection: psycopg.Connection, batchID: str, status: str, reason: str) -> None:
    connection.execute(
        'UPDATE "extractionBatches" SET "status" = %s, "failureReason" = %s, "finishedAt" = now() '
        "WHERE \"batchID\" = %s AND \"status\" IN ('started', 'written')",
        (status, reason[:2000], batchID),
    )


def listInterruptedBatches(connection: psycopg.Connection) -> list[dict]:
    cursor = connection.execute(
        'SELECT "batchID", "status", "fromChangeSequenceExclusive", "toChangeSequenceInclusive", '
        '"manifestSha256" FROM "extractionBatches" '
        "WHERE \"sourceName\" = %s AND \"status\" IN ('started', 'written') ORDER BY \"startedAt\"",
        (oltpSourceName,),
    )
    columnNames = [column.name for column in cursor.description]
    return [dict(zip(columnNames, row)) for row in cursor.fetchall()]
