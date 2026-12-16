# Project-scoped searchable memory v1

## Project identity and association

Search is local, lexical and read-only at query time. A record is visible only after a producer supplies an explicit project identifier or an authenticated operator explicitly binds it through POST /runtime/memory/bind. Project identifiers are case-folded and compared case-insensitively; accepted identifiers use a bounded ASCII repository/project syntax. Conversation IDs, domains, archive metadata, message text, and inferred project suggestions are never substitutes for an explicit project ID.

Supported production association points:
- Runtime mission creation accepts an optional explicit project_id; the durable mission receipt consumer binds its verified fact to that project.
- Browser conversation capture accepts an optional explicit caller-supplied project_id and binds extracted user intents and AI proposals. Omitted values remain unbound; the value is never inferred from the conversation or suggested-project metadata.
- DGM-HUB proposal and confirmed-decision endpoints accept an optional explicit project_id; a decision and its accepted/rejected proposal records are bound atomically within the project index.

## Canonical stores searched

The read-only API searches these distinct physical SQLite stores when they contain typed knowledge tables:
- Runtime cognition knowledge database.
- DGM-HUB meeting knowledge database, only after its knowledge API has initialized its typed knowledge tables.
- Chrome/Vault cognition knowledge database when its configured path is physically distinct from runtime cognition. Duplicate paths are deduplicated.

Each database has its own project-binding and token-index tables. Results retain record type, provenance and store name.

## Explicit exclusions

- Raw Vault provider archives, Chrome capture JSON, Telescope/recovery transcript bodies, and RecoveryLedger stores are excluded.
- Legacy MemoryEngine domain JSON is excluded because it has no reliable project identity or typed provenance. MemoryEngine.search_memory explicitly logs that limitation and returns no results; it is not represented as a successful unified search.
- The Chrome/Vault knowledge database is searched if present, but its legacy rows remain invisible until explicitly bound. Suggested-project metadata from ingestion is not used to assign project identity.
- No providers, embeddings, network services, paid APIs or external indexes are used.

## Migration and safety

Only two additive tables are created: knowledge_project_bindings and knowledge_search_terms. Existing records remain unbound and invisible. Binding is immutable across projects and uses BEGIN IMMEDIATE to serialize first binds and index refreshes. Incompatible existing table schemas fail closed. Query-time access uses SQLite mode=ro and never creates files, directories, tables or indexes. Missing indexes are reported as index_unavailable until a write-side producer or explicit operator binding initializes them. Producer writes that create or update an intent, proposal, decision, or verified fact and assign its project now share one SQLite transaction; an index/schema/binding failure rolls back the knowledge write. Browser capture preflights every deterministic intent/proposal binding before the intelligence pipeline writes any scoped records, and returns HTTP 503 rather than success if scoped indexing cannot complete; the already-verified immutable raw archive remains available for retry. DGM-HUB decision plus accepted/rejected proposal updates and their bindings are one transaction. Invalid verified-fact project IDs are rejected before the fact is persisted.

Search is bounded to 200 query characters, 12 distinct terms, 50 returned records and 1,000 candidate records per store. Single-character Unicode tokens are supported. Result ordering is deterministic.


## Operator binding API

POST /runtime/memory/bind is classified as OPERATOR and accepts exactly one existing record type, record ID, store key and explicit project ID. It never searches for a project or derives one from conversation context. A binding cannot be reassigned to another project through this endpoint.


## Stale index terms after record updates

The token index is a derived snapshot of the record text at the last successful explicit bind/re-bind. If a record's text changes without an explicit re-bind, search validates candidate terms against the current record text: old terms cannot return the changed record as a false match, but new terms are not discoverable until an explicit same-project re-bind refreshes the token index. Re-binding to the same project is idempotent and refreshes terms; changing the project remains forbidden. This deliberately prefers honest under-discovery over silently assigning or exposing stale content.
