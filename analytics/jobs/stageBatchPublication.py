# =============================================================================
# E2-4, E2-5, E2-8 · Transformación de uno o varios lotes en una publicación
# =============================================================================
import shutil
import sys
import uuid
from datetime import datetime, timezone

from pyspark.sql import functions as F

from extraction.extractionSchema import (
    appointmentStatusesEntity,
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
    keepLatestVersionPerAppointment,
    readBatchRangeAppointments,
    readDimensionSnapshot,
    readVerifiedManifest,
    rebuildAffectedPartitions,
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
    active = controlStore.readActivePublication(control, sourceName)
    if active and active["status"] in ("staging", "staged", "validated"):
        controlStore.transitionPublication(control, active["publicationID"], active["status"], "abandoned",
                                           reason="Reemplazada por una nueva preparación")
        shutil.rmtree(active["stagingPath"], ignore_errors=True)


def applyDimensionSnapshots(spark, source, batchRange: list[dict], state: dict | None):
    """§5 · Aplica en orden la instantánea de cada lote posterior a la última aplicada.

    Cada instantánea se compara con la dimensión que dejó la anterior y usa el
    corte del lote anterior aplicado como cota de inicio de vigencia, igual que
    si los lotes se publicaran de a uno: así ninguna versión intermedia del
    profesional se pierde. Las dimensiones son pequeñas; tras cada paso se
    reducen a una partición y se trunca el linaje (localCheckpoint): cada paso
    une lo existente con lo nuevo y, sin el coalesce, el número de particiones
    se duplicaba por lote (32 lotes → 65 536 tareas por etapa, medido).
    Devuelve (clínica, servicio, profesional, ¿se aplicó alguna?).
    """
    dimClinic = spark.table(source.qualifiedName(dimClinicTable))
    dimService = spark.table(source.qualifiedName(dimServiceTable))
    dimProfessional = spark.table(source.qualifiedName(dimProfessionalTable))
    previousCutAt = state["dimensionCutAt"] if state else None
    appliesDimensions = False
    for batch in batchRange:
        if state is not None and batch["toChangeSequence"] <= state["dimensionToChangeSequence"]:
            continue
        batchDirectory = batch["directory"]
        specialties = readDimensionSnapshot(spark, batchDirectory, specialtiesEntity)
        dimClinic = buildClinicDimension(
            dimClinic, readDimensionSnapshot(spark, batchDirectory, clinicsEntity)).coalesce(1).localCheckpoint()
        dimService = buildServiceDimension(
            dimService, readDimensionSnapshot(spark, batchDirectory, servicesEntity), specialties).coalesce(1).localCheckpoint()
        dimProfessional = buildProfessionalDimension(
            dimProfessional, readDimensionSnapshot(spark, batchDirectory, professionalsEntity),
            specialties, previousCutAt, batch["batchID"]).coalesce(1).localCheckpoint()
        previousCutAt = batch["cutAt"]
        appliesDimensions = True
    return dimClinic, dimService, dimProfessional, appliesDimensions


def runStage(sourceName: str, requestedBatchID: str | None, maximumBatches: int, runLabel: str | None,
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

    if requestedBatchID:
        batch = controlStore.readCommittedBatch(control, sourceName, requestedBatchID)
        if batch is None:
            raise RuntimeError(f"El lote {requestedBatchID} no está confirmado para {sourceName}.")
        selectedBatches = [batch]
    else:
        selectedBatches = controlStore.readPendingBatches(control, sourceName, maximumBatches)
        if not selectedBatches:
            controlStore.emitRunSummary("stage", {"sourceName": sourceName, "batchIDs": [], "batchCount": 0,
                                                  "status": "nothingToStage"})
            spark.stop()
            return 0

    batchRange = []
    for batch in selectedBatches:
        directory = source.batchDirectory / batch["batchID"]
        manifest = readVerifiedManifest(directory)
        batchRange.append({"batchID": batch["batchID"], "directory": directory,
                           "toChangeSequence": manifest["window"]["toChangeSequenceInclusive"],
                           "cutAt": datetime.fromisoformat(manifest["window"]["cutAt"])})
    batchIDs = [batch["batchID"] for batch in batchRange]
    lastBatch = batchRange[-1]

    publicationID = f"{startedAt:%Y%m%dT%H%M%S%f}-{uuid.uuid4().hex[:8]}"
    stagingRoot = source.stagingDirectory / publicationID
    controlStore.registerPublicationStarted(control, {
        "publicationID": publicationID, "sourceName": sourceName, "batchID": lastBatch["batchID"],
        "batchIDs": batchIDs,
        "isReprocess": any(controlStore.isBatchPublished(control, sourceName, batchID) for batchID in batchIDs),
        "batchToChangeSequence": lastBatch["toChangeSequence"], "batchCutAt": lastBatch["cutAt"],
        "stagingPath": str(stagingRoot), "runLabel": runLabel,
    })

    # -------------------------------------------------------------------------
    # §5 · Dimensiones: las publicadas + las instantáneas del rango, en orden
    # -------------------------------------------------------------------------
    state = controlStore.readWarehouseState(control, sourceName)
    dimClinic, dimService, dimProfessional, appliesDimensions = applyDimensionSnapshots(
        spark, source, batchRange, state)
    # Catálogo estático de estados: el del lote más nuevo del rango.
    statuses = readDimensionSnapshot(spark, lastBatch["directory"], appointmentStatusesEntity)
    statusCodes = [row["appointmentStatusPK"] for row in statuses.collect()]

    # -------------------------------------------------------------------------
    # E2-5 · Validación, cuarentena y deduplicación sobre la unión del rango
    # -------------------------------------------------------------------------
    rawAppointments = readBatchRangeAppointments(spark, [batch["directory"] for batch in batchRange])
    classified = classifyAppointments(rawAppointments, statusCodes, dimClinic, dimProfessional, dimService).cache()
    quarantineRows = buildQuarantineRows(classified).cache()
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
    incomingFacts = buildFactRows(latestAppointments, statuses)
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
                items.append({"tableName": factAppointmentTable, "partitionValue": month, "action": "drop",
                              "expectedRowCount": 0})
    simulateCrashIf(injectFailureAt == "afterFactStaging", "afterFactStaging")

    if rejectedCount:
        stagedQuarantineRoot = stagingRoot / quarantineTable
        (quarantineRows.repartition("sourceBatchID").write.mode("overwrite")
         .partitionBy("sourceBatchID").parquet(fileUri(stagedQuarantineRoot)))
        rejectedByBatch = {row["sourceBatchID"]: row["count"] for row in
                           quarantineRows.groupBy("sourceBatchID").count().collect()}
        for batchID in batchIDs:
            if rejectedByBatch.get(batchID):
                items.append({"tableName": quarantineTable, "partitionValue": batchID, "action": "replace",
                              "expectedRowCount": rejectedByBatch[batchID],
                              "stagingPath": str(stagedQuarantineRoot / f"sourceBatchID={batchID}"),
                              "targetPath": str(source.tableDirectory(quarantineTable) / f"sourceBatchID={batchID}"
                                                / f"publication={publicationID}")})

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
        "sourceName": sourceName, "publicationID": publicationID, "batchID": lastBatch["batchID"],
        "batchIDs": batchIDs, "batchCount": len(batchIDs), **summary, "items": len(items),
        "elapsedSeconds": round((datetime.now(timezone.utc) - startedAt).total_seconds(), 3),
        "status": "staged"})
    spark.stop()
    return 0


def parsePositiveInteger(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("debe ser un entero >= 1")
    return value


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Prepara la publicación de uno o varios lotes (E2-4, E2-5, E2-8).")
    parser.add_argument("--sourceName", default="medicitasOltp")
    parser.add_argument("--batchID", help="Lote a (re)procesar; por defecto, los siguientes pendientes.")
    parser.add_argument("--maxBatches", type=parsePositiveInteger, default=1,
                        help="Máximo de lotes pendientes consecutivos por publicación (por defecto 1).")
    parser.add_argument("--runLabel", help="Identificador de la ejecución de Airflow, para el registro.")
    parser.add_argument("--injectFailureAt", choices=failureInjectionPoints)
    arguments = parser.parse_args()
    if arguments.batchID and arguments.maxBatches > 1:
        parser.error("--batchID reprocesa un solo lote: no se combina con --maxBatches > 1.")
    sys.exit(runStage(arguments.sourceName, arguments.batchID, arguments.maxBatches, arguments.runLabel,
                      arguments.injectFailureAt))
