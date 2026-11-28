<!-- README.md -->
# PELDRUN Agent Catalog

> The official machine-readable catalog of installable Agents for PELDRUN.

This repository hosts a single JSON file — `catalog.json` — that PELDRUN instances can fetch over HTTPS to discover installable Agent packages. It is the remote companion to the built-in catalog shipped inside every PELDRUN backend (`backend/omweb/agents/catalog/builtin_catalog.json`).

---

## How PELDRUN uses this repository

PELDRUN fetches the remote catalog by default. The URL is configurable via `PELDRUN_AGENT_CATALOG_URL`, but the default points at this repository:

```text
https://raw.githubusercontent.com/peldrunai/peldrun-agents-catalog/main/catalog.json
```

When the variable is **unset** (default), PELDRUN makes use of the URL above. When set to an empty string, remote fetching is disabled wholly.

On each fetch, PELDRUN:

1. Fetches `catalog.json` from this repository (24h TTL, negative-cached for 5 minutes on failure).
2. Caches it to disk at `backend/data/agent_catalog_remote_cache.json`.
3. Serves the cached copy if GitHub is unreachable (offline-safe).
4. Merges the remote items with the built-in and any custom local catalog, with this precedence (lowest first):
   - built-in
   - remote (this repository)
   - custom local (`PELDRUN_AGENT_CATALOG_PATH`)
   - test injections (`extra_paths`)

An item in a higher layer with the same `id` overrides the lower one.

See `backend/omweb/agents/catalog/catalog.py` for the full reference implementation.

---

## Repository structure

```text
.
├── catalog.json                    # The file PELDRUN fetches. Edit this.
├── schema/
│   └── catalog.schema.json         # JSON Schema for catalog.json
├── docs/
│   ├── ADDING_AN_AGENT.md          # Step-by-step guide
│   └── CHANGELOG.md                # Human-readable history
├── scripts/
│   └── validate.py                 # Local validation (pre-push)
└── .github/
    └── workflows/
        └── validate-catalog.yml    # CI validation on every push/PR
```

Only `catalog.json` is consumed by PELDRUN. Everything else exists to keep that 1 file correct, reviewable, and auditable.

---

## Security model

**A catalog item without a SHA-256 checksum is not installable.** This is enforced at three layers:

1. **This repository** — the CI validator rejects any `download_url` that lacks a matching `checksum_sha256`.
2. **PELDRUN's fetcher** (`catalog.py::is_installable`) — refuses to download a package when either field is missing or the checksum is malformed.
3. **PELDRUN's installer** — computes the SHA-256 of the downloaded payload and aborts on mismatch before any file reaches disk.

The intent: a compromised GitHub account can't push a malicious catalog entry that causes PELDRUN users to install arbitrary code, because the attacker would also need the SHA-256 of the payload they control — and that hash must match what the payload bytes actually produce.

Also, every agent package is validated against PELDRUN's manifest schema **at install time**. This catches malformed manifests, path traversal, oversized prompts, and unsafe SVG icons — independently of what the catalog claims.

---

## Adding an agent

See `docs/ADDING_AN_AGENT.md`.

In short:

1. Package the agent as a `.json` (or `.zip` if it includes assets) and publish it as a GitHub Release in the agent's own repository.
2. Compute `sha256sum` of that payload.
3. Add an entry to `catalog.json` under `items`.
4. Run `python scripts/validate.py` locally.
5. Commit, push, open a PR. CI validates before merge.

---

## For PELDRUN administrators

### Enable remote catalog fetching (default)

```bash
# Default — no action needed
export PELDRUN_AGENT_CATALOG_URL="https://raw.githubusercontent.com/peldrunai/peldrun-agents-catalog/main/catalog.json"
```

Restart the backend. The next **Store → Agents → Catalog** page load fetches the file.

### Force an immediate refresh

```bash
curl -X POST http://localhost:8088/api/agents/catalog/refresh
```

Bypasses both the 24-hour positive TTL and the 5-minute negative stash.

### Inspect the catalog state

```bash
curl http://localhost:8088/api/agents/catalog/status
```

The response contains cache age, item counts, and the last fetch error (if any).

### Disable remote fetching

```bash
export PELDRUN_AGENT_CATALOG_URL=""
```

PELDRUN reverts to its bundled catalog and skips the network call on every load.

### Hide the Catalog tab completely

```bash
export PELDRUN_AGENT_CATALOG_ENABLED=false
```

The **Catalog** tab is hidden from the Agents section. This is a kill switch — useful when a compromised or misconfigured remote catalog is affecting users. It does NOT delete anything; existing installed agents continue to work.

---

## Local validation

Requires Python 3.10+.

```bash
python scripts/validate.py
```

The script checks:

- `catalog.json` parses as JSON.
- `schema_version` matches a supported value.
- Every item passes `AgentCatalogItem` Pydantic validation (mirrored field-by-field).
- Every `download_url` is `https://`.
- Every `checksum_sha256` is a 64-character lowercase hex digest.
- `download_url` and `checksum_sha256` are both set or both `null` (supply-chain integrity).
- `brand_color`, when set, matches `^#[0-9A-Fa-f]{6}$`.
- `trust` is one of `verified`, `community`, `unverified`.
- `stability` is one of `experimental`, `beta`, `stable`, `deprecated`.
- No duplicate `id` values.

Exit code is `0` on success, `1` on any failure. CI runs the same script.

---

## License

MIT — see `LICENSE`.

---

## Related repositories

- `peldrun` — the main application.
- `peldrun-skill-catalog` — the sibling catalog for Skills.
- `peldrun-provider-catalog` — the sibling catalog for Provider Packages (LLM adapters).


 