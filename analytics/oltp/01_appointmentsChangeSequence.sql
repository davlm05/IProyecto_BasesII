-- =============================================================================
-- MediCitas · Etapa 2 · 01 · Versión monotónica de citas y corte de extracción
-- =============================================================================

SET ROLE "medicitasOwner";

BEGIN;

-- -----------------------------------------------------------------------------
-- E2-1 · Secuencia global de cambios
-- -----------------------------------------------------------------------------
CREATE SEQUENCE IF NOT EXISTS "appointmentChangeSequence" AS bigint;

REVOKE ALL ON SEQUENCE "appointmentChangeSequence" FROM PUBLIC;

-- -----------------------------------------------------------------------------
-- E2-1 · Columna y relleno de las citas existentes
-- -----------------------------------------------------------------------------
ALTER TABLE "appointments"
    ADD COLUMN IF NOT EXISTS "changeSequence" bigint
        DEFAULT nextval('"appointmentChangeSequence"');

ALTER TABLE "appointments" ALTER COLUMN "changeSequence" DROP DEFAULT;
ALTER TABLE "appointments" ALTER COLUMN "changeSequence" SET NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS "appointmentsChangeSequenceUnique"
    ON "appointments" ("changeSequence");

-- -----------------------------------------------------------------------------
-- E2-1 · appointmentsAssignChangeSequence
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION "appointmentsAssignChangeSequence"()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $fn$
BEGIN
    NEW."changeSequence" := nextval('"appointmentChangeSequence"');
    RETURN NEW;
END;
$fn$;

REVOKE ALL ON FUNCTION "appointmentsAssignChangeSequence"() FROM PUBLIC;

CREATE OR REPLACE TRIGGER "appointmentsBi95AssignChangeSequence"
    BEFORE INSERT ON "appointments"
    FOR EACH ROW EXECUTE FUNCTION "appointmentsAssignChangeSequence"();

CREATE OR REPLACE TRIGGER "appointmentsBu95AssignChangeSequence"
    BEFORE UPDATE ON "appointments"
    FOR EACH ROW EXECUTE FUNCTION "appointmentsAssignChangeSequence"();

-- -----------------------------------------------------------------------------
-- E2-2 · appointmentsBeginExtractionCut
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION "appointmentsBeginExtractionCut"()
RETURNS bigint
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $fn$
DECLARE
    vCutChangeSequence bigint;
BEGIN
    LOCK TABLE "appointments", "clinics", "professionals", "services"
        IN SHARE MODE;

    SELECT coalesce(max("changeSequence"), 0)
      INTO vCutChangeSequence
      FROM "appointments";

    RETURN vCutChangeSequence;
END;
$fn$;

REVOKE ALL ON FUNCTION "appointmentsBeginExtractionCut"() FROM PUBLIC;

COMMIT;

RESET ROLE;
