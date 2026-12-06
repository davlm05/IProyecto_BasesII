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
controlDatabaseDirectory = "/opt/medicitas/lakehouse/warehouse/medicitascontrolwarehouse.db"

  
def normalizeTimestamp(value: str) -> str:
    return value.replace("T", " ").replace("Z", "")[:19]


def runPurge(*arguments: str) -> dict:
    code, summaries, output = runSparkJob("purgeSupersededLocations", "--sourceName", "controlDataSet", *arguments)
    assert code == 0, output[-3000:]
    return summaries[-1]


def listPublicationDirectories() -> list[str]:
    result = runInContainer("airflowScheduler", "find", controlDatabaseDirectory, "-mindepth", "2", "-maxdepth", "3",
                            "-type", "d", "-name", "publication=*", "-not", "-path", "*/_staging/*")
    return sorted(line.removeprefix(controlDatabaseDirectory + "/") for line in result.stdout.splitlines())


class FinalWarehouseStateChecks:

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
        rows = queryWarehouse(f"SELECT sourceBatchID, appointmentID, changeSequence, rejectionReason "
                              f"FROM {database}.quarantineAppointment")
        actual = sorted((row["sourceBatchID"], row["appointmentID"], int(row["changeSequence"]),
                         row["rejectionReason"]) for row in rows)
        self.assertEqual(actual, sorted((item["batchID"], item["appointmentID"], item["changeSequence"],
                                         item["reason"]) for item in expected["quarantine"]))

    def testProfessionalHistoryHasStableVersions(self):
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


class TestWarehouseControl(FinalWarehouseStateChecks, unittest.TestCase):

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

        cls.observations["directoriesBeforePurge"] = listPublicationDirectories()
        cls.observations["purgeKeepOne"] = runPurge()
        cls.observations["directoriesAfterPurge"] = listPublicationDirectories()
        cls.observations["purgeRepeated"] = runPurge()
        cls.observations["factsByPartitionAfterPurge"] = queryWarehouse(
            f"SELECT scheduledMonth, count(*) AS appointments FROM {database}.factAppointment GROUP BY scheduledMonth")
        cls.observations["purgeKeepNone"] = runPurge("--keepPrevious", "0")
        cls.observations["directoriesAfterFullPurge"] = listPublicationDirectories()

    
    def testRunCountsMatchHandCalculation(self):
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

    def testInterruptedStagingIsDiscardedAndRedone(self):
        self.assertEqual(self.observations["stageCrashExitCode"], crashExitCode)
        statuses = [row[0] for row in queryControl(
            'SELECT "status" FROM "warehousePublications" WHERE "sourceName" = \'controlDataSet\' '
            f"AND \"batchID\" = '{batchSecond}' ORDER BY \"startedAt\"")]
        self.assertEqual(statuses[:2], ["abandoned", "published"])

    def testInterruptedPublicationBlocksQueriesUntilRecovered(self):
        self.assertEqual(self.observations["publishCrashExitCode"], crashExitCode)
        self.assertEqual(self.observations["publicationStatusDuringCrash"], "publishing")
        self.assertEqual(self.observations["gateDuringCrash"][0]["isOpen"], "false",
                         "la compuerta debe seguir cerrada mientras la publicación no termine")
        self.assertEqual(int(self.observations["januaryDuringCrash"][0]["appointments"]),
                         expected["factCountByPartition"]["2026-01"])
        self.assertEqual(self.observations["gateAfterRecovery"][0]["isOpen"], "true")
        self.assertEqual(int(self.observations["factsAfterRecovery"][0]["appointments"]), len(expected["finalFacts"]))

    def testPurgeRemovesOnlySupersededLocations(self):
        summary = self.observations["purgeKeepOne"]
        self.assertEqual(summary["status"], "purged")
        self.assertEqual(summary["deletedCount"], 7)
        deleted = summary["deletedDirectories"]
        self.assertEqual(sorted(path.split("/")[0] for path in deleted),
                         ["dimclinic", "dimprofessional", "dimservice", "factappointment",
                          "warehouseloadstatus", "warehouseloadstatus", "warehouseloadstatus"])
        before, after = self.observations["directoriesBeforePurge"], self.observations["directoriesAfterPurge"]
        self.assertTrue(set(deleted) <= set(before))
        self.assertEqual(sorted(set(before) - set(deleted)), after, "solo desaparece lo que el resumen declara")

    def testPurgeKeepsCatalogQueryable(self):
        rows = self.observations["factsByPartitionAfterPurge"]
        self.assertEqual({row["scheduledMonth"]: int(row["appointments"]) for row in rows},
                         expected["factCountByPartition"])

    def testPurgeIsIdempotentAndHonoursKeepPrevious(self):
        repeated = self.observations["purgeRepeated"]
        self.assertEqual((repeated["status"], repeated["deletedCount"]), ("nothingToPurge", 0))
        keepNone = self.observations["purgeKeepNone"]
        self.assertEqual(keepNone["deletedCount"], 8)
        remainingParents = [path.rsplit("/", 1)[0] for path in self.observations["directoriesAfterFullPurge"]]
        self.assertEqual(len(remainingParents), len(set(remainingParents)),
                         "cada tabla o partición conserva solo su ubicación actual")

    def testNoPublicationLeftOpenAndGateOpen(self):
        """E2-6, E2-8 · Tras la secuencia no queda trabajo a medias y las consultas están habilitadas."""
        active = queryControl('SELECT count(*) FROM "warehousePublications" WHERE "sourceName" = \'controlDataSet\' '
                              "AND \"status\" IN ('staging', 'staged', 'validated', 'publishing')")
        self.assertEqual(active[0][0], "0")
        gate = queryWarehouse(f"SELECT isOpen FROM {database}.queryGate")
        self.assertEqual(gate[0]["isOpen"], "true")



class TestWarehouseMultiBatch(FinalWarehouseStateChecks, unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.observations = {}
        code, _, output = runSparkJob("resetControlWarehouse")
        assert code == 0, output[-3000:]
        install = runInContainer("airflowScheduler", "python", "-m", "controlData.installControlBatches")
        assert install.returncode == 0, install.stderr

        code, summaries, output = runSparkJob("stageBatchPublication", "--sourceName", "controlDataSet",
                                              "--maxBatches", "3")
        assert code == 0, output[-3000:]
        cls.observations["stage"] = summaries[-1]
        for jobName in ("validateStagedPublication", "publishStagedPublication"):
            code, summaries, output = runSparkJob(jobName, "--sourceName", "controlDataSet")
            assert code == 0, output[-3000:]
            cls.observations[jobName] = summaries[-1]

        # E2-6 · Ciclo sin trabajo: el contrato que usa el DAG.
        for jobName in ("stageBatchPublication", "validateStagedPublication", "publishStagedPublication"):
            code, summaries, _ = runSparkJob(jobName, "--sourceName", "controlDataSet", "--maxBatches", "3") \
                if jobName == "stageBatchPublication" else runSparkJob(jobName, "--sourceName", "controlDataSet")
            cls.observations[f"idle:{jobName}"] = (code, summaries[-1]["status"] if summaries else None)
        code, _, _ = runSparkJob("stageBatchPublication", "--sourceName", "controlDataSet",
                                 "--batchID", batchSecond, "--maxBatches", "2")
        cls.observations["batchIDWithMaxBatchesExitCode"] = code

    def testAggregatedRunCountsMatchHandCalculation(self):
        summary = self.observations["stage"]
        readCount = sum(expected["batchCounts"][batchID]["read"] for batchID in (batchInitial, batchSecond, batchThird))
        self.assertEqual(summary["batchIDs"], [batchInitial, batchSecond, batchThird])
        self.assertEqual(summary["batchCount"], 3)
        self.assertEqual(summary["batchID"], batchThird)
        self.assertEqual(
            {key: summary[key] for key in ("readCount", "rejectedCount", "duplicateCount", "validCount",
                                           "appliedCount", "affectedPartitions", "status")},
            {"readCount": readCount, "rejectedCount": len(expected["quarantine"]),
             "duplicateCount": readCount - len(expected["quarantine"]) - len(expected["finalFacts"]),
             "validCount": len(expected["finalFacts"]), "appliedCount": len(expected["finalFacts"]),
             "affectedPartitions": sorted(expected["factCountByPartition"]), "status": "staged"})
        self.assertEqual(self.observations["validateStagedPublication"]["status"], "validated")
        self.assertEqual(self.observations["publishStagedPublication"]["status"], "published")
        self.assertEqual(self.observations["publishStagedPublication"]["batchCount"], 3)

    def testControlRegistryCoversEveryBatch(self):
        """E2-2, E2-8 · Una sola publicación publicada con los 3 lotes; el estado de dimensiones avanza al último."""
        publications = queryControl(
            'SELECT "batchID", array_to_string("batchIDs", \',\'), "batchCount", "status" FROM "warehousePublications" '
            "WHERE \"sourceName\" = 'controlDataSet'")
        self.assertEqual(publications, [[batchThird, ",".join([batchInitial, batchSecond, batchThird]), "3",
                                         "published"]])
        state = queryControl('SELECT "dimensionBatchID" FROM "warehouseState" WHERE "sourceName" = \'controlDataSet\'')
        self.assertEqual(state, [[batchThird]])

    def testIdleCycleReportsNothingToDo(self):
        """E2-6 · Sin lotes pendientes las tres tareas terminan en 0 con su estado «nada que hacer».

        También: --batchID (reproceso de un lote) no se combina con --maxBatches > 1 (código 2 de argparse).
        """
        self.assertEqual(self.observations["idle:stageBatchPublication"], (0, "nothingToStage"))
        self.assertEqual(self.observations["idle:validateStagedPublication"], (0, "nothingToValidate"))
        self.assertEqual(self.observations["idle:publishStagedPublication"], (0, "nothingToPublish"))
        self.assertEqual(self.observations["batchIDWithMaxBatchesExitCode"], 2)


if __name__ == "__main__":
    unittest.main()
