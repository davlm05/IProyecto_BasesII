# =============================================================================
# E2-4, E2-5, E2-8 · Transformación de un lote en una publicación preparada
# =============================================================================
# Tarea "transformación Spark" del DAG. Lee un lote "committed", lo valida
# (cuarentena con motivo), deduplica, aplica la instantánea de dimensiones
# (SCD tipo 2) y reconstruye SOLO las particiones del hecho que el lote toca.
# Todo se escribe en _staging/<publicación>/: nada de lo visible cambia aquí.
#
# Carga inicial e incremental (E2-4) son el mismo código: el lote "initial"
# es la ventana (0, corte]; los siguientes empiezan exactamente en ese corte.
# Una cita que aparece en ambos se resuelve por versión: gana la mayor.
#
# Reproceso: con --batchID se puede volver a aplicar un lote ya publicado. Las
# versiones iguales o menores que las publicadas no se aplican y su
# instantánea de dimensiones no se compara, así el resultado no cambia (CA3).
import argparse
import shutil
import sys
import uuid
from datetime import datetime, timezone

from pyspark.sql import functions as F

from extraction.extractionSchema import (
    appointmentStatusesEntity,
    appointmentsEntity,
    clinicsEntity,
    professionalsEntity,
    servicesEntity,
    specialtiesEntity,
)
from jobs import warehouseControlStore as controlStore
from jobs.appointmentTransformation import (
    buildFactRows,
    buildQuarantineRows,
    classifyAppointments,
    readDimensionSnapshot,
    readRawEntity,
    readVerifiedManifest,
    rebuildAffectedPartitions,
    keepLatestVersionPerAppointment,
    selectAppliedFacts,
)
from jobs.dimensionBuilder import (
    buildClinicDimension,
    buildDateDimension,
    buildProfessionalDimension,
    buildServiceDimension,
)
from jobs.publishStagedPublication import recoverInterruptedPublication, simulateCrashIf
from jobs.warehouseCatalog import (
    dimClinicTable,
    dimDateTable,
    dimProfessionalTable,
    dimServiceTable,
    ensureWarehouseCatalog,
    factAppointmentTable,
    fileUri,
    quarantineTable,
)
from jobs.warehouseSettings import buildSparkSession, resolveWarehouseSource

failureInjectionPoints = ("afterFactStaging",)


def abandonUnpublishedPublication(control, sourceName: str) -> None:
    # CA4 · Una preparación interrumpida o no publicada nunca fue visible: se
    # descarta con su directorio y se vuelve a preparar desde lo publicado.
    active = controlStore.readActivePublication(control, sourceName)
    if active and active["status"] in ("staging", "staged", "validated"):
        controlStore.transitionPublication(control, active["publicationID"], active["status"], "abandoned",
                                           reason="Reemplazada por una nueva preparación")
        shutil.rmtree(active["stagingPath"], ignore_errors=True)


def runStage(sourceName: str, requestedBatchID: str | None, runLabel: str | None,
             injectFailureAt: str | None) -> int:
    source = resolveWarehouseSource(sourceName)
    startedAt = datetime.now(timezone.utc)
    control = controlStore.connectControlDatabase("stageBatchPublication")
    controlStore.ensureWarehouseControlSchema(control)
    controlStore.acquireWarehouseLock(control, sourceName)
    spark = buildSparkSession(f"stageBatchPublication-{sourceName}")
    ensureWarehouseCatalog(spark, source)
    recoverInterruptedPublication(spark, control, source)
    abandonUnpublishedPublication(control, sourceName)

    # E2-2 · Solo lotes "committed"; sin parámetro, el siguiente pendiente.
    if requestedBatchID:
        batch = controlStore.readCommittedBatch(control, sourceName, requestedBatchID)
        if batch is None:
            raise RuntimeError(f"El lote {requestedBatchID} no está confirmado para {sourceName}.")
    else:
        batch = controlStore.readNextPendingBatch(control, sourceName)
        if batch is None:
            controlStore.emitRunSummary("stage", {"sourceName": sourceName, "status": "nothingToStage"})
            return 0
    batchID = batch["batchID"]
    batchDirectory = source.batchDirectory / batchID
    manifest = readVerifiedManifest(batchDirectory)
    batchCutAt = datetime.fromisoformat(manifest["window"]["cutAt"])
    toChangeSequence = manifest["window"]["toChangeSequenceInclusive"]

    # §5 · La instantánea solo se compara si es posterior a la última aplicada.
    state = controlStore.readWarehouseState(control, sourceName)
    appliesDimensions = state is None or toChangeSequence > state["dimensionToChangeSequence"]
    previousCutAt = state["dimensionCutAt"] if state else None

    publicationID = f"{startedAt:%Y%m%dT%H%M%S%f}-{uuid.uuid4().hex[:8]}"
    stagingRoot = source.stagingDirectory / publicationID
    controlStore.registerPublicationStarted(control, {
        "publicationID": publicationID, "sourceName": sourceName, "batchID": batchID,
        "isReprocess": controlStore.isBatchPublished(control, sourceName, batchID),
        "batchToChangeSequence": toChangeSequence, "batchCutAt": batchCutAt,
        "stagingPath": str(stagingRoot), "runLabel": runLabel,
    })

    # -------------------------------------------------------------------------
    # Dimensiones: las publicadas, o reconstruidas con la instantánea del lote
    # -------------------------------------------------------------------------
    statuses = readDimensionSnapshot(spark, batchDirectory, appointmentStatusesEntity)
    statusCodes = [row["appointmentStatusPK"] for row in statuses.collect()]
    publishedClinic = spark.table(source.qualifiedName(dimClinicTable))
    publishedService = spark.table(source.qualifiedName(dimServiceTable))
    publishedProfessional = spark.table(source.qualifiedName(dimProfessionalTable))
    if appliesDimensions:
        specialties = readDimensionSnapshot(spark, batchDirectory, specialtiesEntity)
        dimClinic = buildClinicDimension(
            publishedClinic, readDimensionSnapshot(spark, batchDirectory, clinicsEntity)).cache()
        dimService = buildServiceDimension(
            publishedService, readDimensionSnapshot(spark, batchDirectory, servicesEntity), specialties).cache()
        dimProfessional = buildProfessionalDimension(
            publishedProfessional, readDimensionSnapshot(spark, batchDirectory, professionalsEntity),
            specialties, previousCutAt, batchID).cache()
    else:
        dimClinic, dimService, dimProfessional = publishedClinic, publishedService, publishedProfessional

    # -------------------------------------------------------------------------
    # E2-5 · Validación, cuarentena y deduplicación
    # -------------------------------------------------------------------------
    rawAppointments = readRawEntity(spark, batchDirectory, appointmentsEntity)
    classified = classifyAppointments(rawAppointments, statusCodes, dimClinic, dimProfessional, dimService).cache()
    quarantineRows = buildQuarantineRows(classified, batchID)
    validAppointments = classified.filter(F.col("rejectionReason").isNull())
    latestAppointments = keepLatestVersionPerAppointment(validAppointments)

    readCount = classified.count()
    rejectedCount = quarantineRows.count()
    validCount = latestAppointments.count()
    duplicateCount = readCount - rejectedCount - validCount

    # -------------------------------------------------------------------------
    # E2-8 · Hechos: versión aplicada y particiones afectadas
    # -------------------------------------------------------------------------
    factTable = spark.table(source.qualifiedName(factAppointmentTable))
    factColumns = factTable.columns
    incomingFacts = buildFactRows(latestAppointments, statuses, batchID)
    appliedFacts = selectAppliedFacts(incomingFacts, factTable, factColumns).cache()
    appliedCount = appliedFacts.count()
    monthRows = appliedFacts.select(F.col("scheduledMonth").alias("month")).union(
        appliedFacts.filter(F.col("publishedMonth").isNotNull()).select(F.col("publishedMonth").alias("month"))
    ).distinct().collect()
    affectedMonths = sorted(row["month"] for row in monthRows)

    items = []
    if affectedMonths:
        rebuilt = rebuildAffectedPartitions(factTable, appliedFacts, affectedMonths, factColumns)
        stagedFactPath = stagingRoot / factAppointmentTable
        (rebuilt.repartition("scheduledMonth").write.mode("overwrite")
         .partitionBy("scheduledMonth").parquet(fileUri(stagedFactPath)))
        stagedCounts = {row["scheduledMonth"]: row["count"] for row in
                        spark.read.parquet(fileUri(stagedFactPath)).groupBy("scheduledMonth").count().collect()}
        for month in affectedMonths:
            if stagedCounts.get(month, 0) > 0:
                items.append({"tableName": factAppointmentTable, "partitionValue": month, "action": "replace",
                              "expectedRowCount": stagedCounts[month],
                              "stagingPath": str(stagedFactPath / f"scheduledMonth={month}"),
                              "targetPath": str(source.tableDirectory(factAppointmentTable)
                                                / f"scheduledMonth={month}" / f"publication={publicationID}")})
            else:
                # Una partición que queda vacía porque su única cita cambió de mes.
                items.append({"tableName": factAppointmentTable, "partitionValue": month, "action": "drop",
                              "expectedRowCount": 0})
    simulateCrashIf(injectFailureAt == "afterFactStaging", "afterFactStaging")

    # E2-5 · La cuarentena del lote se reescribe completa: reprocesar no la duplica.
    if rejectedCount:
        stagedQuarantinePath = stagingRoot / quarantineTable / f"sourceBatchID={batchID}"
        quarantineRows.drop("sourceBatchID").coalesce(1).write.mode("overwrite").parquet(
            fileUri(stagedQuarantinePath))
        items.append({"tableName": quarantineTable, "partitionValue": batchID, "action": "replace",
                      "expectedRowCount": rejectedCount, "stagingPath": str(stagedQuarantinePath),
                      "targetPath": str(source.tableDirectory(quarantineTable) / f"sourceBatchID={batchID}"
                                        / f"publication={publicationID}")})

    # E2-8 · Dimensiones pequeñas: se publican completas, con SK estables.
    wholeTables = {}
    if appliesDimensions:
        wholeTables = {dimClinicTable: dimClinic, dimServiceTable: dimService,
                       dimProfessionalTable: dimProfessional}
    if spark.table(source.qualifiedName(dimDateTable)).limit(1).count() == 0:
        wholeTables[dimDateTable] = buildDateDimension(spark)
    for tableName, frame in wholeTables.items():
        stagedPath = stagingRoot / tableName
        frame.coalesce(1).write.mode("overwrite").parquet(fileUri(stagedPath))
        items.append({"tableName": tableName, "partitionValue": "", "action": "replace",
                      "expectedRowCount": spark.read.parquet(fileUri(stagedPath)).count(),
                      "stagingPath": str(stagedPath),
                      "targetPath": str(source.tableDirectory(tableName) / f"publication={publicationID}")})

    summary = {"appliesDimensions": appliesDimensions, "readCount": readCount, "rejectedCount": rejectedCount,
               "duplicateCount": duplicateCount, "validCount": validCount, "appliedCount": appliedCount,
               "affectedPartitions": affectedMonths}
    controlStore.registerPublicationStaged(control, publicationID, summary, items)
    controlStore.emitRunSummary("stage", {
        "sourceName": sourceName, "publicationID": publicationID, "batchID": batchID, **summary,
        "items": len(items), "elapsedSeconds": round((datetime.now(timezone.utc) - startedAt).total_seconds(), 3),
        "status": "staged"})
    spark.stop()
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Prepara la publicación de un lote (E2-4, E2-5, E2-8).")
    parser.add_argument("--sourceName", default="medicitasOltp")
    parser.add_argument("--batchID", help="Lote a (re)procesar; por defecto, el siguiente pendiente.")
    parser.add_argument("--runLabel", help="Identificador de la ejecución de Airflow, para el registro.")
    parser.add_argument("--injectFailureAt", choices=failureInjectionPoints)
    arguments = parser.parse_args()
    sys.exit(runStage(arguments.sourceName, arguments.batchID, arguments.runLabel, arguments.injectFailureAt))
