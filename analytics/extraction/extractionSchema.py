# =============================================================================
# E2-1 · Esquema explícito de extracción
# =============================================================================
from dataclasses import dataclass

extractionSchemaVersion = 1

timestampSparkFormat = "yyyy-MM-dd'T'HH:mm:ss.SSSSSS'Z'"
timestampPostgresFormat = 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'


@dataclass(frozen=True)
class ExtractionColumn:
    name: str
    sourceType: str
    sparkType: str
    isNullable: bool

    def selectExpression(self) -> str:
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
        nullable("rescheduledToAppointmentID", "uuid", "string"),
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

extractionEntities: tuple[ExtractionEntity, ...] = (
    appointmentsEntity,
    clinicsEntity,
    professionalsEntity,
    servicesEntity,
    specialtiesEntity,
    appointmentStatusesEntity,
)


def buildExtractionQuery(entity: ExtractionEntity) -> str:
    selectList = ", ".join(column.selectExpression() for column in entity.columns)
    orderList = ", ".join(f'"{column}"' for column in entity.keyColumns)
    query = f'SELECT {selectList} FROM "{entity.sourceTable}"'
    if entity.isIncremental:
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
