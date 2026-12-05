# =============================================================================
# §4 · Instala el conjunto de control como lotes confirmados de su propio origen
# =============================================================================
# Copia los lotes del repositorio al volumen compartido y los registra como
# "committed" en analyticsControl bajo el origen "controlDataSet". Desde ahí el
# ETL los trata exactamente igual que los del OLTP (E2-2: solo lee lotes
# confirmados), pero contra la base medicitasControlWarehouse.
#
# Para repetir la secuencia desde cero, antes:  spark-submit jobs/resetControlWarehouse.py
#
# Uso (dentro de airflowScheduler):  python -m controlData.installControlBatches
import argparse
import json
import shutil
from pathlib import Path

from extraction.controlStore import connectControlDatabase, ensureControlSchema
from jobs.warehouseControlStore import ensureWarehouseControlSchema
from jobs.warehouseSettings import resolveWarehouseSource

controlSourceName = "controlDataSet"
repositoryBatchesDirectory = Path(__file__).resolve().parent / "batches"


def installControlBatches() -> None:
    source = resolveWarehouseSource(controlSourceName)
    connection = connectControlDatabase()
    ensureControlSchema(connection)
    ensureWarehouseControlSchema(connection)
    source.batchDirectory.mkdir(parents=True, exist_ok=True)
    for batchDirectory in sorted(repositoryBatchesDirectory.iterdir()):
        manifest = json.loads((batchDirectory / "manifest.json").read_text(encoding="utf-8"))
        targetDirectory = source.batchDirectory / manifest["batchID"]
        if not targetDirectory.exists():
            shutil.copytree(batchDirectory, targetDirectory)
        window = manifest["window"]
        connection.execute(
            'INSERT INTO "extractionBatches" ("batchID", "sourceName", "batchKind", "fromChangeSequenceExclusive", '
            '"toChangeSequenceInclusive", "status", "appointmentCount", "batchPath", "manifestSha256", '
            '"startedAt", "finishedAt") VALUES (%s, %s, %s, %s, %s, \'committed\', %s, %s, %s, %s, %s) '
            'ON CONFLICT ("batchID") DO NOTHING',
            (manifest["batchID"], controlSourceName, manifest["batchKind"], window["fromChangeSequenceExclusive"],
             window["toChangeSequenceInclusive"], manifest["entities"]["appointments"]["recordCount"],
             str(targetDirectory), "conjunto de control", window["cutAt"], window["cutAt"]),
        )
        print(f"controlBatchInstalled {manifest['batchID']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Instala los lotes del conjunto de control (§4).")
    parser.parse_args()
    installControlBatches()
