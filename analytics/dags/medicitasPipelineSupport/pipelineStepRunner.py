# =============================================================================
# E2-6 · Ejecuta un paso del pipeline y deja su resumen como XCom
# =============================================================================
import argparse
import json
import subprocess
import sys
import time

summaryPrefixes = ("extractionSummary ", "warehouseRunSummary ")


def parseSummaryLine(line: str) -> dict | None:
    for prefix in summaryPrefixes:
        if line.startswith(prefix):
            try:
                payload = json.loads(line[len(prefix):])
            except json.JSONDecodeError:
                return None
            # El extractor no declara "status": si emitió su resumen, el lote quedó confirmado.
            if prefix == "extractionSummary ":
                payload = {"stage": "extract", "status": "committed", **payload}
            return payload
    return None


def runPipelineStep(stepName: str, command: list[str], requiredStatuses: list[str]) -> int:
    startedAt = time.monotonic()
    summaries: list[dict] = []
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding="utf-8", errors="replace", bufsize=1)
    for line in process.stdout:
        sys.stdout.write(line)
        summary = parseSummaryLine(line.rstrip("\n"))
        if summary is not None:
            summaries.append(summary)
    exitCode = process.wait()

    # El estado del paso es el del último resumen de SU etapa (los de
    # "recovery" que emite la recuperación previa se conservan aparte).
    ownSummaries = [summary for summary in summaries if summary.get("stage") != "recovery"]
    stepStatus = ownSummaries[-1].get("status") if ownSummaries else None
    expectationError = None
    if exitCode == 0 and requiredStatuses and stepStatus not in requiredStatuses:
        expectationError = (f"{stepName}: terminó con estado {stepStatus!r}, se esperaba uno de "
                            f"{requiredStatuses}; no se marca como exitoso.")
        print(expectationError, flush=True)

    result = {
        "stepName": stepName,
        "exitCode": exitCode,
        "stepStatus": stepStatus,
        "elapsedSeconds": round(time.monotonic() - startedAt, 3),
        "summaries": summaries,
        "expectationError": expectationError,
    }
    print(json.dumps(result, ensure_ascii=False, default=str), flush=True)
    if exitCode != 0:
        return exitCode
    return 1 if expectationError else 0


def parseArguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Ejecuta un paso del pipeline y resume su salida (E2-6).")
    parser.add_argument("--stepName", required=True)
    parser.add_argument("--requireStatus", action="append", default=[],
                        help="Estado final aceptable del paso; repetible.")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="Comando del paso, después de --.")
    arguments = parser.parse_args()
    if arguments.command and arguments.command[0] == "--":
        arguments.command = arguments.command[1:]
    if not arguments.command:
        parser.error("falta el comando del paso después de --")
    return arguments


if __name__ == "__main__":
    parsedArguments = parseArguments()
    sys.exit(runPipelineStep(parsedArguments.stepName, parsedArguments.command, parsedArguments.requireStatus))
