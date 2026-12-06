-- =============================================================================
-- MediCitas · Etapa 2 · Registro por ejecución del DAG (base analyticsControl)
-- =============================================================================
CREATE TABLE IF NOT EXISTS "pipelineRuns" (
    "runID"                     text        PRIMARY KEY,
    "dagID"                     text        NOT NULL,
    "runType"                   text        NOT NULL,
    "sourceName"                text        NOT NULL,
    "runMode"                   text        NOT NULL,
    "requestedBatchID"          text,
    "extractedBatchID"          text,
    "extractedAppointmentCount" integer,
    "batchIDs"                  text[]      NOT NULL DEFAULT '{}',
    "publicationIDs"            text[]      NOT NULL DEFAULT '{}',
    "readCount"                 integer,
    "validCount"                integer,
    "rejectedCount"             integer,
    "duplicateCount"            integer,
    "appliedCount"              integer,
    "affectedPartitions"        text[]      NOT NULL DEFAULT '{}',
    "taskStates"                jsonb       NOT NULL,
    "taskSeconds"               jsonb       NOT NULL,
    "status"                    text        NOT NULL CHECK ("status" IN ('success', 'nothingToDo', 'failed')),
    "failureReason"             text,
    "startedAt"                 timestamptz,
    "finishedAt"                timestamptz NOT NULL DEFAULT now(),
    "details"                   jsonb       NOT NULL
);
