<!-- docs/ADDING_AN_AGENT.md -->
# Adding an Agent to the PELDRUN Agent Catalog

This guide takes an agent from a local manifest to a live, installable card in
every PELDRUN instance.

**Read this first:** an agent package is a **single JSON manifest**, not a ZIP
archive. `AgentCatalog.install_from_catalog` downloads it through
`_download_json` and hands the parsed object straight to
`AgentRegistry.install_catalog_agent`. There is no archive extraction step.

---

## 1. Architecture: who owns what

```text
peldrun-agent-<name>          (the agent's OWN repository)
  releases/v1.0.0/
    api_designer-1.0.0.json       <- the manifest PELDRUN downloads
    agent-catalog-entry.json      <- the catalog document the importer reads

peldrun-agents-catalog        (THIS repository)
  catalog.json                    <- index of pointers, no payloads
```

`catalog.json` stores **metadata + a URL + a SHA-256**. It never stores
`system_prompt`, `tools`, or any other manifest content. Two hard byte caps
apply, both enforced by the backend:

| Document | Constant | Cap |
| --- | --- | --- |
| Agent manifest | `MAX_AGENT_JSON_BYTES` | 1 MiB (1048576 bytes) |
| Catalog / entry document | `REMOTE_CATALOG_MAX_BYTES` | 2 MiB |

---

## 2. Choose the agent ID

The ID is the primary key across the catalog, the filesystem, and the UI.

**Pattern:** `^[a-z0-9][a-z0-9_-]{2,63}$` — lowercase letters, digits,
underscore, hyphen; 3 to 64 characters.

> The backend declares `_AGENT_ID_RE` in `omweb/agents/catalog/schema.py` but
> does **not** attach it to the `id` field. `AgentCatalogItem.id` is a plain
> `str`. This repository's CI is therefore the only enforcement point for the
> pattern and for semver. Don't rely on the backend to reject a malformed ID.

### 2.1 Reserved IDs — two distinct failure modes

**(a) Built-in IDs — install is rejected.**
`install_catalog_agent` raises when `safe_id in self._builtin_agents`. The card
renders, the Install button fails every time. Never publish an ID that matches
a file in `backend/omweb/agents/builtins/`.

**(b) Canonical aliases — install succeeds, agent is unreachable.**
`AgentRegistry._aliases` maps:

```text
coder      -> code_architect
researcher -> deep_researcher
analyst    -> data_scientist
```

`get_agent` resolves aliases **before** lookup, and the alias branch isn't
covered by the built-in collision guard. An agent published as `coder`
installs cleanly and is then permanently shadowed by `code_architect`. This is
a silent failure — avoid these three IDs absolutely.

**Rule:** pick a descriptive, specific ID (`api_designer`, `security_auditor`,
`technical_writer`). If a name feels generic, it is most likely taken.

### 2.2 ID normalization

Both the catalog loader and the registry normalize IDs identically:

```text
strip -> lowercase -> spaces to underscores -> strip [^a-z0-9_-]
```

`"API Designer"` becomes `api_designer`. Write the canonical form directly;
never rely on normalization to repair an ID.

The catalog item `id` **must equal** the manifest `id` after normalization.
The registry writes `{safe_id}.json` from the manifest, so any divergence
means the frontend "Installed" badge never matches the catalog card.

---

## 3. Author the manifest

### 3.1 Required fields

Only two fields are structurally compulsory at install time:

| Field | Rule | Enforced by |
| --- | --- | --- |
| `id` | non-empty string | `install_catalog_agent` |
| `system_prompt` | non-empty string | `install_catalog_agent` **and** `list_agents` |

`list_agents` silently drops any JSON in the agents directory without a
non-empty `system_prompt`. A manifest missing it installs to disk and then
never appears in the Store.

The catalog additionally requires `name`, `version`, and `description` on the
**item** (not the manifest), plus a semver `version` on both.

### 3.2 Complete example

Save as `api_designer-1.0.0.json` in the agent's own repository.

```json
{
  "id": "api_designer",
  "name": "API Designer",
  "role": "Senior API Architect",
  "icon": "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\"><path d=\"M4 7h16M4 12h10M4 17h7\"/></svg>",
  "icon_type": "svg",
  "core_color": "#0F766E",
  "description": "Designs and reviews REST and GraphQL API contracts.",
  "tags": ["api", "openapi", "design", "review"],
  "system_prompt": "You are a Senior API Architect. Design contracts before implementation.\n\n1. Model resources before endpoints.\n2. Emit OpenAPI 3.1 as the authoritative artifact.\n3. Classify every published-contract change as additive, breaking, or behavioural.",
  "tools": ["str_replace_editor", "file_saver", "python_execute", "web_search", "ask_human"],
  "max_steps": 25,
  "status": "active",
  "version": "1.0.0",
  "release_date": "2026-11-29",
  "stability": "stable",
  "author": {
    "name": "PELDRUN Team",
    "url": "https://peldrun.ai",
    "email": "support@peldrun.ai"
  },
  "trust": "verified",
  "license": "MIT",
  "homepage": "https://github.com/peldrunai/peldrun-agent-api-designer",
  "settings": {
    "enabled": true,
    "tools_editable": true,
    "schema": {
      "type": "object",
      "properties": {
        "max_steps": {
          "type": "integer",
          "title": "Max Reasoning Steps",
          "minimum": 5,
          "maximum": 200,
          "default": 25
        }
      },
      "additionalProperties": false
    }
  },
  "parameters": {
    "type": "object",
    "properties": { "prompt": { "type": "string" } },
    "required": ["prompt"]
  }
}
```

### 3.3 Fields the registry overwrites

Whatever you author, `install_catalog_agent` forces these on the way to disk:

| Field | Forced value |
| --- | --- |
| `id` | the sanitized `safe_id` |
| `is_builtin` | `false` |
| `status` | `active` if absent |
| `source` | `"catalog"` |
| `icon` | the extracted filename, when `icon_type` is `"svg"` |
| `icon_type` | **removed** (`agent_data.pop`) |

Do not set `is_builtin: true`. The importer warns about it; the registry
discards it anyhow.

Every other field is persisted verbatim. Extra metadata is preserved.

### 3.4 Tools

List only tools that exist in the PELDRUN store. Unknown names surface in
`AgentToolsModal` as "not in store".

Never list `"mcp"`. It's a discovery trigger, not an invokable tool;
`_merge_mcp_state_for_agent` strips it from `tools` on each read. Configure
protocol servers through the `mcp_servers` array instead.

### 3.5 User-editable settings

`_merge_settings` only merges keys declared in `settings.schema.properties`.
Precedence, lowest first:

1. manifest top-level value
2. per-property `default` in the schema
3. user-saved value from `agent_settings.json`

To make `max_steps` editable it must appear **both** at the top level and in
`settings.schema.properties`. A key present in only one place is either
invisible in the UI or unoverridable.

Two independent gates:

- `settings.tools_editable` — defaults to **false**. Set it explicitly to
  `true` to let users add or remove tools.
- `settings.skills_editable` — defaults to **true**. Set it to `false` to lock
  the skill list.

---

## 4. Icons: the manifest and the card are different contracts

This is the most common source of "the icon disappeared after install".

| Concept | Catalog item (`catalog.json`) | Manifest (downloaded JSON) |
| --- | --- | --- |
| Publisher | `author` — flat string | `author` — object `{name, url, email}` |
| Rich publisher | `developer` — object | not used |
| Accent colour | `brand_color` | `core_color` |
| Icon | `icon` + `icon_type` | `icon` + `icon_type` |

Icon resolution at install time:

- `icon_type: "svg"` — the inline markup is passed to `_sanitize_svg`, written
  to `backend/storage/store/agents/icons/{id}.svg`, and `icon` is replaced with
  the filename. If sanitization returns `None` (no `<svg` tag present), the
  icon falls back to `"Bot"`.
- `icon_type: "name"` — the Lucide name is kept as-is; no file is written.
- `icon_type` absent — legacy path, `icon` is preserved unchanged. **An inline
  SVG string with no `icon_type` is stored as a literal filename and resolves
  to nothing.**

`_sanitize_svg` strips `<script>`, `<foreignObject>`, `on*` handlers,
`javascript:` / `data:` URLs, and CSS `@import`. Keep icons simple: a single
`<svg>` with `stroke="currentColor"` and plain paths.

A filename such as `"icon": "code_architect.svg"` only works for built-in
agents, whose icons ship inside the backend. A catalog agent must carry the
SVG inline.

Keep `brand_color` identical to `core_color`, otherwise the installed card
changes color relative to the catalog card.

---

## 5. Publish the release

In the agent's own repository, create a tag and a GitHub Release carrying
**two assets**:

```text
api_designer-1.0.0.json
agent-catalog-entry.json
```

**The `download_url` must point at a tag-pinned release asset:**

```text
https://github.com/peldrunai/peldrun-agent-api-designer/releases/download/v1.0.0/api_designer-1.0.0.json
```

Never use `raw.githubusercontent.com/.../main/...`. Any later commit to `main`
changes the bytes, the SHA-256 no longer matches, and every install breaks
with a checksum mismatch. Release assets are immutable; branch URLs are not.

---

## 6. Write the entry document

`agent-catalog-entry.json` is a catalog document with the same shape as
`catalog.json`. It is what you pass to the importer.

```json
{
  "$comment": "agent-catalog-entry.json",
  "schema_version": 1,
  "items": [
    {
      "id": "api_designer",
      "name": "API Designer",
      "display_name": "API Designer",
      "description": "Designs and reviews REST and GraphQL API contracts.",
      "version": "1.0.0",
      "download_url": "https://github.com/peldrunai/peldrun-agent-api-designer/releases/download/v1.0.0/api_designer-1.0.0.json",
      "checksum_sha256": "<64 lowercase hex characters>",
      "brand_color": "#0F766E",
      "icon": "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\"><path d=\"M4 7h16M4 12h10M4 17h7\"/></svg>",
      "icon_type": "svg",
      "author": "PELDRUN Team",
      "developer": {
        "name": "PELDRUN Team",
        "url": "https://peldrun.ai",
        "github_username": "peldrunai",
        "verified": true
      },
      "repository_url": "https://github.com/peldrunai/peldrun-agent-api-designer",
      "license": "MIT",
      "tags": ["api", "openapi", "design", "review"],
      "trust": "verified",
      "stability": "stable",
      "release_date": "2026-11-29",
      "install_warnings": ["Requires file-editing and Python execution tools."]
    }
  ]
}
```

### Computing the checksum

Hash the exact bytes you uploaded, not a re-serialized copy:

```bash
curl -fsSL -o api_designer-1.0.0.json \
  "https://github.com/peldrunai/peldrun-agent-api-designer/releases/download/v1.0.0/api_designer-1.0.0.json"
sha256sum api_designer-1.0.0.json
```

Reformatting the JSON, changing indentation, or converting line endings
changes the digest. Download the published asset and hash that.

`installable` and `installability_reason` are computed by PELDRUN at load
time. Authoring them is a hard CI error.

---

## 7. Import into this catalog

### Option A — GitHub Actions (preferred)

Run **Actions → Import Agent to Catalog → Run workflow**:

- `entry_url` — HTTPS URL of the released `agent-catalog-entry.json`
- `agent_id` — optional, used for the PR branch name

The workflow imports, re-validates, and opens a pull request. If the items are
byte-identical to what is already published, it reverts the change and opens
no PR.

### Option B — locally

```bash
python -m pip install jsonschema==4.23.0
python scripts/import_catalog_entry.py --url "https://.../agent-catalog-entry.json" --dry-run
python scripts/import_catalog_entry.py --url "https://.../agent-catalog-entry.json"
python scripts/validate.py
```

Exit codes: `0` success, `1` validation / checksum / merge failure, `2`
network, file, or dependency error.

The importer downloads every manifest once, and uses those same bytes to:

1. verify the SHA-256;
2. confirm the payload is a JSON object, not an archive;
3. confirm `id` and `system_prompt` are non-empty;
4. confirm the normalized manifest `id` equals the item `id`;
5. confirm the manifest `version` equals the item `version`;
6. warn on `core_color` / `brand_color` drift and on a missing `icon_type`.

The merge is idempotent by `id`: re-importing the same agent replaces its
entry rather than duplicating it. The merged document is validated **before**
it is written, and the write is atomic (tmp file plus rename).

---

## 8. Verify in PELDRUN

```bash
curl -X POST http://localhost:8088/api/agents/catalog/refresh
curl http://localhost:8088/api/agents/catalog
```

Confirm the item appears with `installable: true`, install it, then check:

- the card appears under **Store → Agents**;
- the "Installed" badge is shown on the catalog card;
- the icon renders (not the `Bot` fallback);
- the accent colour matches the catalog card;
- the manifest landed at `backend/storage/store/agents/{id}.json` with
  `"source": "catalog"` and `"is_builtin": false`.

---

## 9. Troubleshooting

| Message | Cause | Fix |
| --- | --- | --- |
| `Agent manifest must declare a non-empty 'system_prompt'.` | Missing or blank prompt | Add a real prompt; `list_agents` also hides such files |
| `Agent id 'X' is reserved by a built-in system agent...` | ID collides with a built-in | Rename the agent |
| Card installs but the agent never runs | ID is a canonical alias (`coder`, `researcher`, `analyst`) | Rename; aliases resolve to built-ins at lookup |
| `SHA-256 mismatch. Expected ..., got ...` | Bytes changed after hashing, or `main`-branch URL | Hash the released asset; pin the URL to a tag |
| `download exceeds 1048576 bytes. Aborting.` | Manifest over 1 MiB | Trim `examples`, `usage_notes`, or inline assets |
| `declares an unsafe download URL scheme.` | Non-HTTP(S) URL | Use `https://` |
| `Preview only -- no checksum published.` | `checksum_sha256` missing | Publish the digest; the item stays preview-only until then |
| Icon shows `Bot` after install | SVG rejected by the sanitizer, or `icon_type` absent | Inline a clean `<svg>` and set `icon_type: "svg"` |
| "Installed" badge never appears | Item `id` differs from manifest `id` | Make them identical after normalization |
| `Agent catalog item 'X' does not exist.` | Catalog not refreshed, or item skipped as malformed | Force a refresh; read the backend log for the skip reason |

Malformed items are **skipped, not fatal**: `_parse_catalog_payload` logs a
warning and keeps the rest of the catalog usable. A missing card with a valid
`catalog.json` almost always means one item failed Pydantic validation.

---

## 10. Security contract

**No SHA-256, no install.** `is_installable` requires both a `download_url`
and a checksum matching `^[0-9a-f]{64}$`. There is no "trust the server" mode.

Three independent layers enforce this:

1. this repository's CI (`scripts/validate.py` and the JSON Schema);
2. the fetcher (`is_installable`);
3. the installer (`_download_json` hashes the stream and aborts on mismatch
   before anything reaches disk).

Unlike skills, an agent manifest carries a `system_prompt` and a `tools`
array — it configures an entity that **can execute code**. Review the prompt
and the tool list as carefully as you would review source code. Declare
capability-generating tools in `install_warnings` so the operator sees them
in the install confirmation dialog.

---

## Related documents

- `README.md` — how PELDRUN consumes this repository.
- `schema/catalog.schema.json` — the authoritative item schema.
- `docs/CHANGELOG.md` — human-readable history.
