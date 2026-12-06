# =============================================================================
# E2-7 · Estrella Parquet catalogada en Hive Metastore
# =============================================================================
from pathlib import Path

from jobs.warehouseSettings import WarehouseSource

factAppointmentTable = "factAppointment"
dimClinicTable = "dimClinic"
dimServiceTable = "dimService"
dimProfessionalTable = "dimProfessional"
dimDateTable = "dimDate"
quarantineTable = "quarantineAppointment"
loadStatusTable = "warehouseLoadStatus"
queryGateTable = "queryGate"

factAppointmentColumns = """
    clinicID string, appointmentID string,
    clinicSK int, professionalSK int, serviceSK int,
    creationDateSK int, scheduledDateSK int, cancellationDateSK int, outcomeDateSK int,
    appointmentStatusCode string, appointmentStatusName string, isFinalStatus boolean,
    createdAtUtc timestamp, scheduledStartUtc timestamp, scheduledEndUtc timestamp,
    cancelledAtUtc timestamp, outcomeRecordedAtUtc timestamp,
    createdAtLocal timestamp, scheduledStartLocal timestamp,
    durationMinutes smallint, bookingLeadHours double,
    rescheduledToAppointmentID string, rescheduledFromAppointmentID string,
    sourceChangeSequence bigint, sourceBatchID string, loadedAtUtc timestamp,
    scheduledMonth string
"""

factRequiredColumns = (
    "clinicID", "appointmentID", "clinicSK", "professionalSK", "serviceSK", "creationDateSK",
    "scheduledDateSK", "appointmentStatusCode", "appointmentStatusName", "isFinalStatus", "createdAtUtc",
    "scheduledStartUtc", "scheduledEndUtc", "createdAtLocal", "scheduledStartLocal", "durationMinutes",
    "bookingLeadHours", "sourceChangeSequence", "sourceBatchID", "loadedAtUtc", "scheduledMonth",
)

dimClinicColumns = """
    clinicSK int, clinicID string, clinicCode string, clinicName string, timeZone string,
    isActive boolean, sourceUpdatedAtUtc timestamp
"""

dimServiceColumns = """
    serviceSK int, clinicID string, serviceID string, serviceName string,
    specialtyID string, specialtyCode string, specialtyName string,
    durationMinutes smallint, isActive boolean, sourceUpdatedAtUtc timestamp
"""

dimProfessionalColumns = """
    professionalSK int, clinicID string, professionalID string, versionNumber int,
    specialtyID string, specialtyCode string, specialtyName string,
    fullName string, isActive boolean,
    validFromUtc timestamp, validToUtc timestamp, isCurrentVersion boolean,
    changeDetectedBatchID string, sourceUpdatedAtUtc timestamp
"""

dimDateColumns = """
    dateSK int, fullDate date, year int, quarter int, month int, monthName string,
    yearMonth string, dayOfMonth int, dayOfWeek int, dayName string, isWeekend boolean
"""

quarantineColumns = """
    clinicID string, appointmentID string, professionalID string, serviceID string,
    appointmentStatusPK string, startAt string, endAt string, durationMinutes string,
    createdAt string, updatedAt string, cancelledAt string, outcomeRecordedAt string,
    rescheduledToAppointmentID string, changeSequence string,
    rejectionReason string, quarantinedAtUtc timestamp,
    sourceBatchID string
"""

loadStatusColumns = """
    lastPublicationID string, lastBatchID string, lastBatchCutAtUtc timestamp,
    lastToChangeSequence bigint, publishedAtUtc timestamp
"""

wholeTableColumns = {
    dimClinicTable: dimClinicColumns,
    dimServiceTable: dimServiceColumns,
    dimProfessionalTable: dimProfessionalColumns,
    dimDateTable: dimDateColumns,
    loadStatusTable: loadStatusColumns,
}

partitionedTables = {
    factAppointmentTable: (factAppointmentColumns, "scheduledMonth"),
    quarantineTable: (quarantineColumns, "sourceBatchID"),
}


def fileUri(path: Path) -> str:
    return f"file://{path.as_posix()}"


def queryGateDirectory(source: WarehouseSource, isOpen: bool) -> Path:
    return source.tableDirectory(queryGateTable) / ("open" if isOpen else "closed")


def ensureWarehouseCatalog(spark, source: WarehouseSource) -> None:
    """Crea base, tablas y compuerta si faltan. Idempotente y sin datos."""
    spark.sql(f"CREATE DATABASE IF NOT EXISTS {source.databaseName} "
              f"LOCATION '{fileUri(source.databaseDirectory)}'")
    for tableName, columns in wholeTableColumns.items():
        tableDirectory = source.tableDirectory(tableName) / "empty"
        tableDirectory.mkdir(parents=True, exist_ok=True)
        spark.sql(f"CREATE TABLE IF NOT EXISTS {source.qualifiedName(tableName)} ({columns}) "
                  f"USING parquet LOCATION '{fileUri(tableDirectory)}'")
    for tableName, (columns, partitionColumn) in partitionedTables.items():
        tableDirectory = source.tableDirectory(tableName)
        tableDirectory.mkdir(parents=True, exist_ok=True)
        spark.sql(f"CREATE TABLE IF NOT EXISTS {source.qualifiedName(tableName)} ({columns}) "
                  f"USING parquet PARTITIONED BY ({partitionColumn}) LOCATION '{fileUri(tableDirectory)}'")
    ensureQueryGate(spark, source)


# -----------------------------------------------------------------------------
# E2-8, CA4 · Compuerta de consultas durante publicación y recuperación
# -----------------------------------------------------------------------------
def ensureQueryGate(spark, source: WarehouseSource) -> None:
    from pyspark.sql import Row

    for isOpen in (True, False):
        gateDirectory = queryGateDirectory(source, isOpen)
        if not (gateDirectory / "_SUCCESS").exists():
            reason = "abierta" if isOpen else "publicación o recuperación en curso"
            (spark.createDataFrame([Row(isOpen=isOpen, reason=reason)], "isOpen boolean, reason string")
             .coalesce(1).write.mode("overwrite").parquet(fileUri(gateDirectory)))
    if not spark.catalog.tableExists(source.qualifiedName(queryGateTable)):
        spark.sql(f"CREATE TABLE {source.qualifiedName(queryGateTable)} (isOpen boolean, reason string) "
                  f"USING parquet LOCATION '{fileUri(queryGateDirectory(source, True))}'")


def setQueryGate(spark, source: WarehouseSource, isOpen: bool) -> None:
    spark.sql(f"ALTER TABLE {source.qualifiedName(queryGateTable)} "
              f"SET LOCATION '{fileUri(queryGateDirectory(source, isOpen))}'")

