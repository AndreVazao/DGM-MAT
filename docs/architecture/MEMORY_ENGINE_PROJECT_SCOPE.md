# MemoryEngine project-scoped behavior

MemoryEngine uses the existing local unified project-memory search and Vault raw-evidence index.

- store_memory(..., project_id=...) requires an explicit canonical project identifier, writes a valid UTF-8 JSON record, and indexes its serialized content as raw_source_evidence.
- New MemoryEngine records remain raw_unclassified and verified_fact=false; no typed intent, proposal, decision or verified fact is inferred.
- search_memory(..., project_id=...) requires the same explicit project identifier and delegates to bounded unified search (200 query characters, 12 distinct tokens, 1–50 result limit). It preserves kinds, categories, provenance and truthful verified-fact flags.
- Search opens existing stores read-only. Missing project identity is an error; it is never inferred from cwd, repository, filename or content.
- Legacy domain files written as Python str(content) remain opaque raw text when handled by the existing recovery-domain importer. They are not parsed or promoted.
- consolidate() returns not_implemented until a deterministic bounded algorithm can be provided without rewriting history.
- No network, provider, credential, paid service or PC interaction is used.
