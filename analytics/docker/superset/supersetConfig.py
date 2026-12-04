# =============================================================================
# MediCitas · Etapa 2 · Configuración de Superset
# =============================================================================
import os

SECRET_KEY = os.environ["SUPERSET_SECRET_KEY"]

SQLALCHEMY_DATABASE_URI = (
    "postgresql+psycopg2://supersetService:"
    f"{os.environ['SUPERSET_DB_PASSWORD']}@analyticsMetadataDB:5432/supersetMetadata"
)

FEATURE_FLAGS = {
    "ROW_LEVEL_SECURITY": True,
}

SQLLAB_TIMEOUT = 300
SUPERSET_WEBSERVER_TIMEOUT = 300
