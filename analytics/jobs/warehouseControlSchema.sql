-- =============================================================================
-- MediCitas · Etapa 2 · Estado de aplicación al warehouse (base analyticsControl)
-- =============================================================================
-- E2-2 · La aplicación de un lote al warehouse tiene su PROPIO estado, separado
-- del de extracción ("extractionBatches"): un lote extraído y confirmado puede
-- estar pendiente, en curso o publicado en el warehouse, y se reintenta sin
-- volver a extraerlo. Idempotente: los jobs lo aplican en cada ejecución.

-- -----------------------------------------------------------------------------
-- E2-6, E2-8 · Una publicación = un intento de aplicar un lote
-- -----------------------------------------------------------------------------
-- Ciclo: staging → staged → validated → publishing → published.
-- "abandoned": preparación interrumpida o reemplazada, nunca visible.
-- "failed": la validación rechazó lo preparado; nada se publicó.
-- Las cantidades son el registro por ejecución que pide E2-6.
CREATE TABLE IF NOT EXISTS "warehousePublications" (
    "publicationID"         text        PRIMARY KEY,
    "sourceName"            text        NOT NULL,
    "batchID"               text        NOT NULL,
    "isReprocess"           boolean     NOT NULL,
    "status"                text        NOT NULL CHECK ("status" IN
        ('staging', 'staged', 'validated', 'publishing', 'published', 'abandoned', 'failed')),
    "batchToChangeSequence" bigint      NOT NULL,
    "batchCutAt"            timestamptz NOT NULL,
    "appliesDimensions"     boolean,
    "readCount"             integer,
    "rejectedCount"         integer,
    "duplicateCount"        integer,
    "validCount"            integer,
    "appliedCount"          integer,
    "affectedPartitions"    text[],
    "stagingPath"           text        NOT NULL,
    "runLabel"              text,
    "startedAt"             timestamptz NOT NULL DEFAULT now(),
    "stagedAt"              timestamptz,
    "validatedAt"           timestamptz,
    "publishingStartedAt"   timestamptz,
    "publishedAt"           timestamptz,
    "failureReason"         text
);

-- E2-6 · A lo sumo una publicación en curso por origen: el motor impide dos
-- cargas solapadas aunque falle el control de concurrencia de Airflow.
CREATE UNIQUE INDEX IF NOT EXISTS "warehousePublicationsOneActive"
    ON "warehousePublications" ("sourceName")
    WHERE "status" IN ('staging', 'staged', 'validated', 'publishing');

-- -----------------------------------------------------------------------------
-- E2-8 · Registro de particiones pendientes y completadas de cada publicación
-- -----------------------------------------------------------------------------
-- Una fila por partición del hecho o de la cuarentena, y por dimensión
-- completa ("partitionValue" = ''). La publicación solo termina cuando todas
-- están "completed"; una caída deja aquí exactamente lo que falta.
CREATE TABLE IF NOT EXISTS "warehousePublicationItems" (
    "publicationID"    text        NOT NULL REFERENCES "warehousePublications" ("publicationID"),
    "tableName"        text        NOT NULL,
    "partitionValue"   text        NOT NULL,
    "action"           text        NOT NULL CHECK ("action" IN ('replace', 'drop')),
    "expectedRowCount" bigint      NOT NULL,
    "stagingPath"      text,
    "targetPath"       text,
    "status"           text        NOT NULL DEFAULT 'pending' CHECK ("status" IN ('pending', 'completed')),
    "completedAt"      timestamptz,
    PRIMARY KEY ("publicationID", "tableName", "partitionValue")
);

-- -----------------------------------------------------------------------------
-- §5, E2-8 · Hasta qué lote se aplicaron las instantáneas de dimensiones
-- -----------------------------------------------------------------------------
-- Una instantánea de un lote anterior o igual no se vuelve a comparar: así un
-- reproceso no reabre ni revierte la historia del SCD. "dimensionCutAt" es la
-- cota inferior del inicio de vigencia de una versión nueva.
CREATE TABLE IF NOT EXISTS "warehouseState" (
    "sourceName"                text        PRIMARY KEY,
    "dimensionToChangeSequence" bigint      NOT NULL,
    "dimensionCutAt"            timestamptz NOT NULL,
    "dimensionBatchID"          text        NOT NULL,
    "lastPublicationID"         text        NOT NULL,
    "updatedAt"                 timestamptz NOT NULL DEFAULT now()
);
