# =============================================================================
# E2-7, §2 · Configuración común de los jobs del warehouse
# =============================================================================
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

dateDimensionStart = "2020-01-01"
dateDimensionEnd = "2035-12-31"

firstVersionValidFrom = "1900-01-01 00:00:00"
openVersionValidTo = "9999-12-31 00:00:00"


def resolveWarehouseSource(sourceName: str) -> WarehouseSource:
    if sourceName not in warehouseSources:
        raise ValueError(f"Origen desconocido {sourceName!r}; válidos: {sorted(warehouseSources)}")
    return warehouseSources[sourceName]


def buildSparkSession(applicationName: str):
    from pyspark.sql import SparkSession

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
