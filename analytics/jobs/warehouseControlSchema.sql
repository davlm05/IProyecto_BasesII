-- =============================================================================
-- MediCitas · Etapa 2 · Estado de aplicación al warehouse (base analyticsControl)
-- =============================================================================

-- -----------------------------------------------------------------------------
-- E2-6, E2-8 · Una publicación = un intento de aplicar un lote
-- -----------------------------------------------------------------------------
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

CREATE UNIQUE INDEX IF NOT EXISTS "warehousePublicationsOneActive"
    ON "warehousePublications" ("sourceName")
    WHERE "status" IN ('staging', 'staged', 'validated', 'publishing');

-- -----------------------------------------------------------------------------
-- E2-8 · Registro de particiones pendientes y completadas de cada publicación
-- -----------------------------------------------------------------------------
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
CREATE TABLE IF NOT EXISTS "warehouseState" (
    "sourceName"                text        PRIMARY KEY,
    "dimensionToChangeSequence" bigint      NOT NULL,
    "dimensionCutAt"            timestamptz NOT NULL,
    "dimensionBatchID"          text        NOT NULL,
    "lastPublicationID"         text        NOT NULL,
    "updatedAt"                 timestamptz NOT NULL DEFAULT now()
);

-- -----------------------------------------------------------------------------
-- E2-6, E2-8 · Una publicación puede aplicar varios lotes consecutivos
-- -----------------------------------------------------------------------------
ALTER TABLE "warehousePublications" ADD COLUMN IF NOT EXISTS "batchIDs" text[];
ALTER TABLE "warehousePublications" ADD COLUMN IF NOT EXISTS "batchCount" integer;
UPDATE "warehousePublications" SET "batchIDs" = ARRAY["batchID"], "batchCount" = 1
 WHERE "batchIDs" IS NULL;
CREATE INDEX IF NOT EXISTS "warehousePublicationsBatchIDs"
    ON "warehousePublications" USING gin ("batchIDs");
