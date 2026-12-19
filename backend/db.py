"""Backward-compatible database facade re-exporting modular repositories from `storage`."""
from storage import (
    KV_SCOPE_PREFIXES,
    KV_SCOPE_REGISTRY,
    MASK_VALUE,
    SECRET_KEY_MARKERS,
    SEED_EPOCH,
    SYNC_PROTOCOL_VERSION,
    PorfiriyDB,
    resolve_job_sync_scope,
    resolve_kv_scope,
    resolve_memory_sync_scope,
    resolve_provider_sync_scope,
)
from storage.scopes import _default_db_path, _is_secret_key, _mask_dict, _merge_preserving_secrets, _now_iso, _slugify

db_singleton = PorfiriyDB()

__all__ = [
    "PorfiriyDB",
    "db_singleton",
    "KV_SCOPE_REGISTRY",
    "KV_SCOPE_PREFIXES",
    "SEED_EPOCH",
    "SYNC_PROTOCOL_VERSION",
    "SECRET_KEY_MARKERS",
    "MASK_VALUE",
    "resolve_kv_scope",
    "resolve_provider_sync_scope",
    "resolve_memory_sync_scope",
    "resolve_job_sync_scope",
]
