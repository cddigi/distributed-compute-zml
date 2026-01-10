#!/usr/bin/env python3
"""
Praescientia Checkpoint Tools
=============================
State management tools for Hopper/Hardin doctrine compliance.

Provides:
- Immutable checkpointing with O(1) lookup
- Taint marking for divergence protocol
- Confidence calculation with decay
- Chain traversal and recovery point identification

Usage:
    python checkpoint.py create --task "Description" --confidence 0.85
    python checkpoint.py list [--tainted-only] [--last N] [--json]
    python checkpoint.py get <checkpoint_id>
    python checkpoint.py taint --from <checkpoint_id> --reason "Why"
    python checkpoint.py find-valid
    python checkpoint.py confidence --initial 0.9 --age-minutes 30 --decay-rate 0.1
    python checkpoint.py confidence-chain 0.9 0.9 0.9

License: UNLICENSE (Public Domain)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


# =============================================================================
# Configuration
# =============================================================================

STORAGE_DIR = Path(".praescientia")
CHECKPOINTS_DIR = STORAGE_DIR / "checkpoints"
CHAIN_FILE = STORAGE_DIR / "chain.json"
TAINT_LOG = STORAGE_DIR / "taint_log.json"


# =============================================================================
# Data Structures
# =============================================================================

@dataclass
class Checkpoint:
    """Immutable checkpoint of agent state."""
    checkpoint_id: str
    timestamp: str
    sequence_number: int
    parent_checkpoint: str | None
    state: dict[str, Any]
    external_state: dict[str, Any]
    tainted: bool = False
    taint_reason: str | None = None
    taint_timestamp: str | None = None
    
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
    
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Checkpoint":
        return cls(**data)


@dataclass
class ChainIndex:
    """Index of checkpoint chain for O(1) lookup."""
    checkpoints: list[str] = field(default_factory=list)  # Ordered list of IDs
    id_to_sequence: dict[str, int] = field(default_factory=dict)  # ID -> sequence number
    
    def to_dict(self) -> dict[str, Any]:
        return {"checkpoints": self.checkpoints, "id_to_sequence": self.id_to_sequence}
    
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ChainIndex":
        return cls(
            checkpoints=data.get("checkpoints", []),
            id_to_sequence=data.get("id_to_sequence", {}),
        )


# =============================================================================
# Storage Functions
# =============================================================================

def ensure_storage() -> None:
    """Ensure storage directories exist."""
    CHECKPOINTS_DIR.mkdir(parents=True, exist_ok=True)


def load_chain_index() -> ChainIndex:
    """Load the chain index, creating if necessary."""
    ensure_storage()
    if CHAIN_FILE.exists():
        data = json.loads(CHAIN_FILE.read_text())
        return ChainIndex.from_dict(data)
    return ChainIndex()


def save_chain_index(index: ChainIndex) -> None:
    """Save the chain index."""
    ensure_storage()
    CHAIN_FILE.write_text(json.dumps(index.to_dict(), indent=2))


def load_checkpoint(checkpoint_id: str) -> Checkpoint | None:
    """Load a checkpoint by ID. O(1) operation."""
    filepath = CHECKPOINTS_DIR / f"{checkpoint_id}.json"
    if filepath.exists():
        data = json.loads(filepath.read_text())
        return Checkpoint.from_dict(data)
    return None


def save_checkpoint(checkpoint: Checkpoint) -> None:
    """Save a checkpoint. Immutable - will not overwrite."""
    ensure_storage()
    filepath = CHECKPOINTS_DIR / f"{checkpoint.checkpoint_id}.json"
    if filepath.exists():
        raise ValueError(f"Checkpoint already exists: {checkpoint.checkpoint_id}")
    filepath.write_text(json.dumps(checkpoint.to_dict(), indent=2))


def log_taint_event(checkpoint_id: str, reason: str, affected_count: int) -> None:
    """Log a taint event for forensics."""
    ensure_storage()
    
    events = []
    if TAINT_LOG.exists():
        events = json.loads(TAINT_LOG.read_text())
    
    events.append({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "checkpoint_id": checkpoint_id,
        "reason": reason,
        "affected_checkpoints": affected_count,
    })
    
    TAINT_LOG.write_text(json.dumps(events, indent=2))


# =============================================================================
# Checkpoint Operations
# =============================================================================

def generate_checkpoint_id(state: dict, external_state: dict, parent: str | None, seq: int) -> str:
    """Generate deterministic checkpoint ID from contents."""
    content = json.dumps({
        "state": state,
        "external_state": external_state,
        "parent": parent,
        "sequence": seq,
    }, sort_keys=True)
    
    full_hash = hashlib.sha256(content.encode()).hexdigest()
    return f"cp_{full_hash[:12]}"


def create_checkpoint(
    task: str,
    confidence: float,
    assumptions: list[str] | None = None,
    reasoning_chain: list[str] | None = None,
    external_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a new checkpoint."""
    index = load_chain_index()
    
    # Determine parent and sequence
    if index.checkpoints:
        parent_id = index.checkpoints[-1]
        sequence = len(index.checkpoints)
    else:
        parent_id = None
        sequence = 0
    
    # Build state
    state = {
        "task_description": task,
        "reasoning_chain": reasoning_chain or [],
        "confidence_score": confidence,
        "assumptions": assumptions or [],
    }
    
    ext_state = external_state or {
        "predictions_made": [],
        "irreversible_actions": [],
    }
    
    # Generate ID
    checkpoint_id = generate_checkpoint_id(state, ext_state, parent_id, sequence)
    
    # Create checkpoint
    checkpoint = Checkpoint(
        checkpoint_id=checkpoint_id,
        timestamp=datetime.now(timezone.utc).isoformat(),
        sequence_number=sequence,
        parent_checkpoint=parent_id,
        state=state,
        external_state=ext_state,
    )
    
    # Save
    save_checkpoint(checkpoint)
    
    # Update index
    index.checkpoints.append(checkpoint_id)
    index.id_to_sequence[checkpoint_id] = sequence
    save_chain_index(index)
    
    return {
        "success": True,
        "checkpoint_id": checkpoint_id,
        "sequence": sequence,
        "parent": parent_id,
    }


def list_checkpoints(
    tainted_only: bool = False,
    last_n: int | None = None,
    as_json: bool = False,
) -> dict[str, Any]:
    """List checkpoints in chain."""
    index = load_chain_index()
    
    checkpoint_ids = index.checkpoints
    if last_n:
        checkpoint_ids = checkpoint_ids[-last_n:]
    
    results = []
    for cp_id in checkpoint_ids:
        cp = load_checkpoint(cp_id)
        if cp:
            if tainted_only and not cp.tainted:
                continue
            results.append({
                "id": cp.checkpoint_id,
                "sequence": cp.sequence_number,
                "task": cp.state.get("task_description", "")[:50],
                "confidence": cp.state.get("confidence_score", 0),
                "tainted": cp.tainted,
                "timestamp": cp.timestamp,
            })
    
    return {"success": True, "count": len(results), "checkpoints": results}


def get_checkpoint(checkpoint_id: str) -> dict[str, Any]:
    """Get a specific checkpoint."""
    cp = load_checkpoint(checkpoint_id)
    if cp:
        return {"success": True, "checkpoint": cp.to_dict()}
    return {"success": False, "error": f"Checkpoint not found: {checkpoint_id}"}


def taint_from(checkpoint_id: str, reason: str) -> dict[str, Any]:
    """Taint a checkpoint and all descendants."""
    index = load_chain_index()
    
    if checkpoint_id not in index.id_to_sequence:
        return {"success": False, "error": f"Checkpoint not found: {checkpoint_id}"}
    
    start_seq = index.id_to_sequence[checkpoint_id]
    taint_time = datetime.now(timezone.utc).isoformat()
    
    tainted_count = 0
    for cp_id in index.checkpoints[start_seq:]:
        cp = load_checkpoint(cp_id)
        if cp and not cp.tainted:
            # Update checkpoint with taint (rewrite file)
            cp.tainted = True
            cp.taint_reason = reason
            cp.taint_timestamp = taint_time
            
            filepath = CHECKPOINTS_DIR / f"{cp_id}.json"
            filepath.write_text(json.dumps(cp.to_dict(), indent=2))
            tainted_count += 1
    
    log_taint_event(checkpoint_id, reason, tainted_count)
    
    return {
        "success": True,
        "tainted_from": checkpoint_id,
        "tainted_count": tainted_count,
        "reason": reason,
    }


def find_last_valid() -> dict[str, Any]:
    """Find the most recent non-tainted checkpoint."""
    index = load_chain_index()
    
    for cp_id in reversed(index.checkpoints):
        cp = load_checkpoint(cp_id)
        if cp and not cp.tainted:
            return {
                "success": True,
                "checkpoint_id": cp.checkpoint_id,
                "sequence": cp.sequence_number,
                "task": cp.state.get("task_description", ""),
                "confidence": cp.state.get("confidence_score", 0),
            }
    
    return {"success": False, "error": "No valid checkpoints found"}


# =============================================================================
# Confidence Calculations
# =============================================================================

def calculate_confidence_decay(
    initial: float,
    age_minutes: float = 0,
    age_hours: float = 0,
    age_days: float = 0,
    decay_rate: float = 0.1,
    threshold: float | None = None,
) -> dict[str, Any]:
    """
    Calculate confidence with exponential decay.
    
    decay_rate is per minute by default.
    Use age_hours or age_days for different time scales.
    """
    # Convert all to minutes for calculation
    total_minutes = age_minutes + (age_hours * 60) + (age_days * 1440)
    
    # Apply decay: conf(t) = conf(0) * e^(-λ * t)
    decayed = initial * math.exp(-decay_rate * total_minutes)
    
    result = {
        "success": True,
        "initial_confidence": initial,
        "decayed_confidence": round(decayed, 6),
        "age_minutes": total_minutes,
        "decay_rate": decay_rate,
    }
    
    if threshold is not None:
        result["threshold"] = threshold
        result["meets_threshold"] = decayed >= threshold
    
    return result


def calculate_chain_confidence(confidences: list[float]) -> dict[str, Any]:
    """
    Calculate joint confidence for a chain of reasoning steps.
    
    conf(chain) = product of all individual confidences
    """
    if not confidences:
        return {"success": False, "error": "No confidence values provided"}
    
    joint = 1.0
    for c in confidences:
        joint *= c
    
    return {
        "success": True,
        "individual_confidences": confidences,
        "chain_length": len(confidences),
        "joint_confidence": round(joint, 6),
    }


# =============================================================================
# CLI Interface
# =============================================================================

def main() -> int:
    parser = argparse.ArgumentParser(
        prog="checkpoint",
        description="Praescientia state management tools for doctrine compliance",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    
    # create
    create_parser = subparsers.add_parser("create", help="Create a new checkpoint")
    create_parser.add_argument("--task", "-t", required=True, help="Task description")
    create_parser.add_argument("--confidence", "-c", type=float, required=True, help="Confidence score (0.0-1.0)")
    create_parser.add_argument("--assumptions", "-a", nargs="*", help="List of assumptions")
    create_parser.add_argument("--reasoning", "-r", nargs="*", help="Reasoning chain steps")
    create_parser.add_argument("--external-state", "-e", help="External state as JSON string")
    
    # list
    list_parser = subparsers.add_parser("list", help="List checkpoints")
    list_parser.add_argument("--tainted-only", action="store_true", help="Show only tainted checkpoints")
    list_parser.add_argument("--last", type=int, help="Show last N checkpoints")
    list_parser.add_argument("--json", action="store_true", help="Output as JSON")
    
    # get
    get_parser = subparsers.add_parser("get", help="Get a specific checkpoint")
    get_parser.add_argument("checkpoint_id", help="Checkpoint ID to retrieve")
    
    # taint
    taint_parser = subparsers.add_parser("taint", help="Taint checkpoint and descendants")
    taint_parser.add_argument("--from", dest="from_id", required=True, help="Checkpoint ID to start tainting from")
    taint_parser.add_argument("--reason", "-r", required=True, help="Reason for tainting")
    
    # find-valid
    subparsers.add_parser("find-valid", help="Find most recent valid checkpoint")
    
    # confidence
    conf_parser = subparsers.add_parser("confidence", help="Calculate confidence with decay")
    conf_parser.add_argument("--initial", "-i", type=float, required=True, help="Initial confidence")
    conf_parser.add_argument("--age-minutes", type=float, default=0, help="Age in minutes")
    conf_parser.add_argument("--age-hours", type=float, default=0, help="Age in hours")
    conf_parser.add_argument("--age-days", type=float, default=0, help="Age in days")
    conf_parser.add_argument("--decay-rate", "-d", type=float, default=0.1, help="Decay rate (default: 0.1 per minute)")
    conf_parser.add_argument("--threshold", type=float, help="Threshold to check against")
    
    # confidence-chain
    chain_parser = subparsers.add_parser("confidence-chain", help="Calculate chain confidence")
    chain_parser.add_argument("confidences", nargs="*", type=float, help="Confidence values")
    chain_parser.add_argument("--file", "-f", help="File with one confidence per line")
    
    args = parser.parse_args()
    
    try:
        if args.command == "create":
            ext_state = None
            if args.external_state:
                ext_state = json.loads(args.external_state)
            result = create_checkpoint(
                task=args.task,
                confidence=args.confidence,
                assumptions=args.assumptions,
                reasoning_chain=args.reasoning,
                external_state=ext_state,
            )
        
        elif args.command == "list":
            result = list_checkpoints(
                tainted_only=args.tainted_only,
                last_n=args.last,
                as_json=args.json,
            )
        
        elif args.command == "get":
            result = get_checkpoint(args.checkpoint_id)
        
        elif args.command == "taint":
            result = taint_from(args.from_id, args.reason)
        
        elif args.command == "find-valid":
            result = find_last_valid()
        
        elif args.command == "confidence":
            result = calculate_confidence_decay(
                initial=args.initial,
                age_minutes=args.age_minutes,
                age_hours=args.age_hours,
                age_days=args.age_days,
                decay_rate=args.decay_rate,
                threshold=args.threshold,
            )
        
        elif args.command == "confidence-chain":
            confidences = args.confidences or []
            if args.file:
                with open(args.file) as f:
                    confidences = [float(line.strip()) for line in f if line.strip()]
            result = calculate_chain_confidence(confidences)
        
        else:
            result = {"success": False, "error": f"Unknown command: {args.command}"}
        
        print(json.dumps(result, indent=2))
        return 0 if result.get("success") else 1
    
    except Exception as e:
        print(json.dumps({"success": False, "error": str(e)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
