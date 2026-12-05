# =============================================================================
# E2-1 · Esquema explícito de extracción
# =============================================================================
# Una sola fuente de verdad para qué columnas salen del OLTP, con qué tipo de
# origen, qué tipo Spark le corresponde y si admite nulos. El extractor genera
# el SELECT a partir de aquí, valida el lote contra esto y lo copia al
# manifiesto, de modo que el ETL puede detectar un lote con otro esquema.
#
# Solo columnas que "medicitasExtractor" puede leer (02_analyticsExtractorRole.sql):
# sin datos de paciente ni texto libre (E2-10). Si se añade una columna aquí sin
# su GRANT, la extracción falla con «permission denied», no copia de más.
from dataclasses import dataclass

# Versión del contrato de archivos crudos; subirla al cambiar columnas o formato.
extractionSchemaVersion = 1

# E2-5 · Formato de marca temporal fijo e independiente de la sesión: ISO-8601
# en UTC con microsegundos. La conversión a la zona de la clínica es del ETL.
timestampSparkFormat = "yyyy-MM-dd'T'HH:mm:ss.SSSSSS'Z'"
timestampPostgresFormat = 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'


@dataclass(frozen=True)
class ExtractionColumn:
    name: str
    sourceType: str
    sparkType: str
    isNullable: bool

    def selectExpression(self) -> str:
        # Se renderizan en el SELECT para que el CSV no dependa de DateStyle,
        # TimeZone ni de la representación 't'/'f' de PostgreSQL.
        quotedName = f'"{self.name}"'
        if self.sourceType == "timestamptz":
            return (
                f"to_char({quotedName} AT TIME ZONE 'UTC', '{timestampPostgresFormat}') "
                f"AS {quotedName}"
            )
        if self.sourceType == "boolean":
            return f"{quotedName}::text AS {quotedName}"
        return quotedName


@dataclass(frozen=True)
class ExtractionEntity:
    name: str
    sourceTable: str
    keyColumns: tuple[str, ...]
    columns: tuple[ExtractionColumn, ...]
    # E2-2 · Solo las citas se extraen por ventana de "changeSequence"; las
    # dimensiones son pequeñas y viajan como instantánea completa en cada lote
    # (E2-8 permite reconstruirlas), lo que además permite detectar el cambio
    # de especialidad que versiona el SCD tipo 2 (§5).
    isIncremental: bool

    @property
    def fileName(self) -> str:
        return f"{self.name}.csv"

    def columnNames(self) -> list[str]:
        return [column.name for column in self.columns]


def nonNullable(name: str, sourceType: str, sparkType: str) -> ExtractionColumn:
    return ExtractionColumn(name, sourceType, sparkType, isNullable=False)


def nullable(name: str, sourceType: str, sparkType: str) -> ExtractionColumn:
    return ExtractionColumn(name, sourceType, sparkType, isNullable=True)


appointmentsEntity = ExtractionEntity(
    name="appointments",
    sourceTable="appointments",
    # E2-7 · El grano es la cita dentro de su clínica.
    keyColumns=("clinicID", "appointmentID"),
    columns=(
        nonNullable("clinicID", "uuid", "string"),
        nonNullable("appointmentID", "uuid", "string"),
        nonNullable("professionalID", "uuid", "string"),
        nonNullable("serviceID", "uuid", "string"),
        nonNullable("appointmentStatusPK", "text", "string"),
        nonNullable("startAt", "timestamptz", "timestamp"),
        nonNullable("endAt", "timestamptz", "timestamp"),
        nonNullable("durationMinutes", "smallint", "short"),
        nonNullable("createdAt", "timestamptz", "timestamp"),
        nonNullable("updatedAt", "timestamptz", "timestamp"),
        nullable("cancelledAt", "timestamptz", "timestamp"),
        nullable("outcomeRecordedAt", "timestamptz", "timestamp"),
        # E2-8 · Vínculo con la cita nueva al reprogramar.
        nullable("rescheduledToAppointmentID", "uuid", "string"),
        # E2-1 · Versión monotónica: la mayor gana en el ETL (E2-5).
        nonNullable("changeSequence", "bigint", "long"),
    ),
    isIncremental=True,
)

clinicsEntity = ExtractionEntity(
    name="clinics",
    sourceTable="clinics",
    keyColumns=("clinicID",),
    columns=(
        nonNullable("clinicID", "uuid", "string"),
        nonNullable("code", "text", "string"),
        nonNullable("name", "text", "string"),
        # E2-5 · Necesaria para normalizar fechas a la hora local de la clínica.
        nonNullable("timeZone", "text", "string"),
        nonNullable("isActive", "boolean", "boolean"),
        nonNullable("createdAt", "timestamptz", "timestamp"),
        nonNullable("updatedAt", "timestamptz", "timestamp"),
    ),
    isIncremental=False,
)

professionalsEntity = ExtractionEntity(
    name="professionals",
    sourceTable="professionals",
    keyColumns=("clinicID", "professionalID"),
    columns=(
        nonNullable("clinicID", "uuid", "string"),
        nonNullable("professionalID", "uuid", "string"),
        # §5 · Atributo versionado por el SCD tipo 2.
        nonNullable("specialtyID", "uuid", "string"),
        nonNullable("fullName", "text", "string"),
        nonNullable("isActive", "boolean", "boolean"),
        nonNullable("createdAt", "timestamptz", "timestamp"),
        nonNullable("updatedAt", "timestamptz", "timestamp"),
    ),
    isIncremental=False,
)

servicesEntity = ExtractionEntity(
    name="services",
    sourceTable="services",
    keyColumns=("clinicID", "serviceID"),
    columns=(
        nonNullable("clinicID", "uuid", "string"),
        nonNullable("serviceID", "uuid", "string"),
        nonNullable("specialtyID", "uuid", "string"),
        nonNullable("name", "text", "string"),
        nonNullable("durationMinutes", "smallint", "short"),
        nonNullable("isActive", "boolean", "boolean"),
        nonNullable("createdAt", "timestamptz", "timestamp"),
        nonNullable("updatedAt", "timestamptz", "timestamp"),
    ),
    isIncremental=False,
)

specialtiesEntity = ExtractionEntity(
    name="specialties",
    sourceTable="specialties",
    keyColumns=("specialtyID",),
    columns=(
        nonNullable("specialtyID", "uuid", "string"),
        nonNullable("code", "text", "string"),
        nonNullable("name", "text", "string"),
    ),
    isIncremental=False,
)

appointmentStatusesEntity = ExtractionEntity(
    name="appointmentStatuses",
    sourceTable="appointmentStatuses",
    keyColumns=("appointmentStatusPK",),
    columns=(
        nonNullable("appointmentStatusPK", "text", "string"),
        nonNullable("name", "text", "string"),
        nonNullable("isFinal", "boolean", "boolean"),
        nonNullable("occupiesSlot", "boolean", "boolean"),
    ),
    isIncremental=False,
)

# Orden de escritura: las citas primero, porque son lo que el corte protege.
extractionEntities: tuple[ExtractionEntity, ...] = (
    appointmentsEntity,
    clinicsEntity,
    professionalsEntity,
    servicesEntity,
    specialtiesEntity,
    appointmentStatusesEntity,
)


def buildExtractionQuery(entity: ExtractionEntity) -> str:
    """SELECT del lote. Las citas llevan la ventana (desde, hasta] como parámetros."""
    selectList = ", ".join(column.selectExpression() for column in entity.columns)
    orderList = ", ".join(f'"{column}"' for column in entity.keyColumns)
    query = f'SELECT {selectList} FROM "{entity.sourceTable}"'
    if entity.isIncremental:
        # E2-2 · Ventana semiabierta sobre la versión monotónica: sin huecos ni
        # solapes entre lotes consecutivos, y sin empates (índice único).
        query += ' WHERE "changeSequence" > %(fromChangeSequence)s AND "changeSequence" <= %(toChangeSequence)s'
        orderList = '"changeSequence"'
    return f"{query} ORDER BY {orderList}"


def describeEntitySchema(entity: ExtractionEntity) -> list[dict]:
    return [
        {
            "name": column.name,
            "sourceType": column.sourceType,
            "sparkType": column.sparkType,
            "isNullable": column.isNullable,
        }
        for column in entity.columns
    ]
