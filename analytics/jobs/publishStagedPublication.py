# =============================================================================
# E2-8, CA4 · Publicación recuperable de particiones (tarea "carga" del DAG)
# =============================================================================
# Protocolo (ModeloDimensional.md §4, Publicacion.md):
#   1. La publicación validada pasa a "publishing" y se CIERRA la compuerta:
#      las vistas de consumo que la respetan fallan en lugar de mostrar un
#      estado mezclado.
#   2. Por cada partición o dimensión pendiente: rename del directorio de
#      _staging a su ubicación versionada (atómico, mismo volumen) y ALTER
#      TABLE ... SET LOCATION; se marca "completed" en analyticsControl.
#   3. Marca de última carga, publicación "published" + estado de dimensiones
#      en una transacción, y se ABRE la compuerta.
# Ningún archivo publicado se sobrescribe: cada publicación escribe en un
# directorio nuevo y el anterior queda intacto hasta la limpieza.
# Recuperación: cualquier tarea que encuentre una publicación en "publishing"
# la completa (rueda hacia adelante) antes de hacer otra cosa. Es seguro
# porque lo preparado ya se validó completo; mientras tanto la compuerta sigue
# cerrada, así las consultas no se habilitan hasta terminar (E2-8).
import argparse
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

from jobs import warehouseControlStore as controlStore
from jobs.warehouseCatalog import (
    ensureWarehouseCatalog,
    fileUri,
    loadStatusTable,
    setQueryGate,
)
from jobs.warehouseSettings import WarehouseSource, buildSparkSession, resolveWarehouseSource

failureInjectionPoints = ("afterFirstItem", "beforeComplete")


def simulateCrashIf(isRequested: bool, point: str) -> None:
    # CA4 · Caída real (sin limpieza ni rollback ordenado), no una excepción.
    if isRequested:
        print(f"warehouseFailureInjected {point}", flush=True)
        os._exit(75)


def partitionColumnOf(tableName: str) -> str:
    from jobs.warehouseCatalog import partitionedTables
    return partitionedTables[tableName][1]


def publishItem(spark, source: WarehouseSource, item: dict) -> None:
    qualifiedName = source.qualifiedName(item["tableName"])
    if item["action"] == "drop":
        column = partitionColumnOf(item["tableName"])
        spark.sql(f"ALTER TABLE {qualifiedName} DROP IF EXISTS PARTITION ({column}='{item['partitionValue']}')")
        return

    stagingPath, targetPath = Path(item["stagingPath"]), Path(item["targetPath"])
    if not targetPath.exists():
        if not stagingPath.exists():
            raise RuntimeError(f"Falta lo preparado de {qualifiedName} {item['partitionValue']}: {stagingPath}")
        targetPath.parent.mkdir(parents=True, exist_ok=True)
        os.rename(stagingPath, targetPath)
    if item["partitionValue"] == "":
        spark.sql(f"ALTER TABLE {qualifiedName} SET LOCATION '{fileUri(targetPath)}'")
    else:
        column = partitionColumnOf(item["tableName"])
        partitionSpec = f"{column}='{item['partitionValue']}'"
        spark.sql(f"ALTER TABLE {qualifiedName} ADD IF NOT EXISTS PARTITION ({partitionSpec}) "
                  f"LOCATION '{fileUri(targetPath)}'")
        spark.sql(f"ALTER TABLE {qualifiedName} PARTITION ({partitionSpec}) SET LOCATION '{fileUri(targetPath)}'")


def writeLoadStatus(spark, source: WarehouseSource, publication: dict) -> None:
    # E2-9 · Marca de la última carga completada que muestra el dashboard.
    targetPath = source.tableDirectory(loadStatusTable) / f"publication={publication['publicationID']}"
    if not (targetPath / "_SUCCESS").exists():
        frame = spark.createDataFrame(
            [(publication["publicationID"], publication["batchID"], publication["batchCutAt"],
              publication["batchToChangeSequence"], datetime.now(timezone.utc))],
            "lastPublicationID string, lastBatchID string, lastBatchCutAtUtc timestamp, "
            "lastToChangeSequence bigint, publishedAtUtc timestamp")
        frame.coalesce(1).write.mode("overwrite").parquet(fileUri(targetPath))
    spark.sql(f"ALTER TABLE {source.qualifiedName(loadStatusTable)} SET LOCATION '{fileUri(targetPath)}'")


def publishPendingItems(spark, control, source: WarehouseSource, publication: dict,
                        injectFailureAt: str | None = None) -> int:
    publishedCount = 0
    for item in controlStore.readPublicationItems(control, publication["publicationID"]):
        if item["status"] == "completed":
            continue
        publishItem(spark, source, item)
        controlStore.markItemCompleted(control, publication["publicationID"], item["tableName"],
                                       item["partitionValue"])
        publishedCount += 1
        simulateCrashIf(injectFailureAt == "afterFirstItem", "afterFirstItem")
    return publishedCount


def finishPublication(spark, control, source: WarehouseSource, publication: dict,
                      injectFailureAt: str | None = None) -> None:
    writeLoadStatus(spark, source, publication)
    simulateCrashIf(injectFailureAt == "beforeComplete", "beforeComplete")
    controlStore.completePublication(control, publication)
    setQueryGate(spark, source, isOpen=True)
    shutil.rmtree(Path(publication["stagingPath"]), ignore_errors=True)


def recoverInterruptedPublication(spark, control, source: WarehouseSource) -> str | None:
    """Completa una publicación interrumpida y deja la compuerta abierta. Devuelve su id si hubo."""
    active = controlStore.readActivePublication(control, source.sourceName)
    if active and active["status"] == "publishing":
        setQueryGate(spark, source, isOpen=False)
        recoveredItems = publishPendingItems(spark, control, source, active)
        finishPublication(spark, control, source, active)
        controlStore.emitRunSummary("recovery", {
            "sourceName": source.sourceName, "publicationID": active["publicationID"],
            "batchID": active["batchID"], "recoveredItems": recoveredItems, "status": "published"})
        return active["publicationID"]
    # Sin publicación en curso la compuerta debe estar abierta (p. ej. tras
    # una caída entre completar el registro y abrirla).
    setQueryGate(spark, source, isOpen=True)
    return None


def runPublication(sourceName: str, injectFailureAt: str | None) -> int:
    source = resolveWarehouseSource(sourceName)
    startedAt = datetime.now(timezone.utc)
    control = controlStore.connectControlDatabase("publishStagedPublication")
    controlStore.ensureWarehouseControlSchema(control)
    controlStore.acquireWarehouseLock(control, sourceName)
    spark = buildSparkSession(f"publishStagedPublication-{sourceName}")
    ensureWarehouseCatalog(spark, source)

    recoveredID = recoverInterruptedPublication(spark, control, source)
    publication = controlStore.readActivePublication(control, sourceName)
    if publication is None or publication["status"] != "validated":
        status = "recovered" if recoveredID else "nothingToPublish"
        if publication is not None:
            raise RuntimeError(f"La publicación activa {publication['publicationID']} está en "
                               f"{publication['status']}, no validada: no se publica.")
        controlStore.emitRunSummary("publish", {"sourceName": sourceName, "status": status,
                                                "recoveredPublicationID": recoveredID})
        return 0

    controlStore.transitionPublication(control, publication["publicationID"], "validated", "publishing",
                                       "publishingStartedAt")
    publication = controlStore.readPublication(control, publication["publicationID"])
    setQueryGate(spark, source, isOpen=False)
    publishedItems = publishPendingItems(spark, control, source, publication, injectFailureAt)
    finishPublication(spark, control, source, publication, injectFailureAt)

    controlStore.emitRunSummary("publish", {
        "sourceName": sourceName, "publicationID": publication["publicationID"],
        "batchID": publication["batchID"], "publishedItems": publishedItems,
        "appliedCount": publication["appliedCount"], "affectedPartitions": publication["affectedPartitions"],
        "elapsedSeconds": round((datetime.now(timezone.utc) - startedAt).total_seconds(), 3),
        "status": "published"})
    spark.stop()
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Publica la publicación validada del origen (E2-8).")
    parser.add_argument("--sourceName", default="medicitasOltp")
    parser.add_argument("--injectFailureAt", choices=failureInjectionPoints)
    arguments = parser.parse_args()
    sys.exit(runPublication(arguments.sourceName, arguments.injectFailureAt))
