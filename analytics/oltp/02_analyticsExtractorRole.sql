-- =============================================================================
-- MediCitas · Etapa 2 · 02 · Cuenta de extracción de permisos mínimos
-- =============================================================================

\set ON_ERROR_STOP on

-- -----------------------------------------------------------------------------
-- Rol de login, sin atributos privilegiados
-- -----------------------------------------------------------------------------
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'medicitasExtractor') THEN
        CREATE ROLE "medicitasExtractor" LOGIN
            NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
    END IF;
END
$$;

ALTER ROLE "medicitasExtractor" WITH PASSWORD :'extractorPassword';

ALTER ROLE "medicitasExtractor" SET lock_timeout = '10s';
ALTER ROLE "medicitasExtractor" SET statement_timeout = '5min';

SET ROLE "medicitasOwner";

BEGIN;

GRANT USAGE ON SCHEMA public TO "medicitasExtractor";

-- -----------------------------------------------------------------------------
-- E2-1 · Columnas legibles: el esquema de extracción, y nada más
-- -----------------------------------------------------------------------------
GRANT SELECT (
    "appointmentID", "clinicID", "professionalID", "serviceID",
    "startAt", "durationMinutes", "endAt", "appointmentStatusPK",
    "createdAt", "updatedAt", "cancelledAt", "outcomeRecordedAt",
    "rescheduledToAppointmentID", "changeSequence"
) ON "appointments" TO "medicitasExtractor";

GRANT SELECT ("clinicID", "code", "name", "timeZone", "isActive", "createdAt", "updatedAt")
    ON "clinics" TO "medicitasExtractor";

GRANT SELECT ("professionalID", "clinicID", "specialtyID", "fullName", "isActive", "createdAt", "updatedAt")
    ON "professionals" TO "medicitasExtractor";

GRANT SELECT ("serviceID", "clinicID", "name", "durationMinutes", "specialtyID", "isActive", "createdAt", "updatedAt")
    ON "services" TO "medicitasExtractor";

GRANT SELECT ON "specialties", "appointmentStatuses" TO "medicitasExtractor";

-- -----------------------------------------------------------------------------
-- E2-2 · Corte consistente
-- -----------------------------------------------------------------------------
GRANT EXECUTE ON FUNCTION "appointmentsBeginExtractionCut"() TO "medicitasExtractor";

-- -----------------------------------------------------------------------------
-- RLS · lectura entre clínicas solo para este rol
-- -----------------------------------------------------------------------------
GRANT EXECUTE ON FUNCTION "currentClinicID"(), "currentRoleCode"(), "isPlatformAdmin"()
    TO "medicitasExtractor";

DROP POLICY IF EXISTS "appointmentsAnalyticsExtractorSelect" ON "appointments";
CREATE POLICY "appointmentsAnalyticsExtractorSelect" ON "appointments"
    FOR SELECT TO "medicitasExtractor" USING (true);

DROP POLICY IF EXISTS "clinicsAnalyticsExtractorSelect" ON "clinics";
CREATE POLICY "clinicsAnalyticsExtractorSelect" ON "clinics"
    FOR SELECT TO "medicitasExtractor" USING (true);

DROP POLICY IF EXISTS "professionalsAnalyticsExtractorSelect" ON "professionals";
CREATE POLICY "professionalsAnalyticsExtractorSelect" ON "professionals"
    FOR SELECT TO "medicitasExtractor" USING (true);

DROP POLICY IF EXISTS "servicesAnalyticsExtractorSelect" ON "services";
CREATE POLICY "servicesAnalyticsExtractorSelect" ON "services"
    FOR SELECT TO "medicitasExtractor" USING (true);

COMMIT;

RESET ROLE;

-- -----------------------------------------------------------------------------
-- Comprobación de cierre (mismo criterio que 12_roleCredentials.sql)
-- -----------------------------------------------------------------------------
DO $$
DECLARE
    vViolations text[] := ARRAY[]::text[];
    vTableName  text;
BEGIN
    IF has_schema_privilege('medicitasExtractor', 'public', 'CREATE') THEN
        vViolations := vViolations || 'CREATE en public';
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles
                WHERE rolname = 'medicitasExtractor'
                  AND (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb)) THEN
        vViolations := vViolations || 'atributo privilegiado';
    END IF;

    FOR vTableName IN
        SELECT c.relname
          FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
    LOOP
        IF has_table_privilege('medicitasExtractor', format('%I', vTableName),
                               'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER') THEN
            vViolations := vViolations || format('escritura sobre %s', vTableName);
        END IF;
    END LOOP;

    FOREACH vTableName IN ARRAY ARRAY['patients', 'clinicalNotes', 'users', 'auditLogs', 'auditChainHeads']
    LOOP
        IF has_any_column_privilege('medicitasExtractor', format('%I', vTableName), 'SELECT') THEN
            vViolations := vViolations || format('lectura de %s', vTableName);
        END IF;
    END LOOP;

    IF has_column_privilege('medicitasExtractor', '"appointments"', 'patientID', 'SELECT')
    OR has_column_privilege('medicitasExtractor', '"appointments"', 'cancellationReason', 'SELECT') THEN
        vViolations := vViolations || 'columnas de paciente en appointments';
    END IF;

    IF cardinality(vViolations) > 0 THEN
        RAISE EXCEPTION 'medicitasExtractor excede sus permisos mínimos: %',
            array_to_string(vViolations, '; ');
    END IF;
END
$$;
