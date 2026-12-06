import threading
import time
import unittest

from analytics.tests.analyticsTestSupport import (
    AppointmentApiClient,
    connectOltpAsSuperuser,
    listContainerDirectory,
    rawBatchesPath,
    rawInProgressPath,
    readBatchManifest,
    readBatchRows,
    readBatchStatus,
    readCheckpoint,
    runExtractor,
    startExtractor,
    parseExtractionSummary,
)


def findAppointment(rows: list[dict[str, str]], appointmentID: str) -> dict[str, str] | None:
    return next((row for row in rows if row["appointmentID"] == appointmentID), None)


class TestExtraction(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.apiClient = AppointmentApiClient()

    @classmethod
    def tearDownClass(cls):
        cls.apiClient.releaseCreatedAppointments()

    def setUp(self):
        
        
        returnCode, summary, output = runExtractor()
        self.assertEqual(returnCode, 0, output)

    def extractSuccessfully(self, *arguments: str) -> dict:
        returnCode, summary, output = runExtractor(*arguments)
        self.assertEqual(returnCode, 0, output)
        self.assertIsNotNone(summary, output)
        return summary

    
    def testIncrementalBatchCapturesNewAndModifiedAppointment(self):
        appointmentID = self.apiClient.reserveAppointment()
        firstBatch = self.extractSuccessfully()
        reservedRow = findAppointment(readBatchRows(firstBatch["batchID"], "appointments.csv"), appointmentID)
        self.assertIsNotNone(reservedRow)
        self.assertEqual(reservedRow["appointmentStatusPK"], "reserved")

        self.apiClient.cancelAppointment(appointmentID)
        secondBatch = self.extractSuccessfully()
        cancelledRow = findAppointment(readBatchRows(secondBatch["batchID"], "appointments.csv"), appointmentID)

        self.assertIsNotNone(cancelledRow, "una modificación de una cita existente debe llegar al siguiente lote")
        self.assertEqual(cancelledRow["appointmentStatusPK"], "cancelled")
        self.assertNotEqual(cancelledRow["cancelledAt"], "")
        self.assertGreater(int(cancelledRow["changeSequence"]), int(reservedRow["changeSequence"]))
        self.assertEqual(secondBatch["batchKind"], "incremental")
        self.assertEqual(secondBatch["fromChangeSequenceExclusive"], firstBatch["toChangeSequenceInclusive"])
        self.assertEqual(readCheckpoint(), secondBatch["toChangeSequenceInclusive"])
        self.assertEqual(readBatchStatus(secondBatch["batchID"]), "committed")

    
    def testRunWithoutChangesExtractsNoAppointments(self):
        checkpointBefore = readCheckpoint()
        for _ in range(2):
            summary = self.extractSuccessfully()
            self.assertEqual(summary["recordCounts"]["appointments"], 0)
            self.assertEqual(summary["recordCounts"]["clinics"], 3)
            self.assertEqual(summary["fromChangeSequenceExclusive"], checkpointBefore)
            self.assertEqual(summary["toChangeSequenceInclusive"], checkpointBefore)
        self.assertEqual(readCheckpoint(), checkpointBefore)

    
    def assertInterruptedRunRecovers(self, failurePoint: str, expectedRecoveryAction: str):
        appointmentID = self.apiClient.reserveAppointment()
        checkpointBefore = readCheckpoint()

        returnCode, _, output = runExtractor("--injectFailureAt", failurePoint)
        self.assertEqual(returnCode, 75, output)
        self.assertEqual(readCheckpoint(), checkpointBefore, "una caída no puede avanzar el punto de control")

        recoveryRun = self.extractSuccessfully()
        recoveries = {item["action"] for item in recoveryRun["recoveries"]}
        self.assertIn(expectedRecoveryAction, recoveries)
        self.assertEqual(listContainerDirectory(rawInProgressPath), [], "no deben quedar escrituras a medias")

        
        committedBatchIDs = [
            batchID for batchID in listContainerDirectory(rawBatchesPath)
            if readBatchStatus(batchID) == "committed"
            and readBatchManifest(batchID)["window"]["fromChangeSequenceExclusive"] >= checkpointBefore
        ]
        batchesWithAppointment = [
            batchID for batchID in committedBatchIDs
            if findAppointment(readBatchRows(batchID, "appointments.csv"), appointmentID)
        ]
        self.assertEqual(len(batchesWithAppointment), 1, batchesWithAppointment)
        self.assertGreater(readCheckpoint(), checkpointBefore)
        return recoveryRun

    def testCrashWhileWritingDiscardsIncompleteBatch(self):
        self.assertInterruptedRunRecovers("afterAppointmentsWrite", "abandoned")

    def testCrashBeforePublishRereadsWindow(self):
        self.assertInterruptedRunRecovers("beforePublish", "abandoned")

    def testCrashBeforeCheckpointAdoptsPublishedBatch(self):
        recoveryRun = self.assertInterruptedRunRecovers("beforeCheckpoint", "adopted")
        self.assertEqual(recoveryRun["recordCounts"]["appointments"], 0)

    
    def testCutIncludesInFlightWriterAndDefersLateWriter(self):
        firstAppointmentID = self.apiClient.reserveAppointment()
        secondAppointmentID = self.apiClient.reserveAppointment()
        self.extractSuccessfully()
        versions: dict[str, int] = {}
        timeline: dict[str, float] = {}

        def updateAppointment(label: str, appointmentID: str, holdSeconds: float) -> None:
            with connectOltpAsSuperuser() as connection:
                
                versions[label] = connection.execute(
                    'UPDATE "appointments" SET "appointmentStatusPK" = "appointmentStatusPK" '
                    'WHERE "appointmentID" = %s RETURNING "changeSequence"', (appointmentID,),
                ).fetchone()[0]
                timeline[f"{label}Wrote"] = time.monotonic()
                time.sleep(holdSeconds)
                connection.commit()
                timeline[f"{label}Committed"] = time.monotonic()

        writerA = threading.Thread(target=updateAppointment, args=("A", firstAppointmentID, 3))
        writerA.start()
        time.sleep(1)
        extractor = startExtractor("--pauseAfterCutSeconds", "3")
        time.sleep(4.5)  
        writerC = threading.Thread(target=updateAppointment, args=("C", secondAppointmentID, 0))
        writerC.start()

        output, _ = extractor.communicate(timeout=120)
        writerA.join()
        writerC.join()
        self.assertEqual(extractor.returncode, 0, output)
        cutBatch = parseExtractionSummary(output)
        cut = cutBatch["toChangeSequenceInclusive"]
        cutRows = readBatchRows(cutBatch["batchID"], "appointments.csv")

        self.assertLessEqual(versions["A"], cut, "el corte debe esperar e incluir a A")
        self.assertIsNotNone(findAppointment(cutRows, firstAppointmentID))
        self.assertGreater(versions["C"], cut, "C se confirma después del corte")
        self.assertIsNone(findAppointment(cutRows, secondAppointmentID))
        self.assertGreaterEqual(timeline["CCommitted"] - timeline["CWrote"], 0)

        nextBatch = self.extractSuccessfully()
        lateRow = findAppointment(readBatchRows(nextBatch["batchID"], "appointments.csv"), secondAppointmentID)
        self.assertIsNotNone(lateRow, "la escritura tardía llega en el lote siguiente")
        self.assertEqual(int(lateRow["changeSequence"]), versions["C"])

    
    def testOverlappingExtractionIsRejected(self):
        firstExtractor = startExtractor("--pauseAfterCutSeconds", "4")
        time.sleep(1.5)
        returnCode, _, output = runExtractor()
        firstOutput, _ = firstExtractor.communicate(timeout=120)

        self.assertNotEqual(returnCode, 0)
        self.assertIn("Ya hay una extracción en curso", output)
        self.assertEqual(firstExtractor.returncode, 0, firstOutput)

    
    def testManifestDeclaresSchemaAndExcludesPatientData(self):
        summary = self.extractSuccessfully()
        manifest = readBatchManifest(summary["batchID"])

        self.assertEqual(manifest["status"], "completed")
        self.assertEqual(manifest["batchID"], summary["batchID"])
        self.assertIn("fromChangeSequenceExclusive", manifest["window"])
        for entityManifest in manifest["entities"].values():
            self.assertIn("recordCount", entityManifest)
            self.assertEqual(len(entityManifest["sha256"]), 64)
            self.assertTrue(entityManifest["columns"])
        allColumns = {column["name"] for entity in manifest["entities"].values() for column in entity["columns"]}
        for forbiddenColumn in ("patientID", "cancellationReason", "licenseCode", "description",
                                "createdByUserID", "cancelledByUserID", "outcomeRecordedByUserID"):
            self.assertNotIn(forbiddenColumn, allColumns)


if __name__ == "__main__":
    unittest.main()
