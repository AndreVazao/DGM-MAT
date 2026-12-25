# DGM-MAT — Persistent Vault and project inventory

## Purpose

The Vault is local, portable data and must survive application upgrades or replacement. It is not the installed application directory and is not a Git repository. Never commit transcripts, message bodies, browser data or Vault databases.

## Automatic first-run/bootstrap work

Vault bootstrap is opt-in while first-run performance and persistence are being validated on the Windows host. Run `python scripts\\sync_dgm_vault.py --repository .` from the repository root to register known projects, import completed conversation records from local progress databases and snapshot the repository. Identical records are indexed as duplicates; identical trees reuse the existing snapshot. The operation is local and read-only against the repository; it does not execute project code or contact external AI services. To enable the bounded startup bootstrap after host acceptance, set `DGM_VAULT_BOOTSTRAP_ENABLED=1`.

## Legacy runtime migration

On the first startup with the new default, DGM-MAT copies the previous install-local `storage/runtime` directory into `Vault/runtime`. It never moves or deletes the old directory. Existing files are not overwritten; conflicting old versions are preserved under `Vault/runtime/legacy-imports/<source-id>/`. A migration marker makes the copy idempotent. The original installation data remains available for rollback.

## Configuration

By default, DGM-MAT uses a stable per-user Vault outside the installation and Git worktrees: `%LOCALAPPDATA%\\DGM-MAT\\Vault` on Windows, or `$XDG_DATA_HOME/DGM-MAT/Vault` (falling back to `~/.local/share/DGM-MAT/Vault`) on Linux/macOS. The Vault also contains `runtime/`, which stores mission checkpoints, the browser task queue and mobile sessions. This means a normal application upgrade does not move or delete learned conversations or in-flight mission state. Set `DGM_VAULT_PATH` only when you want to override that default with another persistent folder:

PowerShell (current session):

```powershell
$env:DGM_VAULT_PATH = 'C:\DGM-MAT-Vault'
```

For a permanent user-level setting, use the Windows Environment Variables interface after confirming the intended path and backup policy. Do not place the Vault under `C:\ProgramasGodMode\DGM-MAT\installed`.

Mutable runtime state is stored under `Vault/runtime` by default. Explicit `DGM_STORAGE_PATH` or `DGM_BASE_PATH` settings remain authoritative for deployments that intentionally override this default.

## Project grouping

The Vault seeds an explicit project registry for DGM-MAT, DGM-HUB, DGM-MCP, AndreOS Memory, DGM-MAT-Mobile, VAZAO EVSE Platform, VazaoSovereignTrader, Office Kit and Family DGM. Classification prioritizes a project name in the conversation title over incidental mentions in the transcript, then uses the strongest/longest matching alias. A specific name such as `DGM-MAT Mobile` wins over the broader `DGM-MAT` alias. User-added aliases and repository paths are preserved. No match or a tied match remains in quarantine for later review.

## Layout

- `index/catalog.sqlite3` — searchable project, conversation, message, duplicate and tree index
- `providers/chrome-imports/` — immutable raw extension JSON imports
- `projects/<project-id>/conversations/` — immutable normalized transcript snapshots
- `projects/<project-id>/trees/` — timestamped JSON and readable TXT repository trees, plus `CURRENT.json`
- `quarantine/conversations/` — unclassified/ambiguous source material
- `runtime/` — mission checkpoints, browser-operator queue, mobile sessions and other mutable runtime state; it is inside the Vault so upgrades preserve it

Exact duplicates and repeated messages/code are recorded as candidates with canonical provenance. No source material is deleted automatically.

## Synchronize existing completed conversation records and snapshot a repository

From the DGM-MAT repository root:

```powershell
python scripts\sync_dgm_vault.py --repository .
```

The command resolves the stable per-user Vault automatically; set `DGM_VAULT_PATH` only to override it. It registers the DGM-MAT project, copies completed records from the local conversation progress database into the Vault, classifies only when there is evidence, sends uncertain items to quarantine, and creates a repository tree snapshot. It is safe to run again: identical captures are linked as duplicates.

To inventory a different repository, pass its path and register its project name/aliases explicitly:

```powershell
python scripts\sync_dgm_vault.py --repository 'C:\Projects\Example' --project-id example --project-name Example --aliases 'Example,Example Project'
```

## Live browser capture and archive import

With the default Vault or an explicit `DGM_VAULT_PATH`, every live capture received by `/recovery/browser-capture/capture` writes both the exact raw JSON payload into `providers/browser-captures/<provider>/` and an immutable normalized transcript into the project Vault or quarantine. The API response reports `vault_status` and both Vault paths so a failed Vault copy is visible and can be retried. The Chrome archive importer separately copies downloaded inventory/export JSON into `providers/chrome-imports/` and imports normalized conversations. Without `DGM_VAULT_PATH`, the legacy runtime archive remains available but is not a substitute for the persistent Vault.

## Integrity and limits

- Original raw captures are copied, not moved or deleted.
- Archive files are SHA-256 verified and never overwritten.
- Conversation completeness is preserved as reported; unknown/partial does not become complete.
- Cross-provider transcript, message and code duplicates are indexed; candidates are not automatically discarded.
- Repository scanning is read-only, does not follow symlinks, ignores generated/vendor directories, and aborts without writing a partial snapshot when the entry limit is exceeded.
- The tree is an inventory, not yet a complete static analysis. Import/export resolution, dependency graph, bug detection and project gap analysis remain subsequent work.
- Back up the entire Vault (including SQLite WAL/checkpoint state) before migrations or moving it. Restore by setting `DGM_VAULT_PATH` to the restored directory; the catalogue is reopened from its local database.

## Raw Vault evidence import and project-scoped search

The operator-only local endpoints POST /runtime/conversations/vault/raw-import and GET /runtime/conversations/vault/raw-search import already archived Vault conversation messages as immutable-source evidence. Import requires an explicit project_id in the request body; no project is inferred from filenames, conversation titles, transcript text, aliases or archive metadata.

Supported source envelopes are dgm-mat.vault-conversation.v1 and dgm-mat.chrome-conversation-capture.v1. Default discovery is limited exclusively to the selected project's projects/<project-folder>/conversations/ directory. The shared providers/browser-captures/ and providers/chrome-imports pool is never imported by default. Operators can inspect GET /runtime/conversations/vault/raw-pool (SHA-256, relative path and byte size only), then explicitly select one or more source SHA-256 values in POST /runtime/conversations/vault/raw-import using selected_pool_source_sha256. Arbitrary filesystem paths are never accepted as selectors. Source files are read only and their SHA-256, relative archive path, provider, conversation ID, message ID, sequence and author are retained with the original message text.

Each imported message is indexed as raw_source_evidence with classification unclassified. The importer does not create intents, proposals, decisions or verified facts. A later explicit human classification workflow is required for promotion. Existing typed records without a project binding remain excluded from project search.

The importer validates the complete bounded batch before opening its write transaction. Malformed input and size/count-limit violations abort the batch without partial writes. A selected source SHA-256 already bound to another project is skipped and reported in ignored_already_bound; it does not abort unrelated imports in the same batch. Re-importing the same source into the same project is idempotent. Search is local, lexical, read-only and requires the same explicit project identifier. No network, provider API, authenticated browser capture, paid service or credential access is used.

Current limits: 100 source files per import or pool inventory, 100 explicitly selected pool digests, 2 MiB per file, 16 MiB aggregate source bytes, 5,000 messages per batch, 100,000 characters per message, 10,000,000 aggregate message characters, 200-character search query and 50 search results.


## Classificação explícita de evidência raw (operator-only)

Os registos importados permanecem `raw_source_evidence`, imutáveis e sem interpretação automática. A classificação é uma operação explícita do operador, limitada a 100 mensagens por lote, através de `POST /runtime/conversations/vault/raw-classifications`. Cada item identifica o projeto, SHA-256 da origem, conversa, mensagem e exatamente um tipo: `user_intent`, `ai_proposal` ou `user_decision`. `verified_fact` não é um tipo permitido.

A classificação cria um registo derivado separado e conserva a proveniência integral do registo raw, incluindo arquivo, SHA-256, conversa e mensagem. Nunca atualiza o registo raw nem o promove a facto verificado. Repetir a mesma classificação é idempotente; uma classificação diferente para a mesma mensagem devolve conflito. O lote é prevalidado e gravado numa única transação.

A regra role/kind é fail-closed: `user_intent` e `user_decision` exigem autor `user`; `ai_proposal` exige autor `assistant`. Não existe override nesta versão. Pesquisa derivada em `GET /runtime/conversations/vault/classified-search` exige projeto e tipo explícitos, e nunca devolve resultados de outro projeto. Ambas as superfícies exigem sessão autenticada com scope `operator`.


## Operator-selected local AI transcript import

The OPERATOR-only POST /runtime/conversations/transcripts/raw-import endpoint imports one explicitly selected local .md, .markdown, .txt or .json transcript. The source path must be inside a directory listed in DGM_TRANSCRIPT_IMPORT_ROOTS (path-separated local roots); symlink components, non-regular files, unsupported extensions, empty files and files larger than 16 MiB are rejected. The importer never contacts a provider, opens a browser session, uses credentials, or sends transcript content to a remote service.

The request requires an explicit project_id and a provider from the closed set grok, gemini, claude, deepseek, qwen, other. conversation_id and title are optional operator inputs; JSON metadata or a Markdown H1 may supply them. If no conversation ID is supplied, the storage key is deterministically derived from the source SHA-256 and provenance records that no source conversation ID was provided. The title is metadata only and is never used for project attribution.

JSON accepts a root object with a non-empty messages array or a root message array. Each message must have a string text or content; only an explicit role field is preserved as the author, otherwise author is unknown. A string timestamp is retained only when explicitly present. Markdown/text recognizes only explicit User:, Assistant:, System:, Developer: or Tool: speaker markers; a file without those markers is preserved as one unknown message. No speaker is inferred from provider identity or conversational wording.

The source bytes are hashed with SHA-256 and left unchanged. Each message retains source digest, filename, byte size, format, provider, optional source conversation ID/title, message sequence, explicit role/timestamp when present, and authenticated operator subject. Limits are 16 MiB per file, 5,000 messages, 100,000 characters per message and 10,000,000 aggregate message characters. Parsing and validation finish before the destination write transaction. The exact source digest is idempotent within one project and conflicts with a different project without partial writes. Imported rows remain raw_unclassified, kind=null, verified=false; they enter only the existing project-scoped unified search and are never promoted automatically.


## Operator raw-evidence review queue and explicit classification

The OPERATOR-only GET /runtime/conversations/vault/raw-unclassified endpoint lists a bounded, paginated queue for one required project_id. Optional filters are provider, source (SHA-256 prefix or Vault-relative path fragment), and role. Each item exposes a stable opaque record_id, source/conversation/message identifiers, sequence, bounded excerpt, character count, timestamp and original provenance. GET is read-only and does not create schema or update evidence. Page size is 1–50, offset is bounded to 100,000, and excerpts are 40–500 characters.

Classification uses explicit pairs of record_id and kind. The allowed kinds are exactly user_intent, ai_proposal and user_decision; verified_fact is rejected. POST /runtime/conversations/vault/raw-classification-batches/preview validates the complete batch without writing. POST /runtime/conversations/vault/raw-classification-batches repeats preflight and applies the batch in one transaction. Batches contain 1–100 unique record IDs. Missing records, wrong-project records, duplicate IDs, role/kind contradictions or a different existing kind reject the complete batch. Reapplying the same kind is idempotent.

Only explicitly authored user roles may become user_intent or user_decision; only explicitly authored assistant roles may become ai_proposal. Unknown or other roles fail closed. Every classification records the authenticated operator subject and UTC classification time plus provenance linking to the immutable source record. The original raw message, source digest, and source provenance are never modified. No model, heuristic, provider, network or verified-fact promotion participates. Unified project memory search surfaces the explicit kind only within the owning project and suppresses the corresponding unclassified raw duplicate.
