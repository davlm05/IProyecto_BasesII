# =============================================================================
# §4 · Conjunto de control: lotes crudos sintéticos verificables a mano
# =============================================================================
# Escribe tres lotes con el mismo formato y manifiesto que el extractor real
# (extractionSchema.py + buildManifest), para que el ETL los consuma igual que
# un lote del OLTP. No pasan por el OLTP a propósito: traen lo que el OLTP no
# admite y el extractor nunca publicaría (filas duplicadas dentro del lote,
# obligatorios vacíos, estados desconocidos, referencias rotas), que es lo que
# el ETL debe defender por sí mismo (E2-5, CA3, CA5).
#
# Los resultados esperados NO salen de aquí: están calculados a mano en
# expectedResults.json y docs/etapa2/ConjuntoControl.md (R5). Este archivo solo
# declara los datos; cada fila lleva el caso que cubre.
#
# Uso (desde analytics/):  python -m controlData.buildControlBatches
import argparse
import csv
import json
from datetime import datetime, timedelta
from pathlib import Path

from extraction.extractAppointmentsBatch import buildManifest, computeFileSha256
from extraction.extractionSchema import (
    appointmentStatusesEntity,
    appointmentsEntity,
    clinicsEntity,
    extractionEntities,
    professionalsEntity,
    servicesEntity,
    specialtiesEntity,
)

defaultOutputDirectory = Path(__file__).resolve().parent / "batches"

# -----------------------------------------------------------------------------
# Identificadores con patrón legible: CCCCCCCC-TTTT-cccc-...-NNNN
# (clínica, tipo de entidad, "cccc" = conjunto de control, número)
# -----------------------------------------------------------------------------
def controlID(clinicPrefix: str, entityType: str, number: int) -> str:
    return f"{clinicPrefix}-{entityType}-cccc-0000-{number:012d}"


clinicNorte = controlID("11111111", "0001", 1)
clinicSur = controlID("22222222", "0001", 1)
clinicAndina = controlID("33333333", "0001", 1)

specialtyGeneralMedicine = controlID("00000000", "0010", 1)
specialtyPediatrics = controlID("00000000", "0010", 2)
specialtyDermatology = controlID("00000000", "0010", 3)
specialtyCardiology = controlID("00000000", "0010", 4)

professionalAna = controlID("11111111", "0020", 1)    # §5 cambia generalMedicine → pediatrics (lote 2)
professionalBruno = controlID("11111111", "0020", 2)
professionalCarla = controlID("22222222", "0020", 1)
professionalDiego = controlID("22222222", "0020", 2)  # tipo 1: cambia el nombre (lote 3)
professionalElena = controlID("33333333", "0020", 1)  # §5 cambia pediatrics → generalMedicine (lote 3, cota)
professionalUnknown = controlID("11111111", "0020", 99)

serviceNorteGeneral = controlID("11111111", "0030", 1)
serviceNortePediatrics = controlID("11111111", "0030", 2)
serviceNorteDermatology = controlID("11111111", "0030", 3)
serviceSurCardiology = controlID("22222222", "0030", 1)
serviceSurGeneral = controlID("22222222", "0030", 2)
serviceAndinaPediatrics = controlID("33333333", "0030", 1)
serviceAndinaGeneral = controlID("33333333", "0030", 2)


def appointmentNorte(number: int) -> str:
    return controlID("11111111", "0050", number)


def appointmentSur(number: int) -> str:
    return controlID("22222222", "0050", number)


def appointmentAndina(number: int) -> str:
    return controlID("33333333", "0050", number)


serviceDurations = {
    serviceNorteGeneral: 30, serviceNortePediatrics: 30, serviceNorteDermatology: 45,
    serviceSurCardiology: 60, serviceSurGeneral: 30,
    serviceAndinaPediatrics: 30, serviceAndinaGeneral: 30,
}

# -----------------------------------------------------------------------------
# Lotes: ventanas contiguas y cortes (UTC, reloj del OLTP)
# -----------------------------------------------------------------------------
batchInitial = "20260120T120000000000Z-control1"
batchSecond = "20260220T120000000000Z-control2"
batchThird = "20260405T120000000000Z-control3"

batchDefinitions = (
    # (batchID, batchKind, desde exclusivo, hasta inclusivo, cutAt)
    (batchInitial, "initial", 0, 100, "2026-01-20T12:00:00+00:00"),
    (batchSecond, "incremental", 100, 200, "2026-02-20T12:00:00+00:00"),
    (batchThird, "incremental", 200, 300, "2026-04-05T12:00:00+00:00"),
)


def utc(value: str) -> str:
    """'2026-01-12 15:00' → formato del lote ('2026-01-12T15:00:00.000000Z')."""
    return datetime.strptime(value, "%Y-%m-%d %H:%M").strftime("%Y-%m-%dT%H:%M:%S.000000Z")


def addMinutes(value: str, minutes: int) -> str:
    moment = datetime.strptime(value, "%Y-%m-%d %H:%M")
    return (moment.timestamp() + minutes * 60, moment)[1].replace() and \
        datetime.fromtimestamp(moment.timestamp() + minutes * 60).strftime("%Y-%m-%d %H:%M")


def appointment(clinicID: str, appointmentID: str, professionalID: str, serviceID: str, status: str,
                startAt: str, createdAt: str, updatedAt: str, changeSequence: int, *,
                cancelledAt: str = "", outcomeRecordedAt: str = "", rescheduledTo: str = "",
                endAt: str | None = None) -> dict:
    duration = serviceDurations.get(serviceID, 30)
    return {
        "clinicID": clinicID,
        "appointmentID": appointmentID,
        "professionalID": professionalID,
        "serviceID": serviceID,
        "appointmentStatusPK": status,
        "startAt": utc(startAt),
        "endAt": endAt if endAt is not None else utc(addMinutes(startAt, duration)),
        "durationMinutes": str(duration),
        "createdAt": utc(createdAt) if len(createdAt) == 16 else createdAt,
        "updatedAt": utc(updatedAt),
        "cancelledAt": utc(cancelledAt) if cancelledAt else "",
        "outcomeRecordedAt": utc(outcomeRecordedAt) if outcomeRecordedAt else "",
        "rescheduledToAppointmentID": rescheduledTo,
        "changeSequence": str(changeSequence),
    }


# -----------------------------------------------------------------------------
# Citas por lote. Hora en UTC; Norte y Sur están en UTC−6, Andina en UTC−5.
# -----------------------------------------------------------------------------
appointmentsByBatch = {
    batchInitial: [
        # Norte · enero
        appointment(clinicNorte, appointmentNorte(1), professionalAna, serviceNorteGeneral, "attended",
                    "2026-01-12 15:00", "2026-01-05 15:00", "2026-01-12 15:40", 10,
                    outcomeRecordedAt="2026-01-12 15:40"),
        appointment(clinicNorte, appointmentNorte(2), professionalAna, serviceNorteGeneral, "absent",
                    "2026-01-14 16:00", "2026-01-06 16:00", "2026-01-14 17:00", 11,
                    outcomeRecordedAt="2026-01-14 17:00"),
        appointment(clinicNorte, appointmentNorte(3), professionalBruno, serviceNorteDermatology, "cancelled",
                    "2026-01-15 20:00", "2026-01-10 20:00", "2026-01-13 10:00", 12,
                    cancelledAt="2026-01-13 10:00"),
        # E2-5 · Frontera de zona horaria: 2026-02-01 03:00 UTC = 31 de enero 21:00 local → enero.
        # §5 · Reservada antes del cambio de especialidad y atendida después (lote 2): sigue en la versión 1.
        appointment(clinicNorte, appointmentNorte(4), professionalAna, serviceNorteGeneral, "reserved",
                    "2026-02-01 03:00", "2026-01-15 03:00", "2026-01-15 03:00", 13),
        appointment(clinicNorte, appointmentNorte(5), professionalBruno, serviceNorteDermatology, "reserved",
                    "2026-02-03 15:00", "2026-01-16 15:00", "2026-01-16 15:00", 14),
        appointment(clinicNorte, appointmentNorte(7), professionalAna, serviceNorteGeneral, "reserved",
                    "2026-02-04 16:00", "2026-01-18 16:00", "2026-01-18 16:00", 15),
        # Sur · enero y febrero
        appointment(clinicSur, appointmentSur(1), professionalCarla, serviceSurCardiology, "attended",
                    "2026-01-08 14:00", "2026-01-02 14:00", "2026-01-08 15:00", 20,
                    outcomeRecordedAt="2026-01-08 15:00"),
        appointment(clinicSur, appointmentSur(2), professionalCarla, serviceSurCardiology, "attended",
                    "2026-01-09 14:00", "2026-01-02 15:00", "2026-01-09 15:00", 21,
                    outcomeRecordedAt="2026-01-09 15:00"),
        appointment(clinicSur, appointmentSur(3), professionalDiego, serviceSurGeneral, "absent",
                    "2026-01-09 16:00", "2026-01-03 16:00", "2026-01-09 17:00", 22,
                    outcomeRecordedAt="2026-01-09 17:00"),
        appointment(clinicSur, appointmentSur(4), professionalDiego, serviceSurGeneral, "cancelled",
                    "2026-01-12 16:00", "2026-01-07 16:00", "2026-01-10 12:00", 23,
                    cancelledAt="2026-01-10 12:00"),
        # E2-8 · Reprogramación dentro del mismo lote: la nueva (Sur-6) y la original (Sur-5) con versiones consecutivas.
        appointment(clinicSur, appointmentSur(6), professionalDiego, serviceSurGeneral, "reserved",
                    "2026-02-05 16:00", "2026-01-14 16:00", "2026-01-14 16:00", 25),
        appointment(clinicSur, appointmentSur(5), professionalDiego, serviceSurGeneral, "rescheduled",
                    "2026-01-15 16:00", "2026-01-08 16:00", "2026-01-14 16:00", 26,
                    rescheduledTo=appointmentSur(6)),
        appointment(clinicSur, appointmentSur(7), professionalCarla, serviceSurCardiology, "reserved",
                    "2026-02-10 14:00", "2026-01-19 14:00", "2026-01-19 14:00", 27),
        # CA5 · Inválido en la carga inicial: profesional vacío → missingRequiredField:professionalID.
        appointment(clinicNorte, appointmentNorte(91), "", serviceNorteGeneral, "reserved",
                    "2026-01-28 15:00", "2026-01-19 15:00", "2026-01-19 15:00", 30),
    ],
    batchSecond: [
        # CA3/CA5 · Desenlace de una cita que ya estaba en el warehouse (versión 13 → 110).
        appointment(clinicNorte, appointmentNorte(4), professionalAna, serviceNorteGeneral, "attended",
                    "2026-02-01 03:00", "2026-01-15 03:00", "2026-02-01 03:40", 110,
                    outcomeRecordedAt="2026-02-01 03:40"),
        # E2-8 · Reprogramación de una cita ya publicada: Norte-5 → Norte-6, mismo lote.
        appointment(clinicNorte, appointmentNorte(5), professionalBruno, serviceNorteDermatology, "rescheduled",
                    "2026-02-03 15:00", "2026-01-16 15:00", "2026-02-02 18:00", 111,
                    rescheduledTo=appointmentNorte(6)),
        appointment(clinicNorte, appointmentNorte(6), professionalBruno, serviceNorteDermatology, "reserved",
                    "2026-02-17 15:00", "2026-02-02 18:00", "2026-02-02 18:00", 112),
        # CA3 · Duplicados dentro del lote: dos versiones de Norte-7 (108 y 113) y una copia exacta de la 113.
        # Gana la 113 (cancelada); la 108 y la copia no producen otro hecho.
        appointment(clinicNorte, appointmentNorte(7), professionalAna, serviceNorteGeneral, "reserved",
                    "2026-02-04 16:00", "2026-01-18 16:00", "2026-01-25 09:00", 108),
        appointment(clinicNorte, appointmentNorte(7), professionalAna, serviceNorteGeneral, "cancelled",
                    "2026-02-04 16:00", "2026-01-18 16:00", "2026-02-02 12:00", 113,
                    cancelledAt="2026-02-02 12:00"),
        appointment(clinicNorte, appointmentNorte(7), professionalAna, serviceNorteGeneral, "cancelled",
                    "2026-02-04 16:00", "2026-01-18 16:00", "2026-02-02 12:00", 113,
                    cancelledAt="2026-02-02 12:00"),
        # §5 · Reservadas después del cambio de especialidad de Ana (vigente desde 2026-02-10 15:00): versión 2.
        appointment(clinicNorte, appointmentNorte(8), professionalAna, serviceNortePediatrics, "reserved",
                    "2026-02-24 15:00", "2026-02-12 15:00", "2026-02-12 15:00", 114),
        appointment(clinicNorte, appointmentNorte(9), professionalAna, serviceNortePediatrics, "reserved",
                    "2026-03-10 15:00", "2026-02-15 15:00", "2026-02-15 15:00", 115),
        # CA5 · Inválidos, uno por motivo (cada fila tiene un solo defecto).
        appointment(clinicNorte, appointmentNorte(92), professionalBruno, serviceNorteDermatology, "confirmed",
                    "2026-02-16 15:00", "2026-02-09 15:00", "2026-02-09 15:00", 117),
        appointment(clinicNorte, appointmentNorte(93), professionalUnknown, serviceNorteGeneral, "reserved",
                    "2026-02-16 16:00", "2026-02-09 16:00", "2026-02-09 16:00", 118),
        appointment(clinicNorte, appointmentNorte(94), professionalBruno, serviceNorteDermatology, "reserved",
                    "2026-02-16 17:00", "2026-02-09 17:00", "2026-02-09 17:00", 119,
                    endAt=utc("2026-02-16 16:30")),
        appointment(clinicNorte, appointmentNorte(95), professionalBruno, serviceNorteDermatology, "reserved",
                    "2040-01-10 15:00", "2026-02-09 18:00", "2026-02-09 18:00", 120),
        # Servicio de la clínica Sur referido desde Norte: no existe ("clinicID", "serviceID").
        appointment(clinicNorte, appointmentNorte(96), professionalAna, serviceSurGeneral, "reserved",
                    "2026-02-16 19:00", "2026-02-11 19:00", "2026-02-11 19:00", 121),
        appointment(clinicNorte, appointmentNorte(97), professionalBruno, serviceNorteDermatology, "reserved",
                    "2026-02-18 15:00", "2026-02-30T10:00:00.000000Z", "2026-02-11 20:00", 122),
        # Sur · desenlaces de febrero
        appointment(clinicSur, appointmentSur(6), professionalDiego, serviceSurGeneral, "absent",
                    "2026-02-05 16:00", "2026-01-14 16:00", "2026-02-05 17:00", 130,
                    outcomeRecordedAt="2026-02-05 17:00"),
        appointment(clinicSur, appointmentSur(7), professionalCarla, serviceSurCardiology, "attended",
                    "2026-02-10 14:00", "2026-01-19 14:00", "2026-02-10 15:00", 131,
                    outcomeRecordedAt="2026-02-10 15:00"),
        # Andina · febrero (UTC−5)
        appointment(clinicAndina, appointmentAndina(1), professionalElena, serviceAndinaPediatrics, "cancelled",
                    "2026-02-09 14:00", "2026-02-01 14:00", "2026-02-08 12:00", 140,
                    cancelledAt="2026-02-08 12:00"),
        appointment(clinicAndina, appointmentAndina(2), professionalElena, serviceAndinaPediatrics, "reserved",
                    "2026-02-11 14:00", "2026-02-02 14:00", "2026-02-02 14:00", 141),
        # §5 · Creada el 19-feb, después del updatedAt (18-feb) del cambio de Elena pero antes del corte
        # anterior al lote que lo revela (20-feb): por la cota queda en la versión 1 (pediatrics).
        appointment(clinicAndina, appointmentAndina(5), professionalElena, serviceAndinaPediatrics, "reserved",
                    "2026-02-26 14:00", "2026-02-19 14:00", "2026-02-19 14:00", 142),
    ],
    batchThird: [
        appointment(clinicNorte, appointmentNorte(6), professionalBruno, serviceNorteDermatology, "attended",
                    "2026-02-17 15:00", "2026-02-02 18:00", "2026-02-17 15:50", 201,
                    outcomeRecordedAt="2026-02-17 15:50"),
        # CA5 · Versión que el reproceso del lote 2 (114, reservada) no puede revertir.
        appointment(clinicNorte, appointmentNorte(8), professionalAna, serviceNortePediatrics, "attended",
                    "2026-02-24 15:00", "2026-02-12 15:00", "2026-02-24 15:30", 202,
                    outcomeRecordedAt="2026-02-24 15:30"),
        appointment(clinicNorte, appointmentNorte(9), professionalAna, serviceNortePediatrics, "absent",
                    "2026-03-10 15:00", "2026-02-15 15:00", "2026-03-10 16:00", 203,
                    outcomeRecordedAt="2026-03-10 16:00"),
        # Cita en el pasado sin desenlace registrado: queda reservada.
        appointment(clinicNorte, appointmentNorte(10), professionalAna, serviceNortePediatrics, "reserved",
                    "2026-03-26 15:00", "2026-03-01 15:00", "2026-03-01 15:00", 204),
        appointment(clinicNorte, appointmentNorte(11), professionalBruno, serviceNorteDermatology, "attended",
                    "2026-03-05 21:00", "2026-02-26 21:00", "2026-03-05 21:50", 205,
                    outcomeRecordedAt="2026-03-05 21:50"),
        # E2-8 · Creada y reprogramada dentro de la misma ventana: la única de Andina en marzo.
        appointment(clinicAndina, appointmentAndina(4), professionalElena, serviceAndinaGeneral, "reserved",
                    "2026-04-13 14:00", "2026-03-10 14:00", "2026-03-10 14:00", 211),
        appointment(clinicAndina, appointmentAndina(3), professionalElena, serviceAndinaGeneral, "rescheduled",
                    "2026-03-16 14:00", "2026-03-02 14:00", "2026-03-10 14:00", 212,
                    rescheduledTo=appointmentAndina(4)),
        appointment(clinicAndina, appointmentAndina(5), professionalElena, serviceAndinaPediatrics, "attended",
                    "2026-02-26 14:00", "2026-02-19 14:00", "2026-02-26 14:30", 213,
                    outcomeRecordedAt="2026-02-26 14:30"),
    ],
}

# -----------------------------------------------------------------------------
# Instantáneas de dimensiones (las mismas en cada lote salvo lo indicado)
# -----------------------------------------------------------------------------
catalogCreatedAt = "2025-12-01 12:00"

clinicRows = [
    {"clinicID": clinicNorte, "code": "control-norte", "name": "Clínica Control Norte",
     "timeZone": "America/Costa_Rica"},
    {"clinicID": clinicSur, "code": "control-sur", "name": "Clínica Control Sur",
     "timeZone": "America/Costa_Rica"},
    {"clinicID": clinicAndina, "code": "control-andina", "name": "Clínica Control Andina",
     "timeZone": "America/Bogota"},
]

specialtyRows = [
    {"specialtyID": specialtyGeneralMedicine, "code": "generalMedicine", "name": "Medicina general"},
    {"specialtyID": specialtyPediatrics, "code": "pediatrics", "name": "Pediatria"},
    {"specialtyID": specialtyDermatology, "code": "dermatology", "name": "Dermatologia"},
    {"specialtyID": specialtyCardiology, "code": "cardiology", "name": "Cardiologia"},
]

serviceRows = [
    (clinicNorte, serviceNorteGeneral, specialtyGeneralMedicine, "Consulta general"),
    (clinicNorte, serviceNortePediatrics, specialtyPediatrics, "Consulta pediatrica"),
    (clinicNorte, serviceNorteDermatology, specialtyDermatology, "Consulta dermatologica"),
    (clinicSur, serviceSurCardiology, specialtyCardiology, "Consulta cardiologica"),
    (clinicSur, serviceSurGeneral, specialtyGeneralMedicine, "Consulta general"),
    (clinicAndina, serviceAndinaPediatrics, specialtyPediatrics, "Consulta pediatrica"),
    (clinicAndina, serviceAndinaGeneral, specialtyGeneralMedicine, "Consulta general"),
]


def professionalSnapshot(batchID: str) -> list[dict]:
    """§5 · El historial de especialidad que la capa analítica debe reconstruir."""
    isAfterInitial = batchID != batchInitial
    isThird = batchID == batchThird
    return [
        # Ana: generalMedicine en el lote 1; pediatrics desde el lote 2 (updatedAt 2026-02-10 15:00).
        (clinicNorte, professionalAna, specialtyPediatrics if isAfterInitial else specialtyGeneralMedicine,
         "Dra. Ana Control", "2026-02-10 15:00" if isAfterInitial else catalogCreatedAt),
        (clinicNorte, professionalBruno, specialtyDermatology, "Dr. Bruno Control", catalogCreatedAt),
        (clinicSur, professionalCarla, specialtyCardiology, "Dra. Carla Control", catalogCreatedAt),
        # Diego: solo cambia el nombre en el lote 3 → tipo 1, sin versión nueva.
        (clinicSur, professionalDiego, specialtyGeneralMedicine,
         "Dr. Diego Control Rojas" if isThird else "Dr. Diego Control",
         "2026-03-15 12:00" if isThird else catalogCreatedAt),
        # Elena: el lote 3 revela generalMedicine con updatedAt 2026-02-18 14:00, anterior al corte
        # del lote 2 (transacción confirmada tarde): la vigencia nueva empieza en ese corte.
        (clinicAndina, professionalElena, specialtyGeneralMedicine if isThird else specialtyPediatrics,
         "Dra. Elena Control", "2026-02-18 14:00" if isThird else catalogCreatedAt),
    ]


appointmentStatusRows = [
    {"appointmentStatusPK": "reserved", "name": "Reservada", "isFinal": "false", "occupiesSlot": "true"},
    {"appointmentStatusPK": "attended", "name": "Atendida", "isFinal": "true", "occupiesSlot": "true"},
    {"appointmentStatusPK": "absent", "name": "Ausente", "isFinal": "true", "occupiesSlot": "true"},
    {"appointmentStatusPK": "cancelled", "name": "Cancelada", "isFinal": "true", "occupiesSlot": "false"},
    {"appointmentStatusPK": "rescheduled", "name": "Reprogramada", "isFinal": "true", "occupiesSlot": "false"},
]


def buildEntityRows(batchID: str) -> dict[str, list[dict]]:
    created = utc(catalogCreatedAt)
    return {
        appointmentsEntity.name: appointmentsByBatch[batchID],
        clinicsEntity.name: [
            {**row, "isActive": "true", "createdAt": created, "updatedAt": created} for row in clinicRows
        ],
        professionalsEntity.name: [
            {"clinicID": clinicID, "professionalID": professionalID, "specialtyID": specialtyID,
             "fullName": fullName, "isActive": "true", "createdAt": created, "updatedAt": utc(updatedAt)}
            for clinicID, professionalID, specialtyID, fullName, updatedAt in professionalSnapshot(batchID)
        ],
        servicesEntity.name: [
            {"clinicID": clinicID, "serviceID": serviceID, "specialtyID": specialtyID, "name": name,
             "durationMinutes": str(serviceDurations[serviceID]), "isActive": "true",
             "createdAt": created, "updatedAt": created}
            for clinicID, serviceID, specialtyID, name in serviceRows
        ],
        specialtiesEntity.name: specialtyRows,
        appointmentStatusesEntity.name: appointmentStatusRows,
    }


def writeControlEntityFile(path: Path, columnNames: list[str], rows: list[dict]) -> None:
    # Mismo formato que COPY ... FORCE_QUOTE *: valores no nulos entre comillas,
    # NULL como campo vacío sin comillas (Extraccion.md §3).
    with path.open("w", encoding="utf-8", newline="") as fileHandle:
        fileHandle.write(",".join(f'"{name}"' for name in columnNames) + "\n")
        for row in rows:
            fields = []
            for name in columnNames:
                value = row[name]
                fields.append("" if value == "" else '"' + value.replace('"', '""') + '"')
            fileHandle.write(",".join(fields) + "\n")


def buildControlBatches(outputDirectory: Path) -> None:
    outputDirectory.mkdir(parents=True, exist_ok=True)
    for batchID, batchKind, fromSequence, toSequence, cutAt in batchDefinitions:
        batchDirectory = outputDirectory / batchID
        batchDirectory.mkdir(exist_ok=True)
        entityStatistics = {}
        rowsByEntity = buildEntityRows(batchID)
        for entity in extractionEntities:
            rows = rowsByEntity[entity.name]
            filePath = batchDirectory / entity.fileName
            writeControlEntityFile(filePath, entity.columnNames(), rows)
            entityStatistics[entity.name] = {"recordCount": len(rows), "sha256": computeFileSha256(filePath)}
        manifest = buildManifest(batchID, batchKind, fromSequence, toSequence,
                                 datetime.fromisoformat(cutAt), entityStatistics)
        manifest["controlDataSet"] = True
        (batchDirectory / "manifest.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"{batchID}: {entityStatistics[appointmentsEntity.name]['recordCount']} citas")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Escribe los lotes del conjunto de control (§4).")
    parser.add_argument("--outputDirectory", type=Path, default=defaultOutputDirectory)
    buildControlBatches(parser.parse_args().outputDirectory)
