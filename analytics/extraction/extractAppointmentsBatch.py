# =============================================================================
# E2-1, E2-2, E2-3 · Extracción por lotes recuperable del OLTP
# =============================================================================
# Un lote = una ventana ("changeSequence" > punto de control, <= corte] de
# citas + una instantánea de las dimensiones, escritos como CSV con manifiesto.
#
# Orden de pasos y por qué (CA4):
#   1. Se registra el lote como "started" en analyticsControl.
#   2. Corte consistente en el OLTP (appointmentsBeginExtractionCut, SHARE MODE)
#      y COPY de cada entidad a raw/oltp/_inProgress/<lote>/ con el bloqueo
#      tomado; COMMIT libera las escrituras de citas.
#   3. Validación de los archivos escritos (encabezado, conteo, nulos,
#      unicidad, ventana) ANTES de considerarlos un lote.
#   4. Manifiesto (lote, ventana, esquema, conteos, sumas SHA-256, estado
#      "completed") escrito al final; registro pasa a "written".
#   5. rename atómico de _inProgress/<lote> a batches/<lote>: el lote aparece
#      completo o no aparece.
#   6. En una sola transacción: lote "committed" + punto de control = corte.
# Una falla antes de 6 no avanza el punto de control: la siguiente ejecución
# recupera (adopta un lote publicado y verificado, o descarta uno incompleto)
# y relee desde el último punto seguro. Se admiten relecturas, no pérdidas.
import argparse
import csv
import hashlib
import json
import os
import shutil
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import psycopg

from extraction import controlStore
from extraction.extractionSchema import (
    ExtractionEntity,
    appointmentsEntity,
    buildExtractionQuery,
    describeEntitySchema,
    extractionEntities,
    extractionSchemaVersion,
    timestampSparkFormat,
)

# CA4 · Puntos de interrupción para las pruebas de recuperación. Simulan una
# caída real (os._exit: sin limpieza, sin rollback ordenado), no una excepción.
failureInjectionPoints = ("afterAppointmentsWrite", "beforePublish", "beforeCheckpoint")

csv.field_size_limit(sys.maxsize)


class BatchValidationError(RuntimeError):
    pass


# -----------------------------------------------------------------------------
# Rutas del lote en el volumen compartido
# -----------------------------------------------------------------------------
def resolveRawDirectories() -> dict[str, Path]:
    rawRoot = Path(os.environ.get("MEDICITAS_LAKEHOUSE_DIR", "/opt/medicitas/lakehouse")) / "raw" / "oltp"
    directories = {
        "inProgress": rawRoot / "_inProgress",
        "batches": rawRoot / "batches",
        "abandoned": rawRoot / "_abandoned",
    }
    for directory in directories.values():
        directory.mkdir(parents=True, exist_ok=True)
    return directories


def connectOltpDatabase() -> psycopg.Connection:
    # §2 · Cuenta de permisos mínimos. READ COMMITTED a propósito: con
    # REPEATABLE READ la instantánea se tomaría antes de obtener el bloqueo del
    # corte (ver appointmentsBeginExtractionCut).
    return psycopg.connect(
        host=os.environ.get("MEDICITAS_OLTP_HOST", "postgresDB"),
        port=int(os.environ.get("MEDICITAS_OLTP_PORT", "5432")),
        dbname=os.environ.get("MEDICITAS_OLTP_DB", "medicitas"),
        user="medicitasExtractor",
        password=os.environ["MEDICITAS_EXTRACTOR_PASSWORD"],
        autocommit=False,
        application_name="extractAppointmentsBatch",
    )


def simulateCrashIf(isRequested: bool, failurePoint: str) -> None:
    if isRequested:
        print(f"extractAppointmentsBatch: caída simulada en {failurePoint}", flush=True)
        os._exit(75)


def fsyncPath(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def computeFileSha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fileHandle:
        for chunk in iter(lambda: fileHandle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# -----------------------------------------------------------------------------
# E2-2 · Escritura de una entidad con COPY dentro del corte
# -----------------------------------------------------------------------------
def writeEntityFile(oltpConnection: psycopg.Connection, entity: ExtractionEntity, targetPath: Path,
                    fromChangeSequence: int, toChangeSequence: int) -> int:
    # FORCE_QUOTE *: todo valor no nulo va entre comillas y NULL queda como
    # campo vacío sin comillas, así nulo y texto vacío no se confunden.
    selectStatement = psycopg.ClientCursor(oltpConnection).mogrify(
        buildExtractionQuery(entity),
        {"fromChangeSequence": fromChangeSequence, "toChangeSequence": toChangeSequence},
    )
    copyStatement = f"COPY ({selectStatement}) TO STDOUT WITH (FORMAT csv, HEADER true, FORCE_QUOTE *)"
    with oltpConnection.cursor() as cursor, targetPath.open("wb") as fileHandle:
        with cursor.copy(copyStatement) as copy:
            for chunk in copy:
                fileHandle.write(chunk)
        fileHandle.flush()
        os.fsync(fileHandle.fileno())
        return cursor.rowcount


# -----------------------------------------------------------------------------
# E2-3 · Validación del lote antes de publicarlo
# -----------------------------------------------------------------------------
def validateEntityFile(entity: ExtractionEntity, filePath: Path, expectedCount: int,
                       fromChangeSequence: int, toChangeSequence: int) -> dict:
    # Se relee el archivo ya escrito en disco (no lo que había en memoria): lo
    # que se valida es exactamente lo que se publica.
    expectedHeader = entity.columnNames()
    requiredIndexes = [index for index, column in enumerate(entity.columns) if not column.isNullable]
    keyIndexes = [expectedHeader.index(name) for name in entity.keyColumns]
    sequenceIndex = expectedHeader.index("changeSequence") if entity.isIncremental else None

    seenKeys: set[tuple[str, ...]] = set()
    previousSequence = fromChangeSequence
    rowCount = 0
    with filePath.open("r", encoding="utf-8", newline="") as fileHandle:
        reader = csv.reader(fileHandle)
        header = next(reader, None)
        if header != expectedHeader:
            raise BatchValidationError(f"{entity.name}: encabezado {header} distinto del esquema {expectedHeader}")
        for lineNumber, row in enumerate(reader, start=2):
            rowCount += 1
            if len(row) != len(expectedHeader):
                raise BatchValidationError(f"{entity.name}:{lineNumber}: {len(row)} campos, se esperaban {len(expectedHeader)}")
            missing = [expectedHeader[index] for index in requiredIndexes if row[index] == ""]
            if missing:
                raise BatchValidationError(f"{entity.name}:{lineNumber}: obligatorios vacíos {missing}")
            key = tuple(row[index] for index in keyIndexes)
            if key in seenKeys:
                raise BatchValidationError(f"{entity.name}:{lineNumber}: clave repetida {key}")
            seenKeys.add(key)
            if sequenceIndex is not None:
                # E2-2 · Cada cita dentro de la ventana y en orden estricto: una
                # versión fuera de rango indicaría un corte mal aplicado.
                sequence = int(row[sequenceIndex])
                if not (fromChangeSequence < sequence <= toChangeSequence) or sequence <= previousSequence:
                    raise BatchValidationError(
                        f"{entity.name}:{lineNumber}: changeSequence {sequence} fuera de la ventana "
                        f"({fromChangeSequence}, {toChangeSequence}] o desordenado"
                    )
                previousSequence = sequence

    if rowCount != expectedCount:
        raise BatchValidationError(f"{entity.name}: {rowCount} filas en disco, COPY reportó {expectedCount}")
    return {"recordCount": rowCount, "sha256": computeFileSha256(filePath)}


def buildManifest(batchID: str, batchKind: str, fromChangeSequence: int, toChangeSequence: int,
                  cutAt: datetime, entityStatistics: dict[str, dict]) -> dict:
    return {
        "batchID": batchID,
        "batchKind": batchKind,
        "sourceName": controlStore.oltpSourceName,
        "extractionSchemaVersion": extractionSchemaVersion,
        "window": {
            "fromChangeSequenceExclusive": fromChangeSequence,
            "toChangeSequenceInclusive": toChangeSequence,
            "cutAt": cutAt.isoformat(),
        },
        "format": {
            "type": "csv",
            "encoding": "UTF-8",
            "header": True,
            "delimiter": ",",
            "quote": '"',
            "nullValue": "campo vacío sin comillas",
            "timestampFormat": timestampSparkFormat,
            "timestampZone": "UTC",
        },
        "entities": {
            entity.name: {
                "file": entity.fileName,
                "isIncremental": entity.isIncremental,
                "keyColumns": list(entity.keyColumns),
                "columns": describeEntitySchema(entity),
                **entityStatistics[entity.name],
            }
            for entity in extractionEntities
        },
        "status": "completed",
    }


def writeManifest(directory: Path, manifest: dict) -> str:
    # Se escribe al final y por rename: un manifiesto "completed" a medias no existe.
    temporaryPath = directory / "manifest.json.tmp"
    content = json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True).encode("utf-8")
    with temporaryPath.open("wb") as fileHandle:
        fileHandle.write(content)
        fileHandle.flush()
        os.fsync(fileHandle.fileno())
    os.replace(temporaryPath, directory / "manifest.json")
    fsyncPath(directory)
    return hashlib.sha256(content).hexdigest()


def verifyPublishedBatch(batchDirectory: Path, expectedManifestSha256: str) -> dict:
    """CA4 · Antes de adoptar un lote publicado sin punto de control, se comprueba
    que su manifiesto y cada archivo coinciden byte a byte con lo validado."""
    manifestPath = batchDirectory / "manifest.json"
    if computeFileSha256(manifestPath) != expectedManifestSha256:
        raise BatchValidationError("el manifiesto no coincide con el registrado")
    manifest = json.loads(manifestPath.read_text(encoding="utf-8"))
    if manifest.get("status") != "completed":
        raise BatchValidationError("el manifiesto no está en estado completed")
    for entityName, entityManifest in manifest["entities"].items():
        if computeFileSha256(batchDirectory / entityManifest["file"]) != entityManifest["sha256"]:
            raise BatchValidationError(f"{entityName}: suma SHA-256 distinta a la del manifiesto")
    return manifest


def publishBatchDirectory(stagingDirectory: Path, finalDirectory: Path) -> None:
    # E2-3 · rename dentro del mismo volumen = atómico: ningún lector ve un lote parcial.
    os.rename(stagingDirectory, finalDirectory)
    fsyncPath(finalDirectory.parent)


def moveToAbandoned(directory: Path, abandonedRoot: Path) -> None:
    # Se conserva para auditoría, fuera de batches/ para que el ETL no lo lea.
    target = abandonedRoot / directory.name
    if target.exists():
        shutil.rmtree(target)
    os.rename(directory, target)


# -----------------------------------------------------------------------------
# E2-3, CA4 · Recuperación de ejecuciones interrumpidas
# -----------------------------------------------------------------------------
def recoverInterruptedBatches(controlConnection: psycopg.Connection, directories: dict[str, Path]) -> list[dict]:
    recoveries = []
    lastChangeSequence = controlStore.readLastChangeSequence(controlConnection)
    for batch in controlStore.listInterruptedBatches(controlConnection):
        batchID = batch["batchID"]
        stagingDirectory = directories["inProgress"] / batchID
        finalDirectory = directories["batches"] / batchID
        reason = None

        # Caída entre publicar y avanzar el punto de control: el lote está
        # completo y verificado, así que se confirma en vez de releerlo.
        if (batch["status"] == "written" and finalDirectory.exists()
                and batch["fromChangeSequenceExclusive"] == lastChangeSequence):
            try:
                verifyPublishedBatch(finalDirectory, batch["manifestSha256"])
                controlStore.commitBatchAndAdvanceCheckpoint(
                    controlConnection, batchID, batch["fromChangeSequenceExclusive"],
                    batch["toChangeSequenceInclusive"],
                )
                lastChangeSequence = batch["toChangeSequenceInclusive"]
                recoveries.append({"batchID": batchID, "action": "adopted"})
                continue
            except Exception as error:  # noqa: BLE001 · se registra como motivo
                reason = f"lote publicado no verificable: {error}"

        # Cualquier otro caso es una escritura incompleta: nunca fue un lote
        # listo. Se descarta y su ventana se vuelve a leer desde el punto seguro.
        if stagingDirectory.exists():
            shutil.rmtree(stagingDirectory)
        if finalDirectory.exists():
            moveToAbandoned(finalDirectory, directories["abandoned"])
        controlStore.markBatchTerminal(
            controlConnection, batchID, "abandoned",
            reason or f"ejecución interrumpida en estado {batch['status']}; se relee la ventana",
        )
        recoveries.append({"batchID": batchID, "action": "abandoned"})

    # Directorios de trabajo sin lote pendiente (caída antes de registrarse).
    for orphanDirectory in directories["inProgress"].iterdir():
        shutil.rmtree(orphanDirectory, ignore_errors=True)
        recoveries.append({"batchID": orphanDirectory.name, "action": "orphanRemoved"})
    return recoveries


# -----------------------------------------------------------------------------
# Ejecución de un lote
# -----------------------------------------------------------------------------
def extractAppointmentsBatch(injectFailureAt: str | None = None, pauseAfterCutSeconds: float = 0) -> dict:
    startedAt = time.monotonic()
    directories = resolveRawDirectories()

    with controlStore.connectControlDatabase() as controlConnection:
        controlStore.ensureControlSchema(controlConnection)
        controlStore.acquireExtractionLock(controlConnection)
        recoveries = recoverInterruptedBatches(controlConnection, directories)

        fromChangeSequence = controlStore.readLastChangeSequence(controlConnection)
        # E2-4 · El primer lote (desde 0) es la carga histórica; su corte es la
        # frontera con la incremental, que empieza exactamente después de él.
        batchKind = "initial" if fromChangeSequence == 0 else "incremental"
        batchID = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}-{uuid.uuid4().hex[:8]}"
        stagingDirectory = directories["inProgress"] / batchID
        finalDirectory = directories["batches"] / batchID

        controlStore.registerBatchStarted(controlConnection, batchID, batchKind, fromChangeSequence)
        stagingDirectory.mkdir()
        try:
            recordCounts: dict[str, int] = {}
            with connectOltpDatabase() as oltpConnection:
                pauseStartedAt = time.monotonic()
                toChangeSequence = oltpConnection.execute(
                    'SELECT "appointmentsBeginExtractionCut"()'
                ).fetchone()[0]
                # §5 · El SCD tipo 2 compara cutAt con "updatedAt" de professionals:
                # se toma del reloj de PostgreSQL, ya con el bloqueo, para que
                # ambos instantes salgan del mismo reloj.
                cutAt = oltpConnection.execute("SELECT clock_timestamp()").fetchone()[0]
                if pauseAfterCutSeconds:
                    time.sleep(pauseAfterCutSeconds)  # CA4 · solo pruebas de concurrencia
                for entity in extractionEntities:
                    recordCounts[entity.name] = writeEntityFile(
                        oltpConnection, entity, stagingDirectory / entity.fileName,
                        fromChangeSequence, toChangeSequence,
                    )
                    simulateCrashIf(injectFailureAt == "afterAppointmentsWrite"
                                    and entity is appointmentsEntity, "afterAppointmentsWrite")
                oltpConnection.commit()
                writePauseMilliseconds = int((time.monotonic() - pauseStartedAt) * 1000)

            entityStatistics = {
                entity.name: validateEntityFile(
                    entity, stagingDirectory / entity.fileName, recordCounts[entity.name],
                    fromChangeSequence, toChangeSequence,
                )
                for entity in extractionEntities
            }
            manifest = buildManifest(batchID, batchKind, fromChangeSequence, toChangeSequence,
                                     cutAt, entityStatistics)
            manifestSha256 = writeManifest(stagingDirectory, manifest)
            controlStore.registerBatchWritten(
                controlConnection, batchID, toChangeSequence, recordCounts[appointmentsEntity.name],
                str(finalDirectory), manifestSha256, writePauseMilliseconds,
            )
            simulateCrashIf(injectFailureAt == "beforePublish", "beforePublish")

            publishBatchDirectory(stagingDirectory, finalDirectory)
            simulateCrashIf(injectFailureAt == "beforeCheckpoint", "beforeCheckpoint")

            controlStore.commitBatchAndAdvanceCheckpoint(
                controlConnection, batchID, fromChangeSequence, toChangeSequence
            )
        except Exception as error:
            # Falla controlada: el punto de control no se movió; el lote queda
            # "failed" con su motivo y sus archivos fuera de batches/.
            controlStore.markBatchTerminal(controlConnection, batchID, "failed", repr(error))
            if stagingDirectory.exists():
                shutil.rmtree(stagingDirectory)
            if finalDirectory.exists():
                moveToAbandoned(finalDirectory, directories["abandoned"])
            raise

    return {
        "batchID": batchID,
        "batchKind": batchKind,
        "fromChangeSequenceExclusive": fromChangeSequence,
        "toChangeSequenceInclusive": toChangeSequence,
        "recordCounts": recordCounts,
        "writePauseMilliseconds": writePauseMilliseconds,
        "elapsedMilliseconds": int((time.monotonic() - startedAt) * 1000),
        "batchPath": str(finalDirectory),
        "recoveries": recoveries,
    }


def parseArguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Extrae un lote recuperable de citas y dimensiones del OLTP.")
    parser.add_argument("--injectFailureAt", choices=failureInjectionPoints,
                        help="Solo pruebas (CA4): simula una caída en ese punto.")
    parser.add_argument("--pauseAfterCutSeconds", type=float, default=0,
                        help="Solo pruebas (CA4): retiene el corte para probar concurrencia.")
    return parser.parse_args()


if __name__ == "__main__":
    arguments = parseArguments()
    summary = extractAppointmentsBatch(arguments.injectFailureAt, arguments.pauseAfterCutSeconds)
    # E2-6 · Línea JSON única para los logs y el XCom del DAG.
    print("extractionSummary " + json.dumps(summary, ensure_ascii=False), flush=True)
