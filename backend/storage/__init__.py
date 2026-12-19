"""Modular SQLite storage repositories for Porfiriy Voice Assistant."""
from .cluster_sync_repo import ClusterSyncRepoMixin
from .dialogues_cards_repo import DialoguesAndCardsRepoMixin
from .memory_repo import MemoryRepoMixin
from .providers_repo import ProvidersRepoMixin
from .scheduler_repo import SchedulerRepoMixin
from .schema import SchemaMixin
from .scopes import (
    KV_SCOPE_PREFIXES,
    KV_SCOPE_REGISTRY,
    MASK_VALUE,
    SECRET_KEY_MARKERS,
    SEED_EPOCH,
    SYNC_PROTOCOL_VERSION,
    resolve_job_sync_scope,
    resolve_kv_scope,
    resolve_memory_sync_scope,
    resolve_provider_sync_scope,
)
from .users_repo import UsersRepoMixin


class PorfiriyDB(
    SchemaMixin,
    UsersRepoMixin,
    ProvidersRepoMixin,
    MemoryRepoMixin,
    SchedulerRepoMixin,
    DialoguesAndCardsRepoMixin,
    ClusterSyncRepoMixin,
):
    """Unified SQLite database & repository facade (WAL + FTS5 + Multi-Home LWW Sync)."""
    pass
