# =============================================================================
# §4 · Instala el conjunto de control como lotes confirmados de su propio origen
# =============================================================================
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
