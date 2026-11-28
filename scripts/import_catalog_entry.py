#!/usr/bin/env python3
# scripts/import_catalog_entry.py
"""Import a PELDRUN agent catalog entry (a document with items[]) into catalog.json.

Fetches a remote agent-catalog-entry.json, validates it against the official
catalog schema, verifies the SHA-256 of every referenced agent manifest, then
merges the items into the local catalog.json (idempotent by agent id).

Mirrors scripts/import_catalog_entry.py in peldrun-skill-catalog, with the
agent-specific contract enforced by the PELDRUN backend:

  * An agent package is a SINGLE JSON manifest, never a ZIP archive
    (AgentCatalog.install_from_catalog -> _download_json).
  * Hard byte caps: 1 MiB per manifest (MAX_AGENT_JSON_BYTES) and 2 MiB for
    the entry document (REMOTE_CATALOG_MAX_BYTES).
  * HTTPS only, with a bounded redirect chain (3 hops).
  * The downloaded manifest must satisfy AgentRegistry.install_catalog_agent:
    a non-empty 'id' and a non-empty 'system_prompt'.
  * The manifest id must equal the catalog item id after normalization,
    otherwise the frontend "Installed" badge never matches.

Because the manifest bytes are already downloaded for hashing, inspecting
them costs no extra network round-trip and catches broken entries before
they reach users.

Exit codes:
    0 - Success (or dry-run success)
    1 - Validation, checksum, or merge failure
    2 - Network, file, or dependency error

Usage:
    python scripts/import_catalog_entry.py --url https://.../agent-catalog-entry.json
    python scripts/import_catalog_entry.py --url ... --dry-run
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import jsonschema
except ImportError:  # pragma: no cover - handled in main() with a clear hint
    jsonschema = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO_ROOT / "catalog.json"
SCHEMA_PATH = REPO_ROOT / "schema" / "catalog.schema.json"
VALIDATOR_PATH = REPO_ROOT / "scripts" / "validate.py"

# Keep in lockstep with backend/omweb/agents/catalog/catalog.py.
MAX_AGENT_JSON_BYTES = 1 * 1024 * 1024
MAX_ENTRY_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
ENTRY_TIMEOUT_SECONDS = 30.0
DOWNLOAD_TIMEOUT_SECONDS = 60.0
CHUNK_SIZE = 16 * 1024

AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

# Computed by the backend at load time; never authored in a catalog.
COMPUTED_ITEM_FIELDS = ("installable", "installability_reason")

USER_AGENT = "peldrun-agents-catalog-import/1.0"


class FetchError(Exception):
    """Network, scheme, or byte-cap failure. Maps to exit code 2."""


class EntryValidationError(Exception):
    """Schema, checksum, or manifest-contract failure. Maps to exit code 1."""


# ---------------------------------------------------------------------------
# HTTP helpers -- HTTPS only, bounded redirects, streaming byte cap
# ---------------------------------------------------------------------------

class _BoundedHTTPSRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Cap the redirect chain and refuse any downgrade to plain HTTP."""

    max_redirections = MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        if not newurl.lower().startswith("https://"):
            raise FetchError(f"Refusing redirect to a non-HTTPS URL: {newurl!r}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_BoundedHTTPSRedirectHandler)


def _require_https(url: str, label: str) -> None:
    if not isinstance(url, str) or not url.lower().startswith("https://"):
        raise FetchError(f"{label} must be an https:// URL, got {url!r}")


def http_get_bytes(url: str, *, max_bytes: int, timeout: float, label: str) -> bytes:
    """Stream a URL into memory, aborting as soon as the byte cap is exceeded."""
    _require_https(url, label)
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    buffer = bytearray()
    try:
        with _build_opener().open(request, timeout=timeout) as response:
            status = getattr(response, "status", None) or response.getcode()
            if status != 200:
                raise FetchError(f"{label} returned HTTP {status}")
            while True:
                chunk = response.read(CHUNK_SIZE)
                if not chunk:
                    break
                if len(buffer) + len(chunk) > max_bytes:
                    raise FetchError(
                        f"{label} exceeds the {max_bytes}-byte cap; aborting"
                    )
                buffer.extend(chunk)
    except urllib.error.HTTPError as exc:
        raise FetchError(f"{label} returned HTTP {exc.code}: {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise FetchError(f"{label} could not be reached: {exc.reason}") from exc
    except OSError as exc:
        raise FetchError(f"{label} transfer failed: {exc}") from exc
    if not buffer:
        raise FetchError(f"{label} returned an empty body")
    return bytes(buffer)


def compute_sha256(data: bytes) -> str:
    """Compute the lowercase hex SHA-256 digest of bytes."""
    return hashlib.sha256(data).hexdigest()


def load_json(path: Path) -> Any:
    """Load JSON from a local file."""
    return json.loads(path.read_text(encoding="utf-8"))


def decode_json(raw: bytes, label: str) -> Any:
    """Decode UTF-8 JSON bytes, reporting malformed payloads as validation errors."""
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EntryValidationError(f"{label} is not valid UTF-8 JSON: {exc}") from exc


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def validate_document(document: Any, schema: dict[str, Any], label: str) -> None:
    """Validate a catalog document against the published JSON Schema."""
    try:
        jsonschema.validate(
            instance=document,
            schema=schema,
            format_checker=jsonschema.FormatChecker(),
        )
    except jsonschema.ValidationError as exc:
        location = "/".join(str(p) for p in exc.path) or "<root>"
        raise EntryValidationError(f"{label} [{location}]: {exc.message}") from exc


def normalize_agent_id(raw_id: Any) -> str:
    """Mirror AgentRegistry.install_catalog_agent's ID sanitization exactly."""
    if not isinstance(raw_id, str):
        return ""
    normalized = raw_id.strip().lower().replace(" ", "_")
    return re.sub(r"[^a-z0-9_-]", "", normalized)


def inspect_agent_manifest(raw: bytes, item: dict[str, Any], label: str) -> list[str]:
    """Enforce the install-time contract on the downloaded manifest bytes.

    Returns advisory warnings. Raises EntryValidationError on a hard failure.
    """
    warnings: list[str] = []
    manifest = decode_json(raw, f"{label} manifest")
    if not isinstance(manifest, dict):
        raise EntryValidationError(
            f"{label}: the downloaded package must be a single JSON object "
            f"(agent manifests are not ZIP archives), got {type(manifest).__name__}"
        )

    manifest_id = manifest.get("id")
    if not isinstance(manifest_id, str) or not manifest_id.strip():
        raise EntryValidationError(
            f"{label}: manifest must declare a non-empty 'id' "
            f"(AgentRegistry.install_catalog_agent rejects it otherwise)"
        )
    system_prompt = manifest.get("system_prompt")
    if not isinstance(system_prompt, str) or not system_prompt.strip():
        raise EntryValidationError(
            f"{label}: manifest must declare a non-empty 'system_prompt' "
            f"(AgentRegistry.install_catalog_agent rejects it otherwise)"
        )

    safe_id = normalize_agent_id(manifest_id)
    if not AGENT_ID_RE.match(safe_id):
        raise EntryValidationError(
            f"{label}: manifest id {manifest_id!r} normalizes to {safe_id!r}, "
            f"which does not match {AGENT_ID_RE.pattern}"
        )
    item_id = normalize_agent_id(item.get("id"))
    if safe_id != item_id:
        raise EntryValidationError(
            f"{label}: manifest id {safe_id!r} != catalog item id {item_id!r}. "
            f"The registry writes {{id}}.json from the manifest id, so the "
            f"frontend 'Installed' badge would never match this card."
        )

    manifest_version = manifest.get("version")
    if isinstance(manifest_version, str) and manifest_version.strip():
        if manifest_version.strip() != str(item.get("version", "")).strip():
            raise EntryValidationError(
                f"{label}: manifest version {manifest_version.strip()!r} != "
                f"catalog item version {item.get('version')!r}"
            )
    else:
        warnings.append(
            f"{label}: manifest declares no 'version'; the catalog card and the "
            f"installed agent cannot be compared for updates."
        )

    if manifest.get("is_builtin") is True:
        warnings.append(
            f"{label}: manifest sets is_builtin=true; the registry forces it to "
            f"false for catalog installs. Remove it to avoid confusion."
        )

    core_color = manifest.get("core_color")
    brand_color = item.get("brand_color")
    if (
        isinstance(core_color, str)
        and isinstance(brand_color, str)
        and core_color.strip().lower() != brand_color.strip().lower()
    ):
        warnings.append(
            f"{label}: manifest core_color {core_color!r} != catalog brand_color "
            f"{brand_color!r}; the installed card will not match the catalog card."
        )

    manifest_icon = manifest.get("icon")
    manifest_icon_type = manifest.get("icon_type")
    if manifest_icon_type == "svg":
        if not isinstance(manifest_icon, str) or "<svg" not in manifest_icon.lower():
            warnings.append(
                f"{label}: manifest icon_type='svg' but icon carries no inline "
                f"<svg> markup; the sanitizer falls back to the 'Bot' icon."
            )
    elif item.get("icon_type") == "svg":
        warnings.append(
            f"{label}: catalog card uses an inline SVG but the manifest declares "
            f"no icon_type='svg'; the registry will not extract the icon at "
            f"install time. Add icon_type='svg' to the manifest."
        )

    return warnings


def verify_item_checksums(entry: dict[str, Any]) -> list[str]:
    """Download every referenced manifest, verify SHA-256, and inspect it."""
    if not entry["items"]:
        raise EntryValidationError("Catalog entry contains no items; nothing to import")

    warnings: list[str] = []
    for index, item in enumerate(entry["items"]):
        label = f"items[{index}] (id={item.get('id')!r})"

        for field in COMPUTED_ITEM_FIELDS:
            if field in item:
                raise EntryValidationError(
                    f"{label}: '{field}' is computed by PELDRUN at load time "
                    f"and must not be authored in a catalog entry"
                )

        checksum = item.get("checksum_sha256")
        if not isinstance(checksum, str) or not checksum:
            raise EntryValidationError(f"{label} missing checksum_sha256")
        checksum = checksum.strip().lower()
        if not SHA256_RE.match(checksum):
            raise EntryValidationError(
                f"{label} checksum_sha256 is not a 64-character lowercase hex digest"
            )

        download_url = item.get("download_url")
        if not isinstance(download_url, str) or not download_url:
            raise EntryValidationError(f"{label} missing download_url")
        _require_https(download_url, f"{label}.download_url")

        print(f"  Verifying {label} ...")
        raw = http_get_bytes(
            download_url,
            max_bytes=MAX_AGENT_JSON_BYTES,
            timeout=DOWNLOAD_TIMEOUT_SECONDS,
            label=f"{label} manifest",
        )
        actual = compute_sha256(raw)
        if actual != checksum:
            raise EntryValidationError(
                f"{label} checksum mismatch: expected {checksum}, got {actual}"
            )
        print(f"    OK sha256={actual} ({len(raw)} bytes)")
        warnings.extend(inspect_agent_manifest(raw, item, label))
    return warnings


# ---------------------------------------------------------------------------
# Merge + atomic write
# ---------------------------------------------------------------------------

def merge_into_catalog(catalog: dict[str, Any], entry: dict[str, Any]) -> None:
    """Merge entry['items'] into catalog['items'], idempotent by agent id."""
    existing_items = catalog.setdefault("items", [])
    index_by_id = {item["id"]: i for i, item in enumerate(existing_items)}

    for new_item in entry["items"]:
        item_id = new_item["id"]
        if item_id in index_by_id:
            existing_items[index_by_id[item_id]] = new_item
            print(f"  Replaced existing item: {item_id}")
        else:
            existing_items.append(new_item)
            index_by_id[item_id] = len(existing_items) - 1
            print(f"  Added new item: {item_id}")

    catalog["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_field_validator():
    """Load CatalogValidator from scripts/validate.py (single source of truth)."""
    if not VALIDATOR_PATH.is_file():
        raise FileNotFoundError(f"Field validator not found at {VALIDATOR_PATH}")
    spec = importlib.util.spec_from_file_location("_catalog_validate", VALIDATOR_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load {VALIDATOR_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.CatalogValidator


def serialize_catalog(catalog: dict[str, Any]) -> str:
    """Render the catalog with LF endings and a trailing newline (CI hygiene)."""
    return json.dumps(catalog, indent=2, ensure_ascii=False) + "\n"


def stage_catalog(path: Path, catalog: dict[str, Any]) -> Path:
    """Write the merged catalog to a sibling tmp file, mirroring atomic writes."""
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(serialize_catalog(catalog), encoding="utf-8", newline="\n")
    return tmp


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Import a remote agent catalog entry into catalog.json"
    )
    parser.add_argument(
        "--url",
        required=True,
        help="HTTPS URL of the agent-catalog-entry.json to import",
    )
    parser.add_argument(
        "--catalog",
        type=Path,
        default=CATALOG_PATH,
        help="Path to the local catalog.json (default: catalog.json)",
    )
    parser.add_argument(
        "--schema",
        type=Path,
        default=SCHEMA_PATH,
        help="Path to catalog.schema.json (default: schema/catalog.schema.json)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and verify but do not write catalog.json",
    )
    args = parser.parse_args(argv)

    if jsonschema is None:
        print("Error: jsonschema is required. Install it with: pip install jsonschema")
        return 2

    if not args.schema.is_file():
        print(f"Error: Schema not found at {args.schema}")
        return 2
    if not args.catalog.is_file():
        print(f"Error: Local catalog not found at {args.catalog}")
        return 2

    staged: Path | None = None
    try:
        schema = load_json(args.schema)

        print(f"Fetching entry from {args.url} ...")
        entry_raw = http_get_bytes(
            args.url,
            max_bytes=MAX_ENTRY_BYTES,
            timeout=ENTRY_TIMEOUT_SECONDS,
            label="Catalog entry",
        )
        entry = decode_json(entry_raw, "Catalog entry")

        print("Validating entry against schema ...")
        validate_document(entry, schema, "entry")

        print("Verifying item checksums and manifests ...")
        warnings = verify_item_checksums(entry)

        catalog = load_json(args.catalog)
        if not isinstance(catalog, dict):
            raise EntryValidationError("Local catalog root is not a JSON object")
        catalog.setdefault("schema_version", entry.get("schema_version", 1))
        catalog.setdefault("items", [])

        print("Merging items into local catalog ...")
        merge_into_catalog(catalog, entry)

        # Validate exactly the bytes we are about to publish: the merged
        # document must satisfy both the JSON Schema and the runtime field
        # rules, so a bad merge can never reach disk.
        staged = stage_catalog(args.catalog, catalog)
        validate_document(catalog, schema, "merged catalog")
        validator = load_field_validator()()
        validator.validate_file(staged)
        warnings.extend(validator.warnings)
        if validator.errors:
            for message in validator.errors:
                print(f"  ERROR {message}")
            raise EntryValidationError(
                f"Merged catalog failed {len(validator.errors)} field rule(s)"
            )

        for message in warnings:
            print(f"  WARNING {message}")

        if args.dry_run:
            staged.unlink(missing_ok=True)
            print("Dry-run: catalog.json not written.")
            return 0

        staged.replace(args.catalog)
        staged = None
        print(f"Updated catalog written to {args.catalog}")
        return 0

    except EntryValidationError as exc:
        print(f"Error: {exc}")
        return 1
    except FetchError as exc:
        print(f"Error: {exc}")
        return 2
    except (OSError, ImportError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}")
        return 2
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
