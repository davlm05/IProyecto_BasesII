# =============================================================================
# E2-7, §2 · Configuración común de los jobs del warehouse
# =============================================================================
# Un "origen" une una raíz de lotes crudos con una base del catálogo. El OLTP
# real y el conjunto de control (§4) usan el mismo código contra rutas y bases
# distintas, así el control se reprocesa sin mezclarse con los datos reales.
# Todas las rutas están en el volumen compartido lakehouseData: los jobs, el
# Thrift Server y Superset leen exactamente los mismos archivos (CA1).
import os
from dataclasses import dataclass
from pathlib import Path

lakehouseDirectory = Path(os.environ.get("MEDICITAS_LAKEHOUSE_DIR", "/opt/medicitas/lakehouse"))
warehouseDirectory = lakehouseDirectory / "warehouse"


@dataclass(frozen=True)
class WarehouseSource:
    sourceName: str
    batchDirectory: Path
    databaseName: str

    @property
    def databaseDirectory(self) -> Path:
        # Hive Metastore guarda la base en minúsculas; la ruta también.
        return warehouseDirectory / f"{self.databaseName.lower()}.db"

    @property
    def stagingDirectory(self) -> Path:
        return self.databaseDirectory / "_staging"

    def tableDirectory(self, tableName: str) -> Path:
        return self.databaseDirectory / tableName.lower()

    def qualifiedName(self, tableName: str) -> str:
        return f"{self.databaseName}.{tableName}"


warehouseSources = {
    "medicitasOltp": WarehouseSource(
        "medicitasOltp", lakehouseDirectory / "raw" / "oltp" / "batches", "medicitasWarehouse"),
    "controlDataSet": WarehouseSource(
        "controlDataSet", lakehouseDirectory / "control" / "raw" / "batches", "medicitasControlWarehouse"),
}

# E2-7 · Rango de la dimensión fecha; una cita fuera de él va a cuarentena.
dateDimensionStart = "2020-01-01"
dateDimensionEnd = "2035-12-31"

# §5 · Vigencia abierta de la primera y de la última versión del SCD.
firstVersionValidFrom = "1900-01-01 00:00:00"
openVersionValidTo = "9999-12-31 00:00:00"


def resolveWarehouseSource(sourceName: str) -> WarehouseSource:
    if sourceName not in warehouseSources:
        raise ValueError(f"Origen desconocido {sourceName!r}; válidos: {sorted(warehouseSources)}")
    return warehouseSources[sourceName]


def buildSparkSession(applicationName: str):
    from pyspark.sql import SparkSession

    # E2-5 · Sesión en UTC (instantes) y parser de fechas estricto: una fecha
    # imposible ("2026-02-30") queda nula y va a cuarentena, en lugar de que el
    # parser antiguo la corra al 2 de marzo.
    return (
        SparkSession.builder.appName(applicationName)
        .enableHiveSupport()
        .config("spark.sql.session.timeZone", "UTC")
        .config("spark.sql.legacy.timeParserPolicy", "CORRECTED")
        .config("spark.sql.parquet.datetimeRebaseModeInWrite", "CORRECTED")
        .config("spark.sql.parquet.int96RebaseModeInWrite", "CORRECTED")
        .config("spark.sql.shuffle.partitions", "8")
        .config("spark.ui.enabled", "false")
        .getOrCreate()
    )
