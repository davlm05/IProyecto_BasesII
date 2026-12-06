import csv
import io
import json
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import psycopg

from tests.test_citas_api import enviar_post
from tests.test_seguridad_api import consultar, obtener_token

projectRoot = Path(__file__).resolve().parents[2]
rawBatchesPath = "/opt/medicitas/lakehouse/raw/oltp/batches"
rawInProgressPath = "/opt/medicitas/lakehouse/raw/oltp/_inProgress"

santaLuciaProfessionalID = "11111111-0020-0000-0000-000000000001"
santaLuciaServiceID = "11111111-0030-0000-0000-000000000001"
santaLuciaPatientID = "11111111-0040-0000-0000-000000000001"


def readEnvironmentValue(key: str) -> str:
    for line in (projectRoot / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1].strip().strip("\"'")
    raise RuntimeError(f"No se encontró {key} en .env")


def runInContainer(container: str, *command: str, timeoutSeconds: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "exec", container, *command],
        capture_output=True, text=True, encoding="utf-8", timeout=timeoutSeconds,
    )


def startExtractor(*arguments: str) -> subprocess.Popen:
    return subprocess.Popen(
        ["docker", "exec", "airflowScheduler", "python", "-m", "extraction.extractAppointmentsBatch", *arguments],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
    )


def parseExtractionSummary(output: str) -> dict | None:
    for line in output.splitlines():
        if line.startswith("extractionSummary "):
            return json.loads(line.split(" ", 1)[1])
    return None


def runExtractor(*arguments: str) -> tuple[int, dict | None, str]:
    """Ejecuta un lote; devuelve (código de salida, resumen o None, salida)."""
    process = startExtractor(*arguments)
    output, _ = process.communicate(timeout=180)
    return process.returncode, parseExtractionSummary(output), output


def queryControl(sql: str) -> list[list[str]]:
    """Lee analyticsControl como superusuario de la base de metadatos, no con el código probado."""
    result = runInContainer("analyticsMetadataDB", "psql", "-U", "postgres", "-d", "analyticsControl",
                            "-tA", "-F", "\t", "-c", sql)
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    return [line.split("\t") for line in result.stdout.splitlines() if line]


def readCheckpoint() -> int:
    rows = queryControl('SELECT "lastChangeSequence" FROM "extractionCheckpoints" WHERE "sourceName" = \'medicitasOltp\'')
    return int(rows[0][0]) if rows else 0


def readBatchStatus(batchID: str) -> str:
    return queryControl(f'SELECT "status" FROM "extractionBatches" WHERE "batchID" = \'{batchID}\'')[0][0]


def listContainerDirectory(path: str) -> list[str]:
    result = runInContainer("airflowScheduler", "ls", "-1", path)
    return result.stdout.split() if result.returncode == 0 else []


def readBatchRows(batchID: str, fileName: str) -> list[dict[str, str]]:
    result = runInContainer("airflowScheduler", "cat", f"{rawBatchesPath}/{batchID}/{fileName}")
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    return list(csv.DictReader(io.StringIO(result.stdout)))


def readBatchManifest(batchID: str) -> dict:
    result = runInContainer("airflowScheduler", "cat", f"{rawBatchesPath}/{batchID}/manifest.json")
    return json.loads(result.stdout)


def connectOltpAsSuperuser() -> psycopg.Connection:
    
    return psycopg.connect(
        host="localhost",
        port=int(readEnvironmentValue("POSTGRES_HOST_PORT")),
        dbname=readEnvironmentValue("POSTGRES_DB"),
        user=readEnvironmentValue("POSTGRES_USER"),
        password=readEnvironmentValue("POSTGRES_PASSWORD"),
        autocommit=False,
    )


class AppointmentApiClient:
    """Crea y cancela citas por la API de la Etapa 1, como un usuario real (CA2)."""

    def __init__(self, daysAhead: int = 28):
        self.token = obtener_token("santaLuciaReception")
        targetDate = datetime.now(timezone(timedelta(hours=-6))).date() + timedelta(days=daysAhead)
        while targetDate.weekday() >= 5:
            targetDate += timedelta(days=1)
        self.targetDate = targetDate
        self.createdAppointmentIDs: list[str] = []

    def reserveAppointment(self) -> str:
        parameters = urlencode({
            "professionalID": santaLuciaProfessionalID,
            "serviceID": santaLuciaServiceID,
            "targetDate": self.targetDate.isoformat(),
        })
        status, availability = consultar(f"/availability/professional?{parameters}", self.token)
        if status != 200 or not availability["availableSlots"]:
            raise RuntimeError(f"Sin espacios disponibles para la prueba: {status} {availability}")
        status, appointment = enviar_post("/appointments", self.token, {
            "patientID": santaLuciaPatientID,
            "professionalID": santaLuciaProfessionalID,
            "serviceID": santaLuciaServiceID,
            "startAt": availability["availableSlots"][0]["startAt"],
        })
        if status != 201:
            raise RuntimeError(f"No se pudo reservar: {status} {appointment}")
        self.createdAppointmentIDs.append(appointment["appointmentID"])
        return appointment["appointmentID"]

    def cancelAppointment(self, appointmentID: str) -> dict:
        status, appointment = enviar_post(f"/appointments/{appointmentID}/cancel", self.token,
                                          {"cancellationReason": "Prueba automatizada de extracción"})
        if status != 200:
            raise RuntimeError(f"No se pudo cancelar: {status} {appointment}")
        return appointment

    def releaseCreatedAppointments(self) -> None:
        
        for appointmentID in self.createdAppointmentIDs:
            enviar_post(f"/appointments/{appointmentID}/cancel", self.token,
                        {"cancellationReason": "Limpieza de prueba automatizada"})





def runSparkJob(jobName: str, *arguments: str, timeoutSeconds: int = 600) -> tuple[int, list[dict], str]:
    """spark-submit de un job dentro de airflowScheduler; devuelve (código, resúmenes, salida)."""
    result = runInContainer("airflowScheduler", "spark-submit", f"/opt/medicitas/jobs/{jobName}.py", *arguments,
                            timeoutSeconds=timeoutSeconds)
    output = result.stdout + result.stderr
    summaries = [json.loads(line.split(" ", 1)[1]) for line in output.splitlines()
                 if line.startswith("warehouseRunSummary ")]
    return result.returncode, summaries, output


def queryWarehouse(sql: str) -> list[dict[str, str | None]]:
    """Spark SQL en una sesión NUEVA del Thrift Server (CA1); falla si la consulta falla."""
    returnCode, rows, output = tryQueryWarehouse(sql)
    if returnCode != 0:
        raise RuntimeError(output[-2000:])
    return rows


def tryQueryWarehouse(sql: str) -> tuple[int, list[dict[str, str | None]], str]:
    result = runInContainer("sparkThriftServer", "/opt/spark/bin/beeline", "-u", "jdbc:hive2://127.0.0.1:10000",
                            "--outputformat=tsv2", "--silent=true", "--showHeader=true", "-e", sql)
    
    lines = [re.sub(r"^\d+: jdbc:hive2://\S+> ", "", line) for line in result.stdout.splitlines()]
    lines = [line for line in lines if line and not line.startswith("WARN")]
    if result.returncode != 0 or not lines:
        return result.returncode, [], result.stdout + result.stderr
    header = lines[0].split("\t")
    rows = [dict(zip(header, [None if value == "NULL" else value for value in line.split("\t")]))
            for line in lines[1:]]
    return result.returncode, rows, result.stdout + result.stderr


# -----------------------------------------------------------------------------
# E2-6 · Airflow: disparar el DAG por CLI y leer su resultado real
# -----------------------------------------------------------------------------
pipelineDagID = "medicitasWarehousePipeline"
pipelineActiveStates = ("queued", "running")


def runAirflowCommand(*arguments: str, timeoutSeconds: int = 120) -> subprocess.CompletedProcess:
    result = runInContainer("airflowScheduler", "airflow", *arguments, timeoutSeconds=timeoutSeconds)
    if result.returncode != 0:
        raise RuntimeError(f"airflow {' '.join(arguments)} falló: {result.stderr[-2000:]}")
    return result


def listPipelineRuns() -> list[dict]:
    output = runAirflowCommand("dags", "list-runs", "-d", pipelineDagID, "-o", "json").stdout
    return json.loads(output[output.index("["):]) if "[" in output else []


def readPipelineRunState(runID: str) -> str | None:
    return next((run["state"] for run in listPipelineRuns() if run["run_id"] == runID), None)


def waitForPipelineIdle(timeoutSeconds: int = 1800) -> None:
    """Espera a que no haya ejecuciones activas (max_active_runs=1 las serializa de todas formas)."""
    deadline = time.monotonic() + timeoutSeconds
    while any(run["state"] in pipelineActiveStates for run in listPipelineRuns()):
        if time.monotonic() > deadline:
            raise TimeoutError("El DAG sigue con ejecuciones activas")
        time.sleep(10)


def setPipelinePaused(isPaused: bool) -> None:
    runAirflowCommand("dags", "pause" if isPaused else "unpause", pipelineDagID)


def isPipelinePaused() -> bool:
    output = runAirflowCommand("dags", "details", pipelineDagID, "-o", "json").stdout
    # La CLI devuelve el booleano como texto ("True"/"False").
    return str(json.loads(output[output.index("["):])[0]["is_paused"]) == "True"


def triggerPipelineRun(runID: str, conf: dict | None = None) -> None:
    runAirflowCommand("dags", "trigger", pipelineDagID, "-r", runID, "-c", json.dumps(conf or {}))


def waitForPipelineRun(runID: str, timeoutSeconds: int = 1800) -> str:
    """Polling con límite hasta que la ejecución termine; devuelve su estado final."""
    deadline = time.monotonic() + timeoutSeconds
    while True:
        state = readPipelineRunState(runID)
        if state in ("success", "failed"):
            return state
        if time.monotonic() > deadline:
            raise TimeoutError(f"La ejecución {runID} no terminó en {timeoutSeconds} s (estado {state})")
        time.sleep(10)


def runPipeline(runID: str, conf: dict | None = None, timeoutSeconds: int = 1800) -> str:
    triggerPipelineRun(runID, conf)
    return waitForPipelineRun(runID, timeoutSeconds)


def readPipelineTaskStates(runID: str) -> dict[str, str | None]:
    """Estado de cada tarea según Airflow (no según el DAG): base de la evidencia de E2-6."""
    executionDate = next(run["execution_date"] for run in listPipelineRuns() if run["run_id"] == runID)
    output = runAirflowCommand("tasks", "states-for-dag-run", pipelineDagID, executionDate, "-o", "json").stdout
    rows = json.loads(output[output.index("["):])
    return {row["task_id"]: row["state"] for row in rows}


def readPipelineRunRecord(runID: str) -> dict | None:
    """Fila de analyticsControl."pipelineRuns" leída como superusuario, no con el código probado."""
    rows = queryControl(f'SELECT row_to_json(r) FROM "pipelineRuns" r WHERE "runID" = \'{runID}\'')
    return json.loads(rows[0][0]) if rows else None
