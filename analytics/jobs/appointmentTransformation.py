# =============================================================================
# E2-5, E2-8 · Lectura, validación, cuarentena, deduplicación y hechos
# =============================================================================
# Todo el trabajo es DataFrame de Spark: el driver solo lee el manifiesto y
# recoge listas pequeñas (meses afectados). Ningún bucle Python recorre citas.
import json
from pathlib import Path

from pyspark.sql import DataFrame, Window
from pyspark.sql import functions as F
from pyspark.sql.types import StringType, StructField, StructType

from extraction.extractAppointmentsBatch import computeFileSha256
from extraction.extractionSchema import (
    ExtractionEntity,
    appointmentsEntity,
    extractionEntities,
    extractionSchemaVersion,
    timestampSparkFormat,
)
from jobs.warehouseSettings import dateDimensionEnd, dateDimensionStart

appointmentKey = ["clinicID", "appointmentID"]


class BatchIntegrityError(RuntimeError):
    pass


# -----------------------------------------------------------------------------
# E2-3 · El lote se verifica contra su manifiesto antes de leerlo
# -----------------------------------------------------------------------------
def readVerifiedManifest(batchDirectory: Path) -> dict:
    manifest = json.loads((batchDirectory / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("status") != "completed":
        raise BatchIntegrityError(f"{batchDirectory.name}: manifiesto sin estado 'completed'")
    if manifest.get("extractionSchemaVersion") != extractionSchemaVersion:
        raise BatchIntegrityError(
            f"{batchDirectory.name}: esquema de extracción {manifest.get('extractionSchemaVersion')}, "
            f"el ETL espera {extractionSchemaVersion}")
    for entity in extractionEntities:
        declared = manifest["entities"][entity.name]
        if [column["name"] for column in declared["columns"]] != entity.columnNames():
            raise BatchIntegrityError(f"{batchDirectory.name}: columnas de {entity.name} distintas del esquema")
        digest = computeFileSha256(batchDirectory / declared["file"])
        if digest != declared["sha256"]:
            raise BatchIntegrityError(f"{batchDirectory.name}: SHA-256 de {declared['file']} no coincide")
    return manifest


def readRawEntity(spark, batchDirectory: Path, entity: ExtractionEntity) -> DataFrame:
    # E2-5 · Esquema explícito: todo se lee como texto y se tipa después, para
    # distinguir «vacío» de «mal formado» y poner cada caso en cuarentena.
    rawSchema = StructType([StructField(name, StringType(), True) for name in entity.columnNames()])
    frame = (spark.read.schema(rawSchema).option("header", True).option("mode", "FAILFAST")
             .option("encoding", "UTF-8").csv(f"file://{(batchDirectory / entity.fileName).as_posix()}"))
    return frame.select(*[F.when(F.trim(F.col(name)) == "", None).otherwise(F.col(name)).alias(name)
                          for name in entity.columnNames()])


def typeEntityColumns(rawFrame: DataFrame, entity: ExtractionEntity) -> DataFrame:
    typed = []
    for column in entity.columns:
        if column.sparkType == "timestamp":
            typed.append(F.to_timestamp(F.col(column.name), timestampSparkFormat).alias(column.name))
        elif column.sparkType == "boolean":
            typed.append(F.when(F.col(column.name) == "true", True)
                         .when(F.col(column.name) == "false", False).alias(column.name))
        else:
            typed.append(F.col(column.name).cast(column.sparkType).alias(column.name))
    return rawFrame.select(*typed)


def readDimensionSnapshot(spark, batchDirectory: Path, entity: ExtractionEntity) -> DataFrame:
    # Las instantáneas vienen de tablas con FK y NOT NULL en el OLTP y del
    # extractor que ya las validó; aquí solo se tipan.
    return typeEntityColumns(readRawEntity(spark, batchDirectory, entity), entity)


# -----------------------------------------------------------------------------
# E2-5, CA5 · Validación con motivo de rechazo
# -----------------------------------------------------------------------------
# Un solo motivo por fila: el primero en este orden (ConjuntoControl.md §3).
def classifyAppointments(rawAppointments: DataFrame, statusCodes: list[str], dimClinic: DataFrame,
                         dimProfessional: DataFrame, dimService: DataFrame) -> DataFrame:
    """Devuelve las citas tipadas con "rejectionReason" (nulo = válida) y las SK resueltas."""
    typedColumns = []
    formatChecks = []
    for column in appointmentsEntity.columns:
        rawName = f"raw_{column.name}"
        if column.sparkType == "timestamp":
            typedColumns.append(F.to_timestamp(F.col(rawName), timestampSparkFormat).alias(column.name))
        else:
            typedColumns.append(F.col(rawName).cast(column.sparkType).alias(column.name))
        if column.sparkType != "string":
            formatChecks.append((F.col(rawName).isNotNull() & F.col(column.name).isNull(),
                                 f"invalidFormat:{column.name}"))

    renamed = rawAppointments.select(*[F.col(name).alias(f"raw_{name}") for name in rawAppointments.columns])
    typed = renamed.select("*", *typedColumns)

    # E2-7 · Referencias contra las dimensiones vigentes del lote, siempre dentro
    # de la misma clínica: un servicio de otra clínica no existe aquí.
    clinics = dimClinic.select("clinicID", "clinicSK", "timeZone")
    services = dimService.select("clinicID", "serviceID", "serviceSK")
    professionalKeys = dimProfessional.select("clinicID", "professionalID").distinct() \
        .withColumn("hasProfessional", F.lit(True))
    # §5 · La versión del profesional vigente en el instante de la reserva.
    versions = dimProfessional.select(
        F.col("clinicID").alias("versionClinicID"), F.col("professionalID").alias("versionProfessionalID"),
        "professionalSK", "validFromUtc", "validToUtc")

    joined = (typed
              .join(F.broadcast(clinics), "clinicID", "left")
              .join(F.broadcast(services), ["clinicID", "serviceID"], "left")
              .join(F.broadcast(professionalKeys), ["clinicID", "professionalID"], "left")
              .join(F.broadcast(versions),
                    (F.col("versionClinicID") == F.col("clinicID"))
                    & (F.col("versionProfessionalID") == F.col("professionalID"))
                    & (F.col("createdAt") >= F.col("validFromUtc")) & (F.col("createdAt") < F.col("validToUtc")),
                    "left")
              .drop("versionClinicID", "versionProfessionalID", "validFromUtc", "validToUtc"))

    def isOutsideDateRange(name: str):
        day = F.to_date(F.col(name))
        return day.isNotNull() & ((day < F.lit(dateDimensionStart).cast("date"))
                                  | (day > F.lit(dateDimensionEnd).cast("date")))

    requiredChecks = [(F.col(f"raw_{column.name}").isNull(), f"missingRequiredField:{column.name}")
                      for column in appointmentsEntity.columns if not column.isNullable]
    businessChecks = [
        (~F.col("appointmentStatusPK").isin(statusCodes), "unknownStatus"),
        (F.col("endAt") <= F.col("startAt"), "invalidSchedule"),
        (isOutsideDateRange("startAt") | isOutsideDateRange("endAt") | isOutsideDateRange("createdAt")
         | isOutsideDateRange("cancelledAt") | isOutsideDateRange("outcomeRecordedAt"), "dateOutOfRange"),
        (F.col("clinicSK").isNull(), "missingClinic"),
        (F.col("hasProfessional").isNull(), "missingProfessional"),
        (F.col("serviceSK").isNull(), "missingService"),
        (F.col("professionalSK").isNull(), "professionalVersionNotFound"),
    ]
    reason = F.coalesce(*[F.when(condition, F.lit(label))
                          for condition, label in formatChecks + requiredChecks + businessChecks])
    return joined.withColumn("rejectionReason", reason).drop("hasProfessional")


def buildQuarantineRows(classified: DataFrame, batchID: str) -> DataFrame:
    return (classified.filter(F.col("rejectionReason").isNotNull())
            .select(*[F.col(f"raw_{name}").alias(name) for name in appointmentsEntity.columnNames()],
                    "rejectionReason", F.current_timestamp().alias("quarantinedAtUtc"),
                    F.lit(batchID).alias("sourceBatchID")))


# -----------------------------------------------------------------------------
# E2-5, E2-8, CA3 · Deduplicación dentro del lote
# -----------------------------------------------------------------------------
# Por cita gana la mayor "changeSequence". Una copia exacta o una versión
# menor dentro del mismo lote se descarta sin crear otro hecho.
def keepLatestVersionPerAppointment(validAppointments: DataFrame) -> DataFrame:
    ranking = Window.partitionBy(*appointmentKey).orderBy(F.col("changeSequence").desc(),
                                                          F.col("updatedAt").desc())
    return (validAppointments.withColumn("versionRank", F.row_number().over(ranking))
            .filter("versionRank = 1").drop("versionRank"))


# -----------------------------------------------------------------------------
# E2-7 · Filas del hecho (snapshot acumulativo)
# -----------------------------------------------------------------------------
def buildFactRows(latestAppointments: DataFrame, statuses: DataFrame, batchID: str) -> DataFrame:
    # E2-8 · Vínculo inverso de la reprogramación: la original y la nueva
    # llegan en el mismo lote (misma transacción en el OLTP).
    reschedulingLinks = latestAppointments.filter(F.col("rescheduledToAppointmentID").isNotNull()).select(
        "clinicID", F.col("rescheduledToAppointmentID").alias("appointmentID"),
        F.col("appointmentID").alias("derivedRescheduledFrom"))

    def localTime(name: str):
        # E2-5 · Hora de pared en la zona de la clínica (sesión en UTC).
        return F.from_utc_timestamp(F.col(name), F.col("timeZone"))

    def localDateKey(name: str):
        return F.date_format(localTime(name), "yyyyMMdd").cast("int")

    statusAttributes = statuses.select(F.col("appointmentStatusPK"),
                                       F.col("name").alias("appointmentStatusName"),
                                       F.col("isFinal").alias("isFinalStatus"))
    return (latestAppointments
            .join(reschedulingLinks, appointmentKey, "left")
            .join(F.broadcast(statusAttributes), "appointmentStatusPK", "left")
            .select(
                "clinicID", "appointmentID", "clinicSK", "professionalSK", "serviceSK",
                localDateKey("createdAt").alias("creationDateSK"),
                localDateKey("startAt").alias("scheduledDateSK"),
                localDateKey("cancelledAt").alias("cancellationDateSK"),
                localDateKey("outcomeRecordedAt").alias("outcomeDateSK"),
                F.col("appointmentStatusPK").alias("appointmentStatusCode"),
                "appointmentStatusName", "isFinalStatus",
                F.col("createdAt").alias("createdAtUtc"), F.col("startAt").alias("scheduledStartUtc"),
                F.col("endAt").alias("scheduledEndUtc"), F.col("cancelledAt").alias("cancelledAtUtc"),
                F.col("outcomeRecordedAt").alias("outcomeRecordedAtUtc"),
                localTime("createdAt").alias("createdAtLocal"),
                localTime("startAt").alias("scheduledStartLocal"),
                "durationMinutes",
                # E2-9d · Anticipación en horas entre creación y atención programada.
                ((F.unix_micros("startAt") - F.unix_micros("createdAt")) / F.lit(3_600_000_000.0))
                .alias("bookingLeadHours"),
                "rescheduledToAppointmentID", "derivedRescheduledFrom",
                F.col("changeSequence").alias("sourceChangeSequence"),
                F.lit(batchID).alias("sourceBatchID"),
                F.current_timestamp().alias("loadedAtUtc"),
                # E2-7 · Partición: mes de atención en la hora local de la clínica.
                F.date_format(localTime("startAt"), "yyyy-MM").alias("scheduledMonth"),
            ))


# -----------------------------------------------------------------------------
# E2-8 · Versión aplicada: solo una versión mayor reemplaza a la publicada
# -----------------------------------------------------------------------------
def selectAppliedFacts(incomingFacts: DataFrame, publishedFacts: DataFrame, factColumns: list[str]) -> DataFrame:
    published = publishedFacts.select(
        *appointmentKey, F.col("sourceChangeSequence").alias("publishedChangeSequence"),
        F.col("scheduledMonth").alias("publishedMonth"),
        F.col("rescheduledFromAppointmentID").alias("publishedRescheduledFrom"))
    return (incomingFacts.join(published, appointmentKey, "left")
            .filter(F.col("publishedChangeSequence").isNull()
                    | (F.col("sourceChangeSequence") > F.col("publishedChangeSequence")))
            # El vínculo inverso se conserva si el lote ya no trae la original.
            .withColumn("rescheduledFromAppointmentID",
                        F.coalesce("derivedRescheduledFrom", "publishedRescheduledFrom"))
            .select(*factColumns, "publishedMonth"))


def rebuildAffectedPartitions(publishedFacts: DataFrame, appliedFacts: DataFrame, affectedMonths: list[str],
                              factColumns: list[str]) -> DataFrame:
    # E2-8 · Contenido previo de cada partición afectada, menos las citas que el
    # lote reemplaza (estén donde estén), más sus versiones nuevas. Las citas
    # que no cambiaron se conservan tal cual; las demás particiones no se leen.
    untouched = (publishedFacts.filter(F.col("scheduledMonth").isin(affectedMonths))
                 .join(appliedFacts.select(*appointmentKey), appointmentKey, "left_anti"))
    return untouched.select(*factColumns).unionByName(appliedFacts.select(*factColumns))
