-- =============================================================================
-- MediCitas · Etapa 2 · Estado de control de la extracción (base analyticsControl)
-- =============================================================================
-- E2-2 · El punto de control vive FUERA del OLTP (la cuenta de extracción no
-- escribe en el origen) y en una base transaccional: avanzar el punto de
-- control y cerrar el lote ocurren en la MISMA transacción, así no puede
-- quedar uno sin el otro. Idempotente: el extractor lo aplica en cada ejecución.

-- -----------------------------------------------------------------------------
-- E2-2 · Último "changeSequence" extraído con éxito, por origen
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS "extractionCheckpoints" (
    "sourceName"         text        PRIMARY KEY,
    "lastChangeSequence" bigint      NOT NULL CHECK ("lastChangeSequence" >= 0),
    "lastBatchID"        text        NOT NULL,
    "updatedAt"          timestamptz NOT NULL DEFAULT now()
);

-- -----------------------------------------------------------------------------
-- E2-3 · Registro de lotes: cada intento deja rastro, también los fallidos
-- -----------------------------------------------------------------------------
-- Ciclo: started → written → committed. Un lote solo está LISTO para el ETL
-- en "committed" (archivos completos, validados, publicados y con el punto de
-- control avanzado). "failed" = error controlado; "abandoned" = escritura
-- interrumpida descartada en la recuperación.
CREATE TABLE IF NOT EXISTS "extractionBatches" (
    "batchID"                     text        PRIMARY KEY,
    "sourceName"                  text        NOT NULL,
    "batchKind"                   text        NOT NULL CHECK ("batchKind" IN ('initial', 'incremental')),
    "fromChangeSequenceExclusive" bigint      NOT NULL,
    "toChangeSequenceInclusive"   bigint,
    "status"                      text        NOT NULL
        CHECK ("status" IN ('started', 'written', 'committed', 'failed', 'abandoned')),
    "appointmentCount"            integer,
    "batchPath"                   text,
    "manifestSha256"              text,
    "writePauseMilliseconds"      integer,
    "startedAt"                   timestamptz NOT NULL DEFAULT now(),
    "finishedAt"                  timestamptz,
    "failureReason"               text,
    CONSTRAINT "extractionBatchesWindowOrdered" CHECK (
        "toChangeSequenceInclusive" IS NULL
     OR "toChangeSequenceInclusive" >= "fromChangeSequenceExclusive"
    ),
    CONSTRAINT "extractionBatchesCommittedComplete" CHECK (
        "status" <> 'committed'
     OR ("toChangeSequenceInclusive" IS NOT NULL AND "batchPath" IS NOT NULL
         AND "manifestSha256" IS NOT NULL AND "finishedAt" IS NOT NULL)
    )
);

-- E2-3 · Dos lotes confirmados con citas no pueden arrancar en el mismo punto:
-- el motor impide publicar dos veces la misma ventana aunque falle la lógica.
CREATE UNIQUE INDEX IF NOT EXISTS "extractionBatchesCommittedWindowUnique"
    ON "extractionBatches" ("sourceName", "fromChangeSequenceExclusive")
    WHERE "status" = 'committed'
      AND "toChangeSequenceInclusive" > "fromChangeSequenceExclusive";

CREATE INDEX IF NOT EXISTS "extractionBatchesPendingStatus"
    ON "extractionBatches" ("sourceName", "status")
    WHERE "status" IN ('started', 'written');
