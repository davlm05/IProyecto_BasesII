# =============================================================================
# E2-6 · Consulta y registro de analyticsControl para el DAG
# =============================================================================
import json
import os
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


def connectControlDatabase() -> psycopg.Connection:
    return psycopg.connect(
        host=os.environ.get("ANALYTICS_CONTROL_DB_HOST", "analyticsMetadataDB"),
        port=int(os.environ.get("ANALYTICS_CONTROL_DB_PORT", "5432")),
        dbname="analyticsControl",
        user="analyticsPipelineService",
        password=os.environ["ANALYTICS_CONTROL_DB_PASSWORD"],
        autocommit=True,
        application_name="medicitasWarehousePipeline",
        row_factory=dict_row,
    )


# -----------------------------------------------------------------------------
# E2-6 · Reprocesar un periodo = reaplicar los lotes confirmados de ese periodo
# -----------------------------------------------------------------------------
def listCommittedBatchesInPeriod(sourceName: str, periodStart: str, periodEnd: str) -> list[str]:
    startAt = datetime.combine(date.fromisoformat(periodStart), time.min, tzinfo=timezone.utc)
    endAt = datetime.combine(date.fromisoformat(periodEnd), time.min, tzinfo=timezone.utc) + timedelta(days=1)
    if endAt <= startAt:
        raise ValueError(f"Periodo vacío o invertido: {periodStart} a {periodEnd}")
    with connectControlDatabase() as connection:
        rows = connection.execute(
            'SELECT "batchID" FROM "extractionBatches" WHERE "sourceName" = %s AND "status" = \'committed\' '
            'AND "startedAt" >= %s AND "startedAt" < %s ORDER BY "toChangeSequenceInclusive", "startedAt"',
            (sourceName, startAt, endAt),
        ).fetchall()
    return [row["batchID"] for row in rows]


def readPublicationStatuses(publicationIDs: list[str]) -> dict[str, str]:
    if not publicationIDs:
        return {}
    with connectControlDatabase() as connection:
        rows = connection.execute(
            'SELECT "publicationID", "status" FROM "warehousePublications" WHERE "publicationID" = ANY(%s)',
            (publicationIDs,),
        ).fetchall()
    return {row["publicationID"]: row["status"] for row in rows}


def recordPipelineRun(record: dict) -> None:
    columns = ["runID", "dagID", "runType", "sourceName", "runMode", "requestedBatchID", "extractedBatchID",
               "extractedAppointmentCount", "batchIDs", "publicationIDs", "readCount", "validCount",
               "rejectedCount", "duplicateCount", "appliedCount", "affectedPartitions", "taskStates",
               "taskSeconds", "status", "failureReason", "startedAt", "details"]
    jsonColumns = {"taskStates", "taskSeconds", "details"}
    values = [Jsonb(json.loads(json.dumps(record[column], default=str))) if column in jsonColumns
              else record[column] for column in columns]
    quotedColumns = ", ".join(f'"{column}"' for column in columns)
    updates = ", ".join(f'"{column}" = EXCLUDED."{column}"' for column in columns if column != "runID")
    schemaSql = Path(__file__).with_name("pipelineRunSchema.sql").read_text(encoding="utf-8")
    with connectControlDatabase() as connection:
        with connection.transaction():
            connection.execute(schemaSql)
            connection.execute(
                f'INSERT INTO "pipelineRuns" ({quotedColumns}, "finishedAt") '
                f'VALUES ({", ".join(["%s"] * len(columns))}, now()) '
                f'ON CONFLICT ("runID") DO UPDATE SET {updates}, "finishedAt" = now()',
                values,
            )
