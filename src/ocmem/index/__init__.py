"""Phase 3: lexical index and technical entities."""

from .entities import Occurrence, extract_document
from .fts import IndexStats, IndexValidationError, index_database, validate_index

__all__ = [
    "IndexStats",
    "IndexValidationError",
    "Occurrence",
    "extract_document",
    "index_database",
    "validate_index",
]
