# =============================================================================
# §4, CA3 · Reinicio del warehouse de control para repetir la secuencia
# =============================================================================
import shutil

from jobs.warehouseControlStore import connectControlDatabase, ensureWarehouseControlSchema
from jobs.warehouseSettings import buildSparkSession, resolveWarehouseSource

controlSourceName = "controlDataSet"


def resetControlWarehouse() -> None:
    source = resolveWarehouseSource(controlSourceName)
    spark = buildSparkSession("resetControlWarehouse")
    spark.sql(f"DROP DATABASE IF EXISTS {source.databaseName} CASCADE")
    spark.stop()
    shutil.rmtree(source.databaseDirectory, ignore_errors=True)
    shutil.rmtree(source.batchDirectory, ignore_errors=True)

    connection = connectControlDatabase("resetControlWarehouse")
    ensureWarehouseControlSchema(connection)
    with connection.transaction():
        connection.execute(
            'DELETE FROM "warehousePublicationItems" WHERE "publicationID" IN '
            '(SELECT "publicationID" FROM "warehousePublications" WHERE "sourceName" = %s)', (controlSourceName,))
        connection.execute('DELETE FROM "warehousePublications" WHERE "sourceName" = %s', (controlSourceName,))
        connection.execute('DELETE FROM "warehouseState" WHERE "sourceName" = %s', (controlSourceName,))
        connection.execute('DELETE FROM "extractionBatches" WHERE "sourceName" = %s', (controlSourceName,))
    print("controlWarehouseReset ok", flush=True)


if __name__ == "__main__":
    resetControlWarehouse()
