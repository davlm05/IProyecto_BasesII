import json
import unittest
from pathlib import Path

from analytics.tests.analyticsTestSupport import (
    projectRoot,
    queryControl,
    queryWarehouse,
    runInContainer,
    runSparkJob,
)

expected = json.loads((projectRoot / "analytics" / "controlData" / "expectedResults.json").read_text(encoding="utf-8"))
database = "medicitasControlWarehouse"
batchInitial, batchSecond, batchThird = expected["processingSequence"][:3]
crashExitCode = 75

  
def normalizeTimestamp(value: str) -> str:
    """'2026-02-10T15:00:00Z' y '2026-02-10 15:00:00.0' → '2026-02-10 15:00:00'."""
    return value.replace("T", " ").replace("Z", "")[:19]


class TestWarehouseControl(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.stageSummaries: list[dict] = []
        cls.observations: dict = {}

        def runCycle(batchID: str | None = None) -> None:
            stageArguments = ["--sourceName", "controlDataSet"] + (["--batchID", batchID] if batchID else [])
            code, summaries, output = runSparkJob("stageBatchPublication", *stageArguments)
            assert code == 0, output[-3000:]
            cls.stageSummaries.append(summaries[-1])
            for jobName in ("validateStagedPublication", "publishStagedPublication"):
                code, _, output = runSparkJob(jobName, "--sourceName", "controlDataSet")
                assert code == 0, output[-3000:]

        code, _, output = runSparkJob("resetControlWarehouse")
        assert code == 0, output[-3000:]
        install = runInContainer("airflowScheduler", "python", "-m", "controlData.installControlBatches")
        assert install.returncode == 0, install.stderr

        runCycle()

        
        code, _, _ = runSparkJob("stageBatchPublication", "--sourceName", "controlDataSet",
                                 "--injectFailureAt", "afterFactStaging")
        cls.observations["stageCrashExitCode"] = code
        runCycle()

        
        code, summaries, output = runSparkJob("stageBatchPublication", "--sourceName", "controlDataSet")
        assert code == 0, output[-3000:]
        cls.stageSummaries.append(summaries[-1])
        code, _, output = runSparkJob("validateStagedPublication", "--sourceName", "controlDataSet")
        assert code == 0, output[-3000:]
        code, _, _ = runSparkJob("publishStagedPublication", "--sourceName", "controlDataSet",
                                 "--injectFailureAt", "afterFirstItem")
        cls.observations["publishCrashExitCode"] = code
        cls.observations["gateDuringCrash"] = queryWarehouse(f"SELECT isOpen FROM {database}.queryGate")
        cls.observations["januaryDuringCrash"] = queryWarehouse(
            f"SELECT count(*) AS appointments FROM {database}.factAppointment WHERE scheduledMonth = '2026-01'")
        cls.observations["publicationStatusDuringCrash"] = queryControl(
            'SELECT "status" FROM "warehousePublications" WHERE "sourceName" = \'controlDataSet\' '
            f"AND \"batchID\" = '{batchThird}' ORDER BY \"startedAt\" DESC LIMIT 1")[0][0]
        code, _, output = runSparkJob("publishStagedPublication", "--sourceName", "controlDataSet")
        assert code == 0, output[-3000:]
        cls.observations["gateAfterRecovery"] = queryWarehouse(f"SELECT isOpen FROM {database}.queryGate")
        cls.observations["factsAfterRecovery"] = queryWarehouse(
            f"SELECT count(*) AS appointments FROM {database}.factAppointment")

        
        runCycle(batchSecond)
        runCycle(batchThird)

    
    def testRunCountsMatchHandCalculation(self):
        """E2-6, CA3 · Leídas, rechazadas, duplicadas, válidas, aplicadas y particiones por ejecución."""
        expectedRuns = [expected["batchCounts"][batchInitial], expected["batchCounts"][batchSecond],
                        expected["batchCounts"][batchThird],
                        expected["batchCounts"][f"reprocess:{batchSecond}"],
                        expected["batchCounts"][f"reprocess:{batchThird}"]]
        self.assertEqual(len(self.stageSummaries), len(expectedRuns))
        for summary, expectedRun in zip(self.stageSummaries, expectedRuns):
            with self.subTest(batchID=summary["batchID"]):
                self.assertEqual(
                    {key: summary[key] for key in ("readCount", "rejectedCount", "duplicateCount", "validCount",
                                                   "appliedCount", "affectedPartitions")},
                    {"readCount": expectedRun["read"], "rejectedCount": expectedRun["rejected"],
                     "duplicateCount": expectedRun["duplicatesDiscarded"], "validCount": expectedRun["valid"],
                     "appliedCount": expectedRun["applied"], "affectedPartitions": expectedRun["affectedPartitions"]})

    def testFinalFactsMatchExpectedState(self):
        """E2-5, E2-7, E2-8, CA3, CA5 · Una fila por cita, último estado, versión aplicada, zona horaria y vínculos."""
        rows = queryWarehouse(f"""
            SELECT f.appointmentID, f.appointmentStatusCode, f.scheduledMonth, f.sourceChangeSequence,
                   f.bookingLeadHours, p.professionalID, p.versionNumber,
                   f.rescheduledToAppointmentID, f.rescheduledFromAppointmentID
              FROM {database}.factAppointment f
              JOIN {database}.dimProfessional p ON p.professionalSK = f.professionalSK""")
        actualByID = {row["appointmentID"]: row for row in rows}
        self.assertEqual(len(rows), len(expected["finalFacts"]), "una sola fila por cita")
        for fact in expected["finalFacts"]:
            with self.subTest(appointmentID=fact["appointmentID"]):
                actual = actualByID[fact["appointmentID"]]
                self.assertEqual(actual["appointmentStatusCode"], fact["status"])
                self.assertEqual(actual["scheduledMonth"], fact["scheduledMonth"])
                self.assertEqual(int(actual["sourceChangeSequence"]), fact["sourceChangeSequence"])
                self.assertAlmostEqual(float(actual["bookingLeadHours"]), fact["bookingLeadHours"], places=4)
                self.assertEqual([actual["professionalID"], int(actual["versionNumber"])],
                                 fact["professionalVersion"])
                self.assertEqual(actual["rescheduledToAppointmentID"], fact.get("rescheduledToAppointmentID"))
                self.assertEqual(actual["rescheduledFromAppointmentID"], fact.get("rescheduledFromAppointmentID"))

    def testPartitionsKeepAppointmentsOutsideTheBatch(self):
        """E2-7, E2-8 · Conteo por partición; enero sobrevive a lotes que no lo tocan."""
        rows = queryWarehouse(f"SELECT scheduledMonth, count(*) AS appointments FROM {database}.factAppointment "
                              "GROUP BY scheduledMonth")
        self.assertEqual({row["scheduledMonth"]: int(row["appointments"]) for row in rows},
                         expected["factCountByPartition"])

    def testQuarantineKeepsReasonWithoutDuplicates(self):
        """E2-5, CA5 · Cada inválido queda una sola vez con su motivo, aunque su lote se reprocese."""
        rows = queryWarehouse(f"SELECT sourceBatchID, appointmentID, changeSequence, rejectionReason "
                              f"FROM {database}.quarantineAppointment")
        actual = sorted((row["sourceBatchID"], row["appointmentID"], int(row["changeSequence"]),
                         row["rejectionReason"]) for row in rows)
        self.assertEqual(actual, sorted((item["batchID"], item["appointmentID"], item["changeSequence"],
                                         item["reason"]) for item in expected["quarantine"]))

    def testProfessionalHistoryHasStableVersions(self):
        """§5, R7 · Claves por versión, vigencias sin solapes, versión actual, cota del corte, tipo 1."""
        rows = queryWarehouse(f"SELECT professionalSK, professionalID, versionNumber, specialtyCode, validFromUtc, "
                              f"validToUtc, isCurrentVersion, fullName FROM {database}.dimProfessional")
        actual = sorted((int(row["professionalSK"]), row["professionalID"], int(row["versionNumber"]),
                         row["specialtyCode"], normalizeTimestamp(row["validFromUtc"]),
                         normalizeTimestamp(row["validToUtc"]), row["isCurrentVersion"] == "true", row["fullName"])
                        for row in rows)
        self.assertEqual(actual, sorted((item["professionalSK"], item["professionalID"], item["versionNumber"],
                                         item["specialtyCode"], normalizeTimestamp(item["validFromUtc"]),
                                         normalizeTimestamp(item["validToUtc"]), item["isCurrentVersion"],
                                         item["fullName"]) for item in expected["dimProfessional"]))

    def testFactsKeepHistoricalSpecialty(self):
        """§5, R7 · Desglose por la especialidad de la versión asociada, no la actual."""
        rows = queryWarehouse(f"""
            SELECT c.clinicCode, p.specialtyCode AS professionalSpecialtyCode, count(*) AS appointments
              FROM {database}.factAppointment f
              JOIN {database}.dimClinic c ON c.clinicSK = f.clinicSK
              JOIN {database}.dimProfessional p ON p.professionalSK = f.professionalSK
             GROUP BY c.clinicCode, p.specialtyCode""")
        clinicNames = {"control-norte": "norte", "control-sur": "sur", "control-andina": "andina"}
        actual: dict[str, dict[str, int]] = {}
        for row in rows:
            actual.setdefault(clinicNames[row["clinicCode"]], {})[row["professionalSpecialtyCode"]] = \
                int(row["appointments"])
        self.assertEqual(actual, expected["appointmentsBySpecialtyVersion"])

    def testInterruptedStagingIsDiscardedAndRedone(self):
        """CA4 · Una transformación que muere a medias no se publica ni duplica: se abandona y se rehace."""
        self.assertEqual(self.observations["stageCrashExitCode"], crashExitCode)
        statuses = [row[0] for row in queryControl(
            'SELECT "status" FROM "warehousePublications" WHERE "sourceName" = \'controlDataSet\' '
            f"AND \"batchID\" = '{batchSecond}' ORDER BY \"startedAt\"")]
        self.assertEqual(statuses[:2], ["abandoned", "published"])

    def testInterruptedPublicationBlocksQueriesUntilRecovered(self):
        """E2-8, CA4 · Con la publicación a medias la compuerta queda cerrada; nada ajeno al lote desaparece; luego se completa."""
        self.assertEqual(self.observations["publishCrashExitCode"], crashExitCode)
        self.assertEqual(self.observations["publicationStatusDuringCrash"], "publishing")
        self.assertEqual(self.observations["gateDuringCrash"][0]["isOpen"], "false",
                         "la compuerta debe seguir cerrada mientras la publicación no termine")
        self.assertEqual(int(self.observations["januaryDuringCrash"][0]["appointments"]),
                         expected["factCountByPartition"]["2026-01"])
        self.assertEqual(self.observations["gateAfterRecovery"][0]["isOpen"], "true")
        self.assertEqual(int(self.observations["factsAfterRecovery"][0]["appointments"]), len(expected["finalFacts"]))

    def testNoPublicationLeftOpenAndGateOpen(self):
        """E2-6, E2-8 · Tras la secuencia no queda trabajo a medias y las consultas están habilitadas."""
        active = queryControl('SELECT count(*) FROM "warehousePublications" WHERE "sourceName" = \'controlDataSet\' '
                              "AND \"status\" IN ('staging', 'staged', 'validated', 'publishing')")
        self.assertEqual(active[0][0], "0")
        gate = queryWarehouse(f"SELECT isOpen FROM {database}.queryGate")
        self.assertEqual(gate[0]["isOpen"], "true")


if __name__ == "__main__":
    unittest.main()
