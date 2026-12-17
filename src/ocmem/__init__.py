"""ocmem — local technical memory for coding agents.

The package turns coding-agent session history into a searchable, redacted and
tenant-isolated knowledge base stored in a single SQLite file.

Subpackages:

* ``ocmem.extract`` — incremental extraction and normalization from the source.
* ``ocmem.index`` — entity extraction and the FTS5 lexical index.
* ``ocmem.enrich`` — optional model-driven enrichment with a local redaction barrier.

Top-level modules:

* ``ocmem.redact`` — deterministic secret redaction.
* ``ocmem.search`` — lexical queries with strict tenant isolation.
* ``ocmem.semantic`` — embeddings and hybrid search.
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
