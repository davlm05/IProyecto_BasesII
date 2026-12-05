# =============================================================================
# E2-7, E2-8, §5 · Dimensiones con claves sustitutas estables
# =============================================================================
# Las dimensiones se reconstruyen completas a partir de la versión publicada y
# la instantánea del lote. Nunca se regeneran desde cero: una clave sustituta
# ya asignada se conserva, y las nuevas son max(SK) + row_number() en orden de
# clave de negocio, así repetir el lote produce exactamente las mismas claves.
from pyspark.sql import DataFrame, Window
from pyspark.sql import functions as F

from jobs.warehouseSettings import (
    dateDimensionEnd,
    dateDimensionStart,
    firstVersionValidFrom,
    openVersionValidTo,
)


def assignNewSurrogateKeys(newRows: DataFrame, existing: DataFrame, keyColumn: str,
                           orderColumns: list[str]) -> DataFrame:
    """Numera filas nuevas a continuación del máximo publicado, en orden determinista."""
    maximumKey = existing.agg(F.coalesce(F.max(keyColumn), F.lit(0)).alias("maximumKey"))
    ordering = Window.orderBy(*orderColumns)
    return (newRows.crossJoin(maximumKey)
            .withColumn(keyColumn, (F.col("maximumKey") + F.row_number().over(ordering)).cast("int"))
            .drop("maximumKey"))


# -----------------------------------------------------------------------------
# SCD tipo 1 · clínica y servicio
# -----------------------------------------------------------------------------
def buildClinicDimension(currentDimension: DataFrame, clinicsSnapshot: DataFrame) -> DataFrame:
    snapshot = clinicsSnapshot.select(
        "clinicID", F.col("code").alias("clinicCode"), F.col("name").alias("clinicName"), "timeZone",
        "isActive", F.col("updatedAt").alias("sourceUpdatedAtUtc"))
    return mergeTypeOneDimension(currentDimension, snapshot, "clinicSK", ["clinicID"])


def buildServiceDimension(currentDimension: DataFrame, servicesSnapshot: DataFrame,
                          specialtiesSnapshot: DataFrame) -> DataFrame:
    snapshot = (servicesSnapshot.join(specialtiesSnapshot.select(
                    "specialtyID", F.col("code").alias("specialtyCode"), F.col("name").alias("specialtyName")),
                    "specialtyID", "left")
                .select("clinicID", "serviceID", F.col("name").alias("serviceName"), "specialtyID",
                        "specialtyCode", "specialtyName", "durationMinutes", "isActive",
                        F.col("updatedAt").alias("sourceUpdatedAtUtc")))
    return mergeTypeOneDimension(currentDimension, snapshot, "serviceSK", ["clinicID", "serviceID"])


def mergeTypeOneDimension(currentDimension: DataFrame, snapshot: DataFrame, keyColumn: str,
                          businessKey: list[str]) -> DataFrame:
    # Los atributos se sobrescriben con la instantánea (tipo 1) conservando la
    # SK. Un miembro que ya no viene en la instantánea se conserva: algún
    # hecho publicado puede apuntarle.
    columnOrder = currentDimension.columns
    keyMapping = currentDimension.select(keyColumn, *businessKey)
    matched = snapshot.join(keyMapping, businessKey, "left")
    existingMembers = matched.filter(F.col(keyColumn).isNotNull())
    newMembers = assignNewSurrogateKeys(matched.filter(F.col(keyColumn).isNull()).drop(keyColumn),
                                        currentDimension, keyColumn, businessKey)
    retiredMembers = currentDimension.join(snapshot.select(*businessKey), businessKey, "left_anti")
    return (existingMembers.select(*columnOrder)
            .unionByName(newMembers.select(*columnOrder))
            .unionByName(retiredMembers.select(*columnOrder)))


# -----------------------------------------------------------------------------
# §5 · SCD tipo 2 · profesional versionado por especialidad
# -----------------------------------------------------------------------------
# Instantánea vs. versión actual de cada ("clinicID", "professionalID"):
#   - nuevo          → versión 1 vigente desde 1900;
#   - misma especialidad → sin versión nueva (repetir el cambio no versiona);
#   - otra especialidad  → se cierra la actual en T y se abre la siguiente en T,
#     con T = greatest(updatedAt de la instantánea, corte del lote anterior
#     aplicado). La cota impide que una versión nueva empiece antes de citas
#     ya publicadas, así ningún hecho publicado cambia de versión.
# Intervalos [desde, hasta) contiguos: cada instante cae en una sola versión.
# fullName e isActive son tipo 1 y se sobrescriben en todas las versiones.
def buildProfessionalDimension(currentDimension: DataFrame, professionalsSnapshot: DataFrame,
                               specialtiesSnapshot: DataFrame, previousCutAt, batchID: str) -> DataFrame:
    columnOrder = currentDimension.columns
    businessKey = ["clinicID", "professionalID"]
    snapshot = (professionalsSnapshot.join(specialtiesSnapshot.select(
                    "specialtyID", F.col("code").alias("specialtyCode"), F.col("name").alias("specialtyName")),
                    "specialtyID", "left")
                .select("clinicID", "professionalID", "specialtyID", "specialtyCode", "specialtyName",
                        "fullName", "isActive", F.col("updatedAt").alias("snapshotUpdatedAt")))

    currentVersions = currentDimension.filter("isCurrentVersion").select(
        *businessKey, "professionalSK", "versionNumber", F.col("specialtyID").alias("currentSpecialtyID"),
        F.col("validFromUtc").alias("currentValidFrom"))
    compared = snapshot.join(currentVersions, businessKey, "left")

    validFromOfChange = (F.greatest(F.col("snapshotUpdatedAt"), F.lit(previousCutAt).cast("timestamp"))
                         if previousCutAt is not None else F.col("snapshotUpdatedAt"))
    openValidTo = F.lit(openVersionValidTo).cast("timestamp")

    firstVersions = (compared.filter(F.col("professionalSK").isNull())
                     .select(*businessKey, F.lit(1).alias("versionNumber"), "specialtyID", "specialtyCode",
                             "specialtyName", "fullName", "isActive",
                             F.lit(firstVersionValidFrom).cast("timestamp").alias("validFromUtc"),
                             openValidTo.alias("validToUtc"), F.lit(True).alias("isCurrentVersion"),
                             F.lit(None).cast("string").alias("changeDetectedBatchID"),
                             F.col("snapshotUpdatedAt").alias("sourceUpdatedAtUtc")))

    changedVersions = compared.filter(F.col("professionalSK").isNotNull()
                                      & (F.col("specialtyID") != F.col("currentSpecialtyID")))
    nextVersions = changedVersions.select(
        *businessKey, (F.col("versionNumber") + 1).alias("versionNumber"), "specialtyID", "specialtyCode",
        "specialtyName", "fullName", "isActive", validFromOfChange.alias("validFromUtc"),
        openValidTo.alias("validToUtc"), F.lit(True).alias("isCurrentVersion"),
        F.lit(batchID).alias("changeDetectedBatchID"), F.col("snapshotUpdatedAt").alias("sourceUpdatedAtUtc"))

    closings = changedVersions.select(F.col("professionalSK").alias("closingSK"),
                                      validFromOfChange.alias("closingValidTo"))
    typeOneAttributes = snapshot.select(*businessKey, F.col("fullName").alias("snapshotFullName"),
                                        F.col("isActive").alias("snapshotIsActive"))
    existingVersions = (currentDimension
                        .join(closings, F.col("professionalSK") == F.col("closingSK"), "left")
                        .join(typeOneAttributes, businessKey, "left")
                        .withColumn("validToUtc", F.coalesce("closingValidTo", "validToUtc"))
                        .withColumn("isCurrentVersion", F.col("isCurrentVersion") & F.col("closingSK").isNull())
                        .withColumn("fullName", F.coalesce("snapshotFullName", "fullName"))
                        .withColumn("isActive", F.coalesce("snapshotIsActive", "isActive")))

    newVersions = assignNewSurrogateKeys(firstVersions.unionByName(nextVersions), currentDimension,
                                         "professionalSK", [*businessKey, "versionNumber"])
    return existingVersions.select(*columnOrder).unionByName(newVersions.select(*columnOrder))


# -----------------------------------------------------------------------------
# E2-7 · Dimensión fecha (roles: creación, atención, cancelación, desenlace)
# -----------------------------------------------------------------------------
def buildDateDimension(spark) -> DataFrame:
    days = spark.sql(f"SELECT explode(sequence(DATE'{dateDimensionStart}', DATE'{dateDimensionEnd}')) AS fullDate")
    return days.select(
        F.date_format("fullDate", "yyyyMMdd").cast("int").alias("dateSK"),
        "fullDate",
        F.year("fullDate").alias("year"),
        F.quarter("fullDate").alias("quarter"),
        F.month("fullDate").alias("month"),
        F.date_format("fullDate", "MMMM").alias("monthName"),
        F.date_format("fullDate", "yyyy-MM").alias("yearMonth"),
        F.dayofmonth("fullDate").alias("dayOfMonth"),
        # ISO: lunes = 1 … domingo = 7 (dayofweek de Spark empieza en domingo = 1).
        (((F.dayofweek("fullDate") + 5) % 7) + 1).alias("dayOfWeek"),
        F.date_format("fullDate", "EEEE").alias("dayName"),
        F.dayofweek("fullDate").isin(1, 7).alias("isWeekend"),
    )
