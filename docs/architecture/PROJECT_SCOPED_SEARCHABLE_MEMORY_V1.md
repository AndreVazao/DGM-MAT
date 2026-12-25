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

- Raw Vault provider archives, Chrome capture JSON and Telescope/recovery transcript bodies remain excluded unless imported through their dedicated bounded raw-evidence workflows.
- RecoveryLedger rows and the four legacy MemoryEngine domain-file families can now be imported only through the OPERATOR-only `POST /runtime/memory/raw-import/recovery-domain` endpoint with an explicit `project_id`. The importer reads the RecoveryLedger SQLite tables in read-only mode and treats each legacy domain file as opaque UTF-8 text. This is intentional for files created by legacy versions: they may contain Python `str(content)` rather than JSON, so the importer keeps their original bytes/text opaque and does not parse or reinterpret them.
- The import uses the existing Vault raw-evidence SQLite store, SHA-256 provenance, source-record identities, preflight conflict detection and one write transaction. Imported records remain `raw_source_evidence`, unclassified and unverified. A source already bound to another project rejects the entire batch. The original RecoveryLedger and domain files are never modified.
- Current `MemoryEngine.store_memory` requires an explicit `project_id`, writes valid JSON, and appends the serialized record to the same raw-evidence index as `raw_source_evidence`; it remains unclassified and unverified. `MemoryEngine.search_memory` delegates to this unified search and preserves kind/provenance/verification fields. Missing project identity is an error.
- The Chrome/Vault knowledge database is searched if present, but its legacy rows remain invisible until explicitly bound. Suggested-project metadata from ingestion is not used to assign project identity.
- No providers, embeddings, network services, paid APIs or external indexes are used.

## MemoryEngine integration\n\nThe MemoryEngine facade uses the existing unified project-memory search and Vault raw-evidence index. Writes require an explicit canonical project ID, preserve the four existing domain labels as provenance metadata, and do not infer a typed kind. Search is bounded by the unified API limits and opens existing indexes read-only. Consolidation explicitly returns `not_implemented` until a deterministic bounded algorithm can avoid deleting or rewriting history.\n\n## Migration and safety

Only two additive tables are created: knowledge_project_bindings and knowledge_search_terms. Existing records remain unbound and invisible. Binding is immutable across projects and uses BEGIN IMMEDIATE to serialize first binds and index refreshes. Incompatible existing table schemas fail closed. Query-time access uses SQLite mode=ro and never creates files, directories, tables or indexes. Missing indexes are reported as index_unavailable until a write-side producer or explicit operator binding initializes them. Producer writes that create or update an intent, proposal, decision, or verified fact and assign its project now share one SQLite transaction; an index/schema/binding failure rolls back the knowledge write. Browser capture preflights every deterministic intent/proposal binding before the intelligence pipeline writes any scoped records, and returns HTTP 503 rather than success if scoped indexing cannot complete; the already-verified immutable raw archive remains available for retry. DGM-HUB decision plus accepted/rejected proposal updates and their bindings are one transaction. Invalid verified-fact project IDs are rejected before the fact is persisted.

Search is bounded to 200 query characters, 12 distinct terms, 50 returned records and 1,000 candidate records per store. Single-character Unicode tokens are supported. Result ordering is deterministic.


## Operator binding API

POST /runtime/memory/bind is classified as OPERATOR and accepts exactly one existing record type, record ID, store key and explicit project ID. It never searches for a project or derives one from conversation context. A binding cannot be reassigned to another project through this endpoint.


## Stale index terms after record updates

The token index is a derived snapshot of the record text at the last successful explicit bind/re-bind. If a record's text changes without an explicit re-bind, search validates candidate terms against the current record text: old terms cannot return the changed record as a false match, but new terms are not discoverable until an explicit same-project re-bind refreshes the token index. Re-binding to the same project is idempotent and refreshes terms; changing the project remains forbidden. This deliberately prefers honest under-discovery over silently assigning or exposing stale content.


## Pesquisa unificada da memória do projeto

`GET /runtime/memory/unified-search` executa uma única consulta lexical local e read-only sobre os stores configurados de conhecimento tipado e a base local de evidência raw do Vault. Exige `project_id` explícito, `q` não vazio e aceita `kind` opcional: `raw_source_evidence`, `user_intent`, `ai_proposal`, `user_decision` ou `verified_fact`. O limite de resposta é 1–50, a consulta até 200 caracteres e são considerados até 12 tokens distintos.

Cada resultado inclui `kind`, `category`, `record_type`, `provenance` e `verified_fact`. As categorias distinguem `raw_evidence`, `raw_classification` e `project_knowledge`; a classificação raw e o registo tipado podem partilhar o kind sem serem confundidos. Apenas um registo de tipo `verified_fact` no store tipado devolve `verified_fact=true`.

Quando a mesma mensagem existe como raw e como classificação explícita, a versão classificada prevalece; o resultado classificado liga SHA-256, conversa e mensagem de origem, e a mensagem raw não é contada novamente. Registos antigos sem binding explícito ao projeto continuam excluídos. Um projeto diferente não recebe resultados.

A ordenação é determinística: número de tokens correspondentes descendente, seguido de kind, categoria, store e identidade do registo. As stores de conhecimento tipado e a pré-visualização raw contribuem no máximo 50 candidatos; as classificações explícitas são paginadas integralmente para resolver kinds e deduplicação. O resultado final nunca excede 50. A resposta inclui o estado de cada store; bases ausentes, índices por inicializar e stores indisponíveis são distinguidos. Falhas de leitura nunca são omitidas silenciosamente e podem produzir `partial_store_unavailable` ou `store_unavailable`.

A rota é `LOCAL_CLIENT`: exige sessão autenticada local (ou scope superior que inclua `local-client`), é GET não mutante e não contacta rede, providers ou serviços externos.


## Operator-selected ChatGPT export as raw project evidence

The OPERATOR-only `POST /runtime/conversations/chatgpt-export/raw-import` endpoint accepts an explicit `project_id` and an absolute local `source_path`. The path must be inside one of the directories configured in `DGM_CHATGPT_EXPORT_IMPORT_ROOTS` (platform path-list separator); symlink components and non-regular files are rejected. The selected file must be `conversations.json` or a ZIP containing exactly one member with that basename.

The importer snapshots the source read-only and computes SHA-256 over the original selected file (the complete ZIP digest for ZIP input). It validates the full JSON export before opening the raw-evidence write transaction. ZIP validation rejects traversal/absolute paths, symlinks and special files, encrypted entries, duplicate member paths, more than 256 entries, aggregate uncompressed content above 512 MiB, members above 256 MiB and compression ratios above 100:1. Only the unique conversations.json member is streamed to private temporary staging; arbitrary ZIP members are never extracted.

Messages are inserted only into the existing project-scoped raw evidence store. Original conversation/message IDs, mapping/list order, role and timestamps are retained; the serialized original message object remains the raw message body. Provenance records the original export SHA-256, project, conversation/message IDs and order. The classification is `raw_unclassified`, kind is null and verified is false. No RecoveryLedger archive, typed knowledge, classification row or verified fact is created. The import is idempotent for the same export digest in the same project; the same digest already bound to another project rejects the transaction without inserting records. Search visibility is exclusively through the project's unified memory search.

No provider session, credentials, network request, cloud service or paid service is used.


## ChatGPT export: preview and explicit conversation selection

The local ChatGPT export flow is operator-driven in two steps:

1. \`GET /runtime/conversations/chatgpt-export/preview\` snapshots an allowlisted JSON/ZIP export and returns a bounded page of conversation metadata only: conversation ID, optional human-readable title, message count, and conversation timestamps. The preview never assigns a project; titles are display-only and are never interpreted as project identifiers.
2. \`POST /runtime/conversations/chatgpt-export/raw-import\` requires an explicit canonical \`project_id\` and a non-empty, duplicate-free list of up to 100 conversation IDs chosen from the preview.

Import reads the complete top-level JSON array incrementally so malformed trailing data and duplicate conversation IDs are rejected before evidence-store writes. Only selected conversations are converted to raw messages. The \`mapping\` representation is chronologically ordered by numeric message timestamp and message ID tie-break; the \`messages\` list retains its original order. Message sequence restarts at zero within each conversation.

The importer stages selected messages in a temporary SQLite database, using batches of at most 100 records and a per-conversation ceiling of 5,000 messages. The selected-conversation ceiling is 100; the existing source-file and ZIP safety ceilings remain unchanged. After the entire export has parsed and every selected ID has been found, all destination writes occur in one SQLite \`BEGIN IMMEDIATE\` transaction. A malformed export, invalid/duplicate/missing selection, or cross-project source-digest conflict therefore cannot leave partial raw evidence. The staging database is temporary and is removed when the operation exits.

Repeated imports of the same source digest into the same project are idempotent per conversation/message. The same source digest cannot be assigned to a different project. Additional conversation subsets from the same export may be added later to the same project.

Only raw evidence rows are written. Records remain \`raw_unclassified\`, with no semantic \`kind\` and \`verified=false\`; unified search remains scoped to the explicitly selected project. The preview and import endpoints both require OPERATOR scope, and local path allowlist, symlink rejection, and ZIP traversal/size protections remain in force.
