"""SiOS Safe Signed Updates (Stage A), Ants Chain (Stage B), and Automatic Governance Transition (ADR 0040-0042)."""

from sios.updates.chain import AntsChain, Attestation, ConsensusConfig, UpdateBlock, select_canonical_chain, validate_attestations
from sios.updates.engine import ApplyResult, UpdateEngine, UpdatePreferences
from sios.updates.governance import (
    ANTS_PRIMARY,
    HYBRID,
    MOTHER_ONLY,
    GovernancePolicy,
    GovernanceStateMachine,
    NetworkHealth,
    TransitionEvent,
)
from sios.updates.tlog import SignedTreeHead, TransparencyLog, detect_split_view, verify_consistency, verify_inclusion
from sios.updates.tuf import (
    DEFAULT_RELEASE_ROOT_KEYS,
    TUFVerifier,
    UpdateUnit,
    filter_units_for_node,
    generate_maintainer_key,
    make_root_metadata,
    make_snapshot_metadata,
    make_targets_metadata,
    make_timestamp_metadata,
    rotate_root_metadata,
    sign_metadata,
)
