"""学习库存储后端契约与 PostgreSQL Schema（R010 A2）。"""

from app.db.backend import (
    DatabaseBackend,
    DatabaseError,
    DatabaseIntegrityError,
    DatabaseRetryExhaustedError,
    DatabaseUnavailableError,
    acquire_quota_locks,
    advisory_lock_key,
    run_with_pg_retry,
)
from app.db.pg_schema import (
    AUTOINCREMENT_TABLES,
    INTEGER_PK_TABLES,
    PARTIAL_UNIQUE_INDEXES,
    PG_SCHEMA_VERSION,
    TABLE_ORDER,
    initialize_pg_schema,
    is_compatible_pg_v18,
)
from app.db.runtime import (
    StoreHandle,
    coerce_store_handle,
    first_col,
    is_integrity_error,
    is_storage_error,
    normalize_integrity_error,
)

__all__ = [
    "AUTOINCREMENT_TABLES",
    "DatabaseBackend",
    "DatabaseError",
    "DatabaseIntegrityError",
    "DatabaseRetryExhaustedError",
    "DatabaseUnavailableError",
    "INTEGER_PK_TABLES",
    "PARTIAL_UNIQUE_INDEXES",
    "PG_SCHEMA_VERSION",
    "TABLE_ORDER",
    "StoreHandle",
    "acquire_quota_locks",
    "advisory_lock_key",
    "coerce_store_handle",
    "first_col",
    "initialize_pg_schema",
    "is_compatible_pg_v18",
    "is_integrity_error",
    "is_storage_error",
    "normalize_integrity_error",
    "run_with_pg_retry",
]
