"""Countersign: a guarded back-office agent runtime. The model proposes. The runtime decides."""

from .canonical import GENESIS_HASH, canonical_json, hash_entry, sha256_hex, verify_chain
from .driver import run_live_case
from .erp import ErpAdapter, ErpResult
from .evidence import MAX_EVIDENCE_BYTES, verify_evidence, verify_evidence_text
from .models import Model, Proposal
from .policy import evaluate_action, idempotency_key, validate_args
from .runtime import ENGINE_VERSION, Runtime, compare_outcome
from .server import serve
from .store import Store

__all__ = [
    "ENGINE_VERSION", "GENESIS_HASH", "MAX_EVIDENCE_BYTES", "ErpAdapter", "ErpResult", "Model", "Proposal", "Runtime", "Store",
    "canonical_json", "compare_outcome", "evaluate_action", "hash_entry", "idempotency_key", "run_live_case", "serve",
    "sha256_hex", "validate_args", "verify_chain", "verify_evidence", "verify_evidence_text",
]
