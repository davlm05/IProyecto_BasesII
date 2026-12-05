# =============================================================================
# §4, CA3 · Reinicio del warehouse de control para repetir la secuencia
# =============================================================================
# Solo opera sobre el origen "controlDataSet": borra su base del catálogo, sus
# archivos, sus lotes instalados y su estado en analyticsControl. El OLTP y
# medicitasWarehouse no se tocan; no existe un modo de reiniciar el warehouse
# real por aquí (su limpieza es docker compose down -v, EntornoAnalitico.md).
import shutil

from jobs.warehouseControlStore import connectControlDatabase, ensureWarehouseControlSchema
from jobs.warehouseSettings import buildSparkSession, resolveWarehouseSource

controlSourceName = "controlDataSet"


def resetControlWarehouse() -> None:
    source = resolveWarehouseSource(controlSourceName)
    spark = buildSparkSession("resetControlWarehouse")
    # Tablas externas: DROP solo quita el catálogo; los archivos se borran abajo.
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
