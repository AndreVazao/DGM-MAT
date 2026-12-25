# Read-only bounded patch proposals

**Status:** Proposal-only boundary; no repository mutation is exposed.

The engine requires a host-owned explicit project identifier, repository identifier, objective and finite list of allowlisted repository-relative files. It reads only those files and never searches the repository.

- Missing or unknown project identity is rejected; no project is inferred.
- Provider is unavailable unless an unauthenticated HTTP Ollama endpoint on localhost/127.0.0.1/::1 at port 11434 and a model are explicitly configured.
- No cloud, credentials, inherited environment, CLI, shell, Git, subprocess, PC agent or paid fallback.
- .git, .env, credential/private-key paths, symlinks, binary/non-UTF-8 files, secret-like content and oversized context are rejected before transport.
- Repository content is untrusted data. Model instructions cannot alter the host allowlist or requested path set.
- Output diff must modify only existing requested files. Create/delete/rename/copy/binary/traversal/out-of-scope diffs are rejected.
- Output carries rationale, risks, tests, per-file SHA-256, deterministic base SHA-256 and provider/transport/scope provenance.
- Result always declares read_only=true and applied=false. There is no apply/write/backup/execute/commit/push API.

Existing patch executors remain separate and are not called.
