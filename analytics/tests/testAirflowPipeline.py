# =============================================================================
# E2-6, CA3, CA4 · Pruebas del DAG medicitasWarehousePipeline por la CLI de Airflow
# =============================================================================
import unittest
import uuid

from analytics.tests.analyticsTestSupport import (
    AppointmentApiClient,
    isPipelinePaused,
    queryControl,
    queryWarehouse,
    readPipelineRunRecord,
    readPipelineTaskStates,
    runAirflowCommand,
    runPipeline,
    setPipelinePaused,
    waitForPipelineIdle,
)
from tests.test_seguridad_api import obtener_token

chainTaskIDs = ("stageBatchPublication", "hasStagedPublication", "validateStagedPublication",
                "publishStagedPublication", "purgeSupersededLocations")


def buildRunID(label: str) -> str:
    return f"test{label}__{uuid.uuid4().hex[:8]}"


def drainPendingBatches(batchesPerRun: int = 50, maximumRuns: int = 20) -> None:
    """Aplica lo pendiente (lotes de suites anteriores) en ejecuciones de hasta
    batchesPerRun lotes, hasta que una ejecución sin extracción no encuentre nada que preparar."""
    for _ in range(maximumRuns):
        runID = buildRunID("Drain")
        if runPipeline(runID, {"skipExtraction": True, "maxBatches": batchesPerRun}) != "success":
            raise RuntimeError(f"La ejecución de preparación {runID} no terminó en success")
        if readPipelineRunRecord(runID)["status"] == "nothingToDo":
            return
    raise RuntimeError("Siguen quedando lotes pendientes tras la preparación")


class TestAirflowPipeline(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.wasPaused = isPipelinePaused()
        setPipelinePaused(False)
        try:
            waitForPipelineIdle()
            drainPendingBatches()
            cls.apiClient = AppointmentApiClient(daysAhead=42)
        except Exception:
            setPipelinePaused(cls.wasPaused)  # tearDownClass no corre si setUpClass falla
            raise

    @classmethod
    def refreshApiToken(cls) -> AppointmentApiClient:
        cls.apiClient.token = obtener_token("santaLuciaReception")
        return cls.apiClient

    @classmethod
    def tearDownClass(cls):
        cls.refreshApiToken().releaseCreatedAppointments()
        waitForPipelineIdle()
        # La limpieza de las citas de prueba también llega al warehouse.
        runPipeline(buildRunID("Cleanup"))
        drainPendingBatches()
        setPipelinePaused(cls.wasPaused)

    def assertTaskStates(self, taskStates: dict, expected: dict) -> None:
        for taskID, expectedState in expected.items():
            self.assertEqual(taskStates.get(taskID), expectedState, f"{taskID}: {taskStates}")

    # -------------------------------------------------------------------------
    def testNewAndCancelledAppointmentReachFactThroughPipeline(self):
        appointmentID = self.refreshApiToken().reserveAppointment()
        firstRunID = buildRunID("Reserved")
        self.assertEqual(runPipeline(firstRunID), "success")
        self.assertTaskStates(readPipelineTaskStates(firstRunID), {
            "extractAppointmentsBatch": "success", **{taskID: "success" for taskID in chainTaskIDs},
            "summarizePipelineRun": "success"})
        firstRecord = readPipelineRunRecord(firstRunID)
        self.assertEqual(firstRecord["status"], "success")
        self.assertGreaterEqual(firstRecord["appliedCount"], 1)
        rows = queryWarehouse("SELECT appointmentStatusCode FROM medicitasWarehouse.factAppointment "
                              f"WHERE appointmentID = '{appointmentID}'")
        self.assertEqual([row["appointmentStatusCode"] for row in rows], ["reserved"])

        self.refreshApiToken().cancelAppointment(appointmentID)
        secondRunID = buildRunID("Cancelled")
        self.assertEqual(runPipeline(secondRunID), "success")
        rows = queryWarehouse("SELECT appointmentStatusCode FROM medicitasWarehouse.factAppointment "
                              f"WHERE appointmentID = '{appointmentID}'")
        self.assertEqual([row["appointmentStatusCode"] for row in rows], ["cancelled"])
        self.assertGreaterEqual(readPipelineRunRecord(secondRunID)["appliedCount"], 1)

    # -------------------------------------------------------------------------
    def testRunWithoutPendingWorkSkipsValidationAndLoad(self):
        """E2-6, CA3 · caso (b). Preparación: cola vacía (setUpClass) y ejecución
        con skipExtraction, sin lotes pendientes.
        Esperado: la transformación corre (y con ella la recuperación) y
        reporta nada que preparar; validación, carga y limpieza 'skipped';
        la ejecución en success con estado 'nothingToDo' y 0 aplicados."""
        runID = buildRunID("NothingPending")
        self.assertEqual(runPipeline(runID, {"skipExtraction": True}), "success")
        self.assertTaskStates(readPipelineTaskStates(runID), {
            "extractAppointmentsBatch": "skipped", "stageBatchPublication": "success",
            "hasStagedPublication": "success", "validateStagedPublication": "skipped",
            "publishStagedPublication": "skipped", "purgeSupersededLocations": "skipped",
            "summarizePipelineRun": "success"})
        record = readPipelineRunRecord(runID)
        self.assertEqual(record["status"], "nothingToDo")
        self.assertEqual(record["appliedCount"], 0)
        self.assertEqual(record["publicationIDs"], [])

    # -------------------------------------------------------------------------
    def testReprocessPublishedBatchAppliesNothing(self):
        """E2-6, E2-8, CA3 · caso (c). Preparación: el último lote con citas ya
        publicado, reprocesado con el parámetro batchID.
        Esperado: la extracción no corre; la cadena completa en success; la
        publicación queda 'published' como reproceso y aplica 0 citas."""
        batchID = queryControl(
            'SELECT b."batchID" FROM "extractionBatches" b JOIN "warehousePublications" p '
            'ON p."batchID" = b."batchID" AND p."status" = \'published\' '
            "WHERE b.\"sourceName\" = 'medicitasOltp' AND b.\"appointmentCount\" > 0 "
            'ORDER BY b."toChangeSequenceInclusive" DESC LIMIT 1')[0][0]
        runID = buildRunID("Reprocess")
        self.assertEqual(runPipeline(runID, {"batchID": batchID}), "success")
        self.assertTaskStates(readPipelineTaskStates(runID), {
            "extractAppointmentsBatch": "skipped", **{taskID: "success" for taskID in chainTaskIDs}})
        record = readPipelineRunRecord(runID)
        self.assertEqual(record["runMode"], "batchReprocess")
        self.assertEqual(record["batchIDs"], [batchID])
        self.assertGreater(record["readCount"], 0)
        self.assertEqual(record["appliedCount"], 0)
        isReprocess = queryControl('SELECT "isReprocess", "status" FROM "warehousePublications" '
                                   f'WHERE "publicationID" = \'{record["publicationIDs"][0]}\'')[0]
        self.assertEqual(isReprocess, ["t", "published"])

    # -------------------------------------------------------------------------
    def testPublishCrashIsRetriedWithinTheSameRun(self):
        appointmentID = self.refreshApiToken().reserveAppointment()
        runID = buildRunID("PublishRetry")
        self.assertEqual(runPipeline(runID, {"injectFailureAt": "publishStagedPublication.afterFirstItem"}),
                         "success")
        record = readPipelineRunRecord(runID)
        self.assertEqual(record["status"], "success")
        self.assertGreaterEqual(record["details"]["taskTries"]["publishStagedPublication"], 2)
        self.assertEqual(record["details"]["publicationStatuses"], {record["publicationIDs"][0]: "published"})
        self.assertIn(record["publicationIDs"][0],
                      [item.get("publicationID") for item in record["details"]["recoveries"]])
        rows = queryWarehouse("SELECT appointmentStatusCode FROM medicitasWarehouse.factAppointment "
                              f"WHERE appointmentID = '{appointmentID}'")
        self.assertEqual(len(rows), 1)

    # -------------------------------------------------------------------------
    def testFailedRunDoesNotLookSuccessfulAndNextRunRecovers(self):
        appointmentID = self.refreshApiToken().reserveAppointment()
        failedRunID = buildRunID("StageCrash")
        self.assertEqual(runPipeline(failedRunID, {
            "injectFailureAt": "stageBatchPublication.afterFactStaging", "injectFailureOnEveryTry": True}),
            "failed")
        self.assertTaskStates(readPipelineTaskStates(failedRunID), {
            "extractAppointmentsBatch": "success", "stageBatchPublication": "failed",
            "hasStagedPublication": "upstream_failed", "validateStagedPublication": "upstream_failed",
            "publishStagedPublication": "upstream_failed", "purgeSupersededLocations": "upstream_failed",
            "summarizePipelineRun": "failed"})
        failedRecord = readPipelineRunRecord(failedRunID)
        self.assertEqual(failedRecord["status"], "failed")
        self.assertEqual(failedRecord["details"]["taskTries"]["stageBatchPublication"], 3)

        recoveryRunID = buildRunID("Recovery")
        self.assertEqual(runPipeline(recoveryRunID, {"skipExtraction": True}), "success")
        self.assertGreaterEqual(readPipelineRunRecord(recoveryRunID)["appliedCount"], 1)
        interruptedStatuses = {row[0] for row in queryControl(
            f'SELECT "status" FROM "warehousePublications" WHERE "runLabel" = \'{failedRunID}\'')}
        self.assertEqual(interruptedStatuses, {"abandoned"})
        rows = queryWarehouse("SELECT appointmentStatusCode FROM medicitasWarehouse.factAppointment "
                              f"WHERE appointmentID = '{appointmentID}'")
        self.assertEqual([row["appointmentStatusCode"] for row in rows], ["reserved"])

    # -------------------------------------------------------------------------
    def testParametersRouteWithoutEditingCode(self):
        cases = {
            '{"sourceName": "controlDataSet"}': "['stageBatchPublication']",
            '{"batchID": "20260101T000000000000Z-abcdef12"}': "['stageBatchPublication']",
            '{"periodStart": "2030-01-01", "periodEnd": "2030-01-31"}': "['resolvePeriodBatches']",
            "{}": "['extractAppointmentsBatch', 'stageBatchPublication']",
        }
        waitForPipelineIdle()  # max_active_tasks=1 también limita a "tasks test"
        for conf, expectedBranch in cases.items():
            with self.subTest(conf=conf):
                output = runAirflowCommand("tasks", "test", "medicitasWarehousePipeline", "chooseRunPath",
                                           "2026-01-01", "-t", conf).stdout
                self.assertIn(f"Done. Returned value was: {expectedBranch}", output)

        runID = buildRunID("EmptyPeriod")
        self.assertEqual(runPipeline(runID, {"periodStart": "2030-01-01", "periodEnd": "2030-01-31"}), "success")
        self.assertTaskStates(readPipelineTaskStates(runID), {
            "extractAppointmentsBatch": "skipped", "stageBatchPublication": "skipped",
            "resolvePeriodBatches": "success", "summarizePipelineRun": "success"})
        self.assertEqual(readPipelineRunRecord(runID)["runMode"], "periodReprocess")


if __name__ == "__main__":
    unittest.main()
