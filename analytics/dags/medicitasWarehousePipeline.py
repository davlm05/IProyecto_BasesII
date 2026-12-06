# =============================================================================
# E2-6 · DAG medicitasWarehousePipeline: OLTP → lote crudo → warehouse Parquet
# =============================================================================
import json
from datetime import timedelta

import pendulum
from airflow import DAG
from airflow.exceptions import AirflowException
from airflow.models.param import Param
from airflow.operators.bash import BashOperator
from airflow.operators.python import BranchPythonOperator, PythonOperator, ShortCircuitOperator
from airflow.operators.trigger_dagrun import TriggerDagRunOperator
from airflow.utils.trigger_rule import TriggerRule

from medicitasPipelineSupport import pipelineRunRegistry

pipelineDagID = "medicitasWarehousePipeline"
stepRunnerCommand = "python /opt/airflow/dags/medicitasPipelineSupport/pipelineStepRunner.py"
sparkJobsDirectory = "/opt/medicitas/jobs"

extractTaskID = "extractAppointmentsBatch"
stageTaskID = "stageBatchPublication"
validateTaskID = "validateStagedPublication"
publishTaskID = "publishStagedPublication"
purgeTaskID = "purgeSupersededLocations"
stepTaskIDs = (extractTaskID, stageTaskID, validateTaskID, publishTaskID, purgeTaskID)

failureInjectionPoints = {
    extractTaskID: ("afterAppointmentsWrite", "beforePublish", "beforeCheckpoint"),
    stageTaskID: ("afterFactStaging",),
    publishTaskID: ("afterFirstItem", "beforeComplete"),
}
failureInjectionChoices = [None] + [f"{taskID}.{point}" for taskID, points in failureInjectionPoints.items()
                                    for point in points]


def buildFailureFlag(taskID: str, params: dict, tryNumber: int) -> str:
    """CA4 · Devuelve "--injectFailureAt <punto>" si el parámetro apunta a esta tarea.
    Por defecto solo en el primer intento, para que el reintento demuestre la
    recuperación dentro de la misma ejecución; con injectFailureOnEveryTry la
    tarea agota sus reintentos y la recuperación ocurre en la ejecución siguiente."""
    requested = params.get("injectFailureAt") or ""
    targetTaskID, _, point = requested.partition(".")
    if targetTaskID != taskID or not point:
        return ""
    if tryNumber > 1 and not params.get("injectFailureOnEveryTry"):
        return ""
    return f"--injectFailureAt {point}"


# -----------------------------------------------------------------------------
# E2-6 · Elección del camino: extracción + carga, solo carga, o periodo
# -----------------------------------------------------------------------------
def chooseRunPath(params: dict, **_) -> list[str]:
    hasPeriod = bool(params.get("periodStart") or params.get("periodEnd"))
    if hasPeriod:
        if not (params.get("periodStart") and params.get("periodEnd")):
            raise AirflowException("Para reprocesar un periodo hacen falta periodStart y periodEnd.")
        if params.get("batchID"):
            raise AirflowException("batchID y periodo son excluyentes: use uno u otro.")
        return ["resolvePeriodBatches"]
    if params["sourceName"] != "medicitasOltp" or params.get("batchID") or params.get("skipExtraction"):
        return [stageTaskID]
    return [extractTaskID, stageTaskID]


def resolvePeriodBatches(params: dict, **_) -> list[dict]:
    """E2-6 · Periodo → lotes confirmados extraídos en ese periodo (fecha UTC de extracción).
    Cada uno se reaplica en una ejecución propia; max_active_runs=1 las serializa."""
    batchIDs = pipelineRunRegistry.listCommittedBatchesInPeriod(
        params["sourceName"], params["periodStart"], params["periodEnd"])
    print(f"Lotes confirmados de {params['sourceName']} en {params['periodStart']}..{params['periodEnd']}: "
          f"{len(batchIDs)} {batchIDs}", flush=True)
    if len(batchIDs) > params["maxBatches"]:
        raise AirflowException(f"El periodo tiene {len(batchIDs)} lotes y maxBatches es {params['maxBatches']}: "
                               "acote el periodo o suba maxBatches.")
    return [{"sourceName": params["sourceName"], "batchID": batchID, "skipExtraction": True}
            for batchID in batchIDs]


def parseStepResult(rawValue) -> dict | None:
    if rawValue is None:
        return None
    if isinstance(rawValue, dict):
        return rawValue
    try:
        return json.loads(rawValue)
    except (TypeError, json.JSONDecodeError):
        return None


# -----------------------------------------------------------------------------
# E2-6 · Sin trabajo pendiente, validación y carga quedan "skipped"
# -----------------------------------------------------------------------------
def hasStagedPublication(ti, **_) -> bool:
    stageResult = parseStepResult(ti.xcom_pull(task_ids=stageTaskID)) or {}
    isStaged = stageResult.get("stepStatus") == "staged"
    print(f"Estado de la transformación: {stageResult.get('stepStatus')!r}; "
          f"{'se valida y publica' if isStaged else 'nada que validar ni publicar'}", flush=True)
    return isStaged


# -----------------------------------------------------------------------------
# E2-6 · Registro consolidado de la ejecución y estado real
# -----------------------------------------------------------------------------
def summarizePipelineRun(dag_run, params: dict, ti, **_) -> dict:
    taskStates, taskSeconds, taskTries = {}, {}, {}
    for taskInstance in dag_run.get_task_instances():
        if taskInstance.task_id == ti.task_id:
            continue
        key = taskInstance.task_id if taskInstance.map_index < 0 else f"{taskInstance.task_id}[{taskInstance.map_index}]"
        taskStates[key] = str(taskInstance.state) if taskInstance.state else "none"
        taskSeconds[key] = round(taskInstance.duration, 3) if taskInstance.duration else None
        taskTries[key] = taskInstance.try_number
    stepResults = {taskID: parseStepResult(ti.xcom_pull(task_ids=taskID)) for taskID in stepTaskIDs}

    failedTasks = sorted(key for key, state in taskStates.items() if state in ("failed", "upstream_failed"))
    extractSummary = next((summary for summary in (stepResults[extractTaskID] or {}).get("summaries", [])
                           if summary.get("stage") == "extract"), None)
    stageSummaries = [summary for summary in (stepResults[stageTaskID] or {}).get("summaries", [])
                      if summary.get("stage") == "stage" and summary.get("status") == "staged"]
    recoveries = [summary for result in stepResults.values() if result
                  for summary in result.get("summaries", []) if summary.get("stage") == "recovery"]

    def sumOf(field: str) -> int | None:
        if stepResults[stageTaskID] is None:
            return None
        return sum(int(summary.get(field) or 0) for summary in stageSummaries)

    publicationIDs = [summary["publicationID"] for summary in stageSummaries if summary.get("publicationID")]
    publicationStatuses = pipelineRunRegistry.readPublicationStatuses(publicationIDs)
    unpublished = {publicationID: status for publicationID, status in publicationStatuses.items()
                   if status != "published"}

    runMode = ("periodReprocess" if params.get("periodStart") else
               "batchReprocess" if params.get("batchID") else
               "loadOnly" if params["sourceName"] != "medicitasOltp" or params.get("skipExtraction") else
               "extractAndLoad")
    failureReason = None
    if failedTasks:
        failureReason = f"Tareas fallidas: {failedTasks}"
    elif unpublished:
        failureReason = f"Publicaciones preparadas que no quedaron publicadas: {unpublished}"
    if failureReason:
        status = "failed"
    elif runMode == "periodReprocess":
        status = "success"
    else:
        status = "success" if publicationIDs else "nothingToDo"

    record = {
        "runID": dag_run.run_id, "dagID": dag_run.dag_id, "runType": str(dag_run.run_type),
        "sourceName": params["sourceName"], "runMode": runMode, "requestedBatchID": params.get("batchID"),
        "extractedBatchID": extractSummary.get("batchID") if extractSummary else None,
        "extractedAppointmentCount": (extractSummary or {}).get("recordCounts", {}).get("appointments"),
        "batchIDs": sorted({batchID for summary in stageSummaries
                            for batchID in summary.get("batchIDs") or [summary.get("batchID")] if batchID}),
        "publicationIDs": publicationIDs,
        "readCount": sumOf("readCount"), "validCount": sumOf("validCount"),
        "rejectedCount": sumOf("rejectedCount"), "duplicateCount": sumOf("duplicateCount"),
        "appliedCount": sumOf("appliedCount"),
        "affectedPartitions": sorted({partition for summary in stageSummaries
                                      for partition in summary.get("affectedPartitions") or []}),
        "taskStates": taskStates, "taskSeconds": taskSeconds, "status": status,
        "failureReason": failureReason, "startedAt": dag_run.start_date,
        "details": {"params": dict(params), "taskTries": taskTries, "publicationStatuses": publicationStatuses,
                    "recoveries": recoveries,
                    "writePauseMilliseconds": (extractSummary or {}).get("writePauseMilliseconds"),
                    "stepStatuses": {taskID: (result or {}).get("stepStatus")
                                     for taskID, result in stepResults.items()},
                    "stepSummaries": {taskID: (result or {}).get("summaries")
                                      for taskID, result in stepResults.items()}},
    }
    print("pipelineRunSummary " + json.dumps(record, ensure_ascii=False, default=str), flush=True)
    print(f"Ejecución {dag_run.run_id} [{runMode}] → {status}. Leídos {record['readCount']}, válidos "
          f"{record['validCount']}, rechazados {record['rejectedCount']}, duplicados {record['duplicateCount']}, "
          f"aplicados {record['appliedCount']}, particiones {record['affectedPartitions']}", flush=True)
    for key in sorted(taskStates):
        print(f"  {key}: {taskStates[key]} (intentos {taskTries[key]}, {taskSeconds[key]} s)", flush=True)
    pipelineRunRegistry.recordPipelineRun(record)
    if failureReason:
        raise AirflowException(failureReason)
    return {"status": status, "appliedCount": record["appliedCount"]}


# -----------------------------------------------------------------------------
# E2-6 · Definición del DAG
# -----------------------------------------------------------------------------
defaultTaskArguments = {
    "owner": "medicitas",
    "depends_on_past": False,
    "retries": 2,
    "retry_delay": timedelta(seconds=30),
    "retry_exponential_backoff": True,
    "max_retry_delay": timedelta(minutes=5),
    "execution_timeout": timedelta(minutes=30),
}

with DAG(
    dag_id=pipelineDagID,
    description="Extracción por lotes del OLTP, transformación PySpark, validación y publicación del warehouse.",
    start_date=pendulum.datetime(2026, 12, 1, tz="UTC"),
    # E2-6 · Programada cada hora y lanzable a mano; sin catchup, una ejecución
    # tardía no genera una ráfaga de ejecuciones atrasadas: el lote toma todo
    # lo pendiente desde el punto de control, sin importar el intervalo.
    schedule="0 * * * *",
    catchup=False,
    max_active_runs=1,
    max_active_tasks=1,
    dagrun_timeout=timedelta(hours=3),
    default_args=defaultTaskArguments,
    user_defined_macros={"failureFlag": buildFailureFlag},
    tags=["medicitas", "etapa2", "E2-6"],
    doc_md="Pipeline de la Etapa 2 (E2-6). Diseño, parámetros y evidencia: docs/etapa2/Orquestacion.md",
    params={
        "sourceName": Param("medicitasOltp", type="string", enum=["medicitasOltp", "controlDataSet"],
                            description="Origen: el OLTP real o el conjunto de control (§4)."),
        "batchID": Param(None, type=["null", "string"], pattern=r"^[0-9]{8}T[0-9]{12}Z-[A-Za-z0-9]+$",
                         description="Reprocesa ese lote confirmado; omite la extracción."),
        "maxBatches": Param(50, type="integer", minimum=1, maximum=200,
                            description="Lotes pendientes que la transformación toma por ejecución "
                                        "(y tope de lotes de un periodo)."),
        "skipExtraction": Param(False, type="boolean",
                                description="Solo carga lo ya extraído, sin leer el OLTP."),
        "periodStart": Param(None, type=["null", "string"], format="date", pattern=r"^\d{4}-\d{2}-\d{2}$",
                             description="Reproceso por periodo: primer día (UTC) de extracción de los lotes."),
        "periodEnd": Param(None, type=["null", "string"], format="date", pattern=r"^\d{4}-\d{2}-\d{2}$",
                           description="Reproceso por periodo: último día (UTC), inclusive."),
        "injectFailureAt": Param(None, type=["null", "string"], enum=failureInjectionChoices,
                                 description="SOLO PRUEBAS (CA4): caída simulada en <tarea>.<punto>."),
        "injectFailureOnEveryTry": Param(False, type="boolean",
                                         description="SOLO PRUEBAS: repetir la caída en cada reintento."),
    },
) as dag:
    chooseRunPathTask = BranchPythonOperator(task_id="chooseRunPath", python_callable=chooseRunPath, retries=0)

    extractTask = BashOperator(
        task_id=extractTaskID,
        bash_command=(f"{stepRunnerCommand} --stepName {extractTaskID} --requireStatus committed -- "
                      "python -m extraction.extractAppointmentsBatch "
                      "{{ failureFlag('" + extractTaskID + "', params, ti.try_number) }}"),
        execution_timeout=timedelta(minutes=10),
    )

    stageTask = BashOperator(
        task_id=stageTaskID,
        bash_command=(f"{stepRunnerCommand} --stepName {stageTaskID} --requireStatus staged "
                      f"--requireStatus nothingToStage -- spark-submit {sparkJobsDirectory}/{stageTaskID}.py "
                      "--sourceName {{ params.sourceName }} --runLabel '{{ run_id }}' "
                      "{% if params.batchID %}--batchID {{ params.batchID }}"
                      "{% else %}--maxBatches {{ params.maxBatches }}{% endif %} "
                      "{{ failureFlag('" + stageTaskID + "', params, ti.try_number) }}"),
        trigger_rule=TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS,
    )

    hasStagedPublicationTask = ShortCircuitOperator(
        task_id="hasStagedPublication",
        python_callable=hasStagedPublication,
        # Solo salta a la validación; la carga y la limpieza heredan el skip por
        # sus reglas, y el resumen (all_done) sigue corriendo.
        ignore_downstream_trigger_rules=False,
        retries=0,
    )

    validateTask = BashOperator(
        task_id=validateTaskID,
        bash_command=(f"{stepRunnerCommand} --stepName {validateTaskID} --requireStatus validated -- "
                      f"spark-submit {sparkJobsDirectory}/{validateTaskID}.py "
                      "--sourceName {{ params.sourceName }}"),
        retries=1,
    )

    publishTask = BashOperator(
        task_id=publishTaskID,
        bash_command=(f"{stepRunnerCommand} --stepName {publishTaskID} --requireStatus published "
                      "--requireStatus recovered -- "
                      f"spark-submit {sparkJobsDirectory}/{publishTaskID}.py "
                      "--sourceName {{ params.sourceName }} "
                      "{{ failureFlag('" + publishTaskID + "', params, ti.try_number) }}"),
        retries=3,
    )

    purgeTask = BashOperator(
        task_id=purgeTaskID,
        bash_command=(f"{stepRunnerCommand} --stepName {purgeTaskID} -- "
                      f"spark-submit {sparkJobsDirectory}/{purgeTaskID}.py "
                      "--sourceName {{ params.sourceName }}"),
        trigger_rule=TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS,
    )

    resolvePeriodBatchesTask = PythonOperator(
        task_id="resolvePeriodBatches", python_callable=resolvePeriodBatches, retries=1)

    triggerBatchReprocessTask = TriggerDagRunOperator.partial(
        task_id="triggerBatchReprocess",
        trigger_dag_id=pipelineDagID,
        trigger_run_id="periodReprocess__{{ ti.map_index }}__{{ run_id }}",
        wait_for_completion=False,
        max_active_tis_per_dagrun=1,
        retries=0,
    ).expand(conf=resolvePeriodBatchesTask.output)

    summarizePipelineRunTask = PythonOperator(
        task_id="summarizePipelineRun",
        python_callable=summarizePipelineRun,
        trigger_rule=TriggerRule.ALL_DONE,
        retries=0,
    )

    chooseRunPathTask >> [extractTask, stageTask, resolvePeriodBatchesTask]
    extractTask >> stageTask >> hasStagedPublicationTask >> validateTask >> publishTask >> purgeTask
    resolvePeriodBatchesTask >> triggerBatchReprocessTask
    [extractTask, stageTask, validateTask, publishTask, purgeTask,
     resolvePeriodBatchesTask, triggerBatchReprocessTask] >> summarizePipelineRunTask
