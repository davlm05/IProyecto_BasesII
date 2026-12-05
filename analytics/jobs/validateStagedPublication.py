# =============================================================================
# E2-7, E2-8, §5 · Validación de lo preparado antes de sustituir lo visible
# =============================================================================
# Tarea "validación" del DAG. Hive Metastore no impone restricciones: aquí se
# comprueban sobre el estado que QUEDARÍA publicado (particiones no tocadas +
# lo preparado). Si una sola regla falla, la publicación pasa a "failed" y la
# tarea falla: nada se publica y el warehouse visible queda como estaba.
import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from pyspark.sql import DataFrame, Window
from pyspark.sql import functions as F

from jobs import warehouseControlStore as controlStore
from jobs.appointmentTransformation import appointmentKey
from jobs.publishStagedPublication import recoverInterruptedPublication
from jobs.warehouseCatalog import (
    dimClinicTable,
    dimDateTable,
    dimProfessionalTable,
    dimServiceTable,
    ensureWarehouseCatalog,
    factAppointmentTable,
    factRequiredColumns,
    fileUri,
)
from jobs.warehouseSettings import (
    buildSparkSession,
    firstVersionValidFrom,
    openVersionValidTo,
    resolveWarehouseSource,
)


def countDuplicates(frame: DataFrame, columns: list[str]) -> int:
    return frame.groupBy(*columns).count().filter("count > 1").count()


def countOrphans(facts: DataFrame, factColumn: str, dimension: DataFrame, dimensionColumn: str) -> int:
    keys = dimension.select(F.col(dimensionColumn).alias(factColumn))
    return facts.filter(F.col(factColumn).isNotNull()).join(keys, factColumn, "left_anti").count()


def collectProfessionalViolations(published: DataFrame, staged: DataFrame) -> dict[str, int]:
    """§5 · Invariantes del SCD tipo 2 sobre la dimensión que quedaría publicada."""
    businessKey = ["clinicID", "professionalID"]
    ordering = Window.partitionBy(*businessKey).orderBy("versionNumber")
    sequenced = (staged.withColumn("expectedVersion", F.row_number().over(ordering))
                 .withColumn("nextValidFrom", F.lead("validFromUtc").over(ordering)))
    openValidTo = F.lit(openVersionValidTo).cast("timestamp")
    preserved = published.alias("old").join(staged.alias("new"), "professionalSK", "left")
    return {
        "professionalSurrogateKeyDuplicated": countDuplicates(staged, ["professionalSK"]),
        "professionalVersionDuplicated": countDuplicates(staged, [*businessKey, "versionNumber"]),
        "professionalCurrentVersionNotUnique": staged.groupBy(*businessKey).agg(
            F.sum(F.col("isCurrentVersion").cast("int")).alias("currentVersions"))
            .filter("currentVersions <> 1").count(),
        "professionalVersionNumberGap": sequenced.filter("versionNumber <> expectedVersion").count(),
        "professionalEmptyValidity": staged.filter("validFromUtc >= validToUtc").count(),
        "professionalValidityGapOrOverlap": sequenced.filter(
            F.col("nextValidFrom").isNotNull() & (F.col("nextValidFrom") != F.col("validToUtc"))).count(),
        "professionalCurrentNotOpen": staged.filter(
            F.col("isCurrentVersion") != (F.col("validToUtc") == openValidTo)).count(),
        "professionalFirstVersionNotOpenStart": staged.filter(
            (F.col("versionNumber") == 1)
            & (F.col("validFromUtc") != F.lit(firstVersionValidFrom).cast("timestamp"))).count(),
        # Reconstruir no pierde versiones ni cambia sus claves ni su inicio.
        "professionalHistoryLost": preserved.filter(
            F.col("new.professionalID").isNull()
            | (F.col("new.professionalID") != F.col("old.professionalID"))
            | (F.col("new.versionNumber") != F.col("old.versionNumber"))
            | (F.col("new.validFromUtc") != F.col("old.validFromUtc"))).count(),
    }


def runValidation(sourceName: str) -> int:
    source = resolveWarehouseSource(sourceName)
    startedAt = datetime.now(timezone.utc)
    control = controlStore.connectControlDatabase("validateStagedPublication")
    controlStore.ensureWarehouseControlSchema(control)
    controlStore.acquireWarehouseLock(control, sourceName)
    spark = buildSparkSession(f"validateStagedPublication-{sourceName}")
    ensureWarehouseCatalog(spark, source)
    recoverInterruptedPublication(spark, control, source)

    publication = controlStore.readActivePublication(control, sourceName)
    if publication is None:
        controlStore.emitRunSummary("validate", {"sourceName": sourceName, "status": "nothingToValidate"})
        return 0
    if publication["status"] != "staged":
        raise RuntimeError(f"La publicación {publication['publicationID']} está en {publication['status']}.")
    items = controlStore.readPublicationItems(control, publication["publicationID"])
    violations: dict[str, int] = {}

    # Lo preparado coincide con lo que la transformación declaró.
    for item in items:
        if item["action"] == "replace":
            stagedRows = spark.read.parquet(fileUri(Path(item["stagingPath"]))).count()
            if stagedRows != item["expectedRowCount"]:
                violations[f"rowCountMismatch:{item['tableName']}:{item['partitionValue']}"] = \
                    abs(stagedRows - item["expectedRowCount"])

    def effectiveTable(tableName: str) -> DataFrame:
        stagedItem = next((item for item in items if item["tableName"] == tableName
                           and item["partitionValue"] == ""), None)
        if stagedItem:
            return spark.read.parquet(fileUri(Path(stagedItem["stagingPath"])))
        return spark.table(source.qualifiedName(tableName))

    dimClinic = effectiveTable(dimClinicTable)
    dimService = effectiveTable(dimServiceTable)
    dimProfessional = effectiveTable(dimProfessionalTable)
    dimDate = effectiveTable(dimDateTable)

    # -------------------------------------------------------------------------
    # E2-7, E2-8 · El hecho que quedaría visible
    # -------------------------------------------------------------------------
    publishedFacts = spark.table(source.qualifiedName(factAppointmentTable))
    factItems = [item for item in items if item["tableName"] == factAppointmentTable]
    affectedMonths = [item["partitionValue"] for item in factItems]
    resultingFacts = publishedFacts.filter(~F.col("scheduledMonth").isin(affectedMonths)) if affectedMonths \
        else publishedFacts
    for item in factItems:
        if item["action"] == "replace":
            stagedPartition = spark.read.parquet(fileUri(Path(item["stagingPath"]))).withColumn(
                "scheduledMonth", F.lit(item["partitionValue"]))
            resultingFacts = resultingFacts.unionByName(stagedPartition)
    resultingFacts = resultingFacts.cache()

    violations["factKeyDuplicated"] = countDuplicates(resultingFacts, appointmentKey)
    violations["factRequiredFieldNull"] = resultingFacts.filter(
        " OR ".join(f"{column} IS NULL" for column in factRequiredColumns)).count()
    violations["factWrongPartition"] = resultingFacts.filter(
        F.date_format("scheduledStartLocal", "yyyy-MM") != F.col("scheduledMonth")).count()
    # CA4 · Ninguna cita publicada desaparece, y ninguna versión retrocede.
    violations["factPublishedAppointmentLost"] = publishedFacts.select(*appointmentKey).join(
        resultingFacts.select(*appointmentKey), appointmentKey, "left_anti").count()
    violations["factVersionRegressed"] = publishedFacts.select(
        *appointmentKey, F.col("sourceChangeSequence").alias("publishedVersion")).join(
        resultingFacts, appointmentKey).filter("sourceChangeSequence < publishedVersion").count()
    violations["factOrphanClinic"] = countOrphans(resultingFacts, "clinicSK", dimClinic, "clinicSK")
    violations["factOrphanProfessional"] = countOrphans(resultingFacts, "professionalSK", dimProfessional,
                                                        "professionalSK")
    violations["factOrphanService"] = countOrphans(resultingFacts, "serviceSK", dimService, "serviceSK")
    for dateColumn in ("creationDateSK", "scheduledDateSK", "cancellationDateSK", "outcomeDateSK"):
        violations[f"factOrphan:{dateColumn}"] = countOrphans(resultingFacts, dateColumn, dimDate, "dateSK")

    # -------------------------------------------------------------------------
    # Dimensiones: unicidad de SK y de clave de negocio; SCD tipo 2
    # -------------------------------------------------------------------------
    violations["clinicSurrogateKeyDuplicated"] = countDuplicates(dimClinic, ["clinicSK"])
    violations["clinicBusinessKeyDuplicated"] = countDuplicates(dimClinic, ["clinicID"])
    violations["serviceSurrogateKeyDuplicated"] = countDuplicates(dimService, ["serviceSK"])
    violations["serviceBusinessKeyDuplicated"] = countDuplicates(dimService, ["clinicID", "serviceID"])
    violations["dateSurrogateKeyDuplicated"] = countDuplicates(dimDate, ["dateSK"])
    violations.update(collectProfessionalViolations(
        spark.table(source.qualifiedName(dimProfessionalTable)), dimProfessional))

    failed = {rule: count for rule, count in violations.items() if count}
    summary = {"sourceName": sourceName, "publicationID": publication["publicationID"],
               "batchID": publication["batchID"], "rulesChecked": len(violations), "violations": failed,
               "elapsedSeconds": round((datetime.now(timezone.utc) - startedAt).total_seconds(), 3)}
    if failed:
        controlStore.transitionPublication(control, publication["publicationID"], "staged", "failed",
                                           reason=f"Validación rechazada: {failed}")
        controlStore.emitRunSummary("validate", {**summary, "status": "failed"})
        spark.stop()
        return 1
    controlStore.transitionPublication(control, publication["publicationID"], "staged", "validated", "validatedAt")
    controlStore.emitRunSummary("validate", {**summary, "status": "validated"})
    spark.stop()
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Valida la publicación preparada del origen (E2-7, E2-8).")
    parser.add_argument("--sourceName", default="medicitasOltp")
    sys.exit(runValidation(parser.parse_args().sourceName))
