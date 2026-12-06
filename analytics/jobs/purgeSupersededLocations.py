# =============================================================================
# E2-8 · Limpieza de las ubicaciones publication=<id> reemplazadas
# =============================================================================
import argparse
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from jobs import warehouseControlStore as controlStore
from jobs.warehouseCatalog import ensureWarehouseCatalog, partitionedTables, wholeTableColumns
from jobs.warehouseSettings import WarehouseSource, buildSparkSession, resolveWarehouseSource

publicationDirectoryPattern = re.compile(r"^publication=(?P<publicationID>.+)$")


def readCatalogLocation(spark, statement: str, groupDirectory: Path) -> Path | None:
    """Ubicación que el metastore declara para una tabla o partición, si cae dentro de su directorio."""
    for row in spark.sql(statement).collect():
        if row["col_name"] == "Location":
            location = Path(urlparse(row["data_type"]).path)
            if location.parent == groupDirectory:
                return location
    return None


def collectLocationGroups(spark, source: WarehouseSource) -> list[dict]:
    """Un grupo = una tabla completa o una partición, con su ubicación actual en el catálogo.

    "isCatalogued" distingue una partición quitada del catálogo (acción drop,
    todas sus ubicaciones son reemplazadas) de una catalogada cuya ubicación
    no se pudo leer: esta última no se toca.
    """
    groups = []
    for tableName in wholeTableColumns:
        tableDirectory = source.tableDirectory(tableName)
        groups.append({"directory": tableDirectory, "isCatalogued": True,
                       "currentLocation": readCatalogLocation(
                           spark, f"DESCRIBE TABLE EXTENDED {source.qualifiedName(tableName)}", tableDirectory)})
    for tableName, (_, partitionColumn) in partitionedTables.items():
        qualifiedName = source.qualifiedName(tableName)
        tableDirectory = source.tableDirectory(tableName)
        cataloguedValues = {row[0].split("=", 1)[1]: row[0]
                            for row in spark.sql(f"SHOW PARTITIONS {qualifiedName}").collect()}
        partitionDirectories = {path.name.split("=", 1)[1]: path for path in tableDirectory.glob(f"{partitionColumn}=*")
                                if path.is_dir()}
        for value, partitionDirectory in partitionDirectories.items():
            currentLocation = None
            if value in cataloguedValues:
                currentLocation = readCatalogLocation(
                    spark, f"DESCRIBE TABLE EXTENDED {qualifiedName} PARTITION ({partitionColumn}='{value}')",
                    partitionDirectory)
            groups.append({"directory": partitionDirectory, "isCatalogued": value in cataloguedValues,
                           "currentLocation": currentLocation})
    return groups


def selectSupersededDirectories(group: dict, publishedIDs: set[str], keepPrevious: int) -> tuple[list[Path], int]:
    """Devuelve (directorios a borrar, cuántos reemplazados se conservan) de un grupo."""
    if group["isCatalogued"] and group["currentLocation"] is None:
        return [], 0  
    currentID = None
    if group["currentLocation"] is not None:
        match = publicationDirectoryPattern.match(group["currentLocation"].name)
        currentID = match["publicationID"] if match else ""
    superseded = []
    for path in group["directory"].iterdir():
        match = publicationDirectoryPattern.match(path.name)
        if not match or not path.is_dir() or path == group["currentLocation"]:
            continue
        publicationID = match["publicationID"]
        # Los id empiezan por la marca de tiempo UTC: el orden de texto es el temporal.
        if publicationID in publishedIDs and (currentID is None or publicationID < currentID):
            superseded.append((publicationID, path))
    superseded.sort(reverse=True)
    kept = superseded[:keepPrevious]
    return [path for _, path in superseded[keepPrevious:]], len(kept)


def isInsidePurgeableArea(path: Path, source: WarehouseSource) -> bool:
    relative = path.resolve().relative_to(source.databaseDirectory.resolve())
    return relative.parts[0] not in ("_staging", "querygate") and bool(publicationDirectoryPattern.match(path.name))


def runPurge(sourceName: str, keepPrevious: int) -> int:
    source = resolveWarehouseSource(sourceName)
    startedAt = datetime.now(timezone.utc)
    control = controlStore.connectControlDatabase("purgeSupersededLocations")
    controlStore.ensureWarehouseControlSchema(control)
    controlStore.acquireWarehouseLock(control, sourceName)

    active = controlStore.readActivePublication(control, sourceName)
    if active and active["status"] == "publishing":
        controlStore.emitRunSummary("purge", {
            "sourceName": sourceName, "publicationInProgress": active["publicationID"], "deletedCount": 0,
            "status": "publicationInProgress"})
        return 0

    spark = buildSparkSession(f"purgeSupersededLocations-{sourceName}")
    ensureWarehouseCatalog(spark, source)
    publishedIDs = {row["publicationID"] for row in control.execute(
        'SELECT "publicationID" FROM "warehousePublications" WHERE "sourceName" = %s AND "status" = \'published\'',
        (sourceName,)).fetchall()}

    deleted, keptCount, unreadableGroups = [], 0, 0
    for group in collectLocationGroups(spark, source):
        if group["isCatalogued"] and group["currentLocation"] is None:
            unreadableGroups += 1
        toDelete, keptInGroup = selectSupersededDirectories(group, publishedIDs, keepPrevious)
        keptCount += keptInGroup
        for path in toDelete:
            if not isInsidePurgeableArea(path, source):
                raise RuntimeError(f"Ruta fuera del área que se puede limpiar: {path}")
            shutil.rmtree(path)
            deleted.append(str(path.relative_to(source.databaseDirectory)))
    spark.stop()

    controlStore.emitRunSummary("purge", {
        "sourceName": sourceName, "keepPrevious": keepPrevious, "deletedCount": len(deleted),
        "deletedDirectories": sorted(deleted), "keptPreviousCount": keptCount,
        "unreadableCatalogLocations": unreadableGroups,
        "elapsedSeconds": round((datetime.now(timezone.utc) - startedAt).total_seconds(), 3),
        "status": "purged" if deleted else "nothingToPurge"})
    return 0


def parseNonNegativeInteger(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("debe ser un entero >= 0")
    return value


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Borra ubicaciones publication=<id> reemplazadas (E2-8).")
    parser.add_argument("--sourceName", default="medicitasOltp")
    parser.add_argument("--keepPrevious", type=parseNonNegativeInteger, default=1,
                        help="Publicaciones reemplazadas que se conservan por tabla o partición (por defecto 1).")
    arguments = parser.parse_args()
    sys.exit(runPurge(arguments.sourceName, arguments.keepPrevious))
