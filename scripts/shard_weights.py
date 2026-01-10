#!/usr/bin/env python3
"""
Shard model weights for distributed inference across multiple workers.

This script splits the model layers into shards that can be loaded
independently by each worker in the pipeline.
"""

import argparse
import json
import re
import sys
from pathlib import Path
from collections import defaultdict

try:
    import torch
    from safetensors import safe_open
    from safetensors.torch import save_file
except ImportError as e:
    print(f"Error: Required package not installed: {e}")
    print("Run: pip install torch safetensors")
    sys.exit(1)


DEFAULT_INPUT_DIR = "./models/qwen2.5-14b-instruct-int4"
DEFAULT_OUTPUT_DIR = "./models/qwen2.5-14b-instruct-sharded"


def get_layer_index(param_name: str) -> int | None:
    """
    Extract layer index from parameter name.

    Args:
        param_name: Full parameter name (e.g., "model.layers.15.self_attn.q_proj.weight")

    Returns:
        Layer index or None if not a layer parameter
    """
    match = re.search(r"\.layers\.(\d+)\.", param_name)
    if match:
        return int(match.group(1))
    return None


def categorize_parameters(state_dict: dict) -> dict:
    """
    Categorize parameters by their role in the model.

    Args:
        state_dict: Model state dictionary

    Returns:
        Dictionary mapping category to list of (name, tensor) tuples
    """
    categories = {
        "embedding": [],  # Token embeddings
        "layers": defaultdict(list),  # Transformer layers
        "final_norm": [],  # Final layer normalization
        "lm_head": [],  # Output projection
        "other": [],  # Miscellaneous
    }

    for name, tensor in state_dict.items():
        if "embed_tokens" in name or "wte" in name:
            categories["embedding"].append((name, tensor))
        elif "lm_head" in name or "output" in name and "layer" not in name:
            categories["lm_head"].append((name, tensor))
        elif "norm" in name and "layers" not in name:
            categories["final_norm"].append((name, tensor))
        else:
            layer_idx = get_layer_index(name)
            if layer_idx is not None:
                categories["layers"][layer_idx].append((name, tensor))
            else:
                categories["other"].append((name, tensor))

    return categories


def create_shards(
    input_dir: str,
    output_dir: str,
    num_workers: int,
    layer_assignment: list[tuple[int, int]] | None = None,
) -> Path:
    """
    Create weight shards for distributed inference.

    Args:
        input_dir: Path to quantized model directory
        output_dir: Path to save shards
        num_workers: Number of workers to shard for
        layer_assignment: Optional list of (start, end) layer ranges per worker

    Returns:
        Path to sharded model directory
    """
    input_path = Path(input_dir)
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    # Load config
    with open(input_path / "config.json", encoding="utf-8") as f:
        config = json.load(f)

    num_layers = config.get("num_hidden_layers", 48)

    # Calculate layer assignment if not provided
    if layer_assignment is None:
        layers_per_worker = num_layers // num_workers
        remainder = num_layers % num_workers
        layer_assignment = []

        start = 0
        for i in range(num_workers):
            # Distribute remainder layers to first workers
            end = start + layers_per_worker + (1 if i < remainder else 0)
            layer_assignment.append((start, end))
            start = end

    print(f"Layer assignment for {num_workers} workers:")
    for i, (start, end) in enumerate(layer_assignment):
        print(f"  Worker {i}: layers {start}-{end-1} ({end - start} layers)")

    # Load all weights
    print(f"\nLoading weights from {input_path}")
    state_dict = {}

    for safetensor_file in input_path.glob("*.safetensors"):
        with safe_open(safetensor_file, framework="pt", device="cpu") as f:
            for key in f.keys():
                state_dict[key] = f.get_tensor(key)

    print(f"Loaded {len(state_dict)} tensors")

    # Categorize parameters
    categories = categorize_parameters(state_dict)

    # Create shards
    shard_info = []

    for worker_idx, (layer_start, layer_end) in enumerate(layer_assignment):
        shard_path = output_path / f"shard_{worker_idx}"
        shard_path.mkdir(exist_ok=True)

        shard_dict = {}
        is_first = worker_idx == 0
        is_last = worker_idx == num_workers - 1

        # First worker gets embeddings
        if is_first:
            for name, tensor in categories["embedding"]:
                shard_dict[name] = tensor

        # Assign layers
        for layer_idx in range(layer_start, layer_end):
            for name, tensor in categories["layers"].get(layer_idx, []):
                shard_dict[name] = tensor

        # Last worker gets final norm and lm_head
        if is_last:
            for name, tensor in categories["final_norm"]:
                shard_dict[name] = tensor
            for name, tensor in categories["lm_head"]:
                shard_dict[name] = tensor

        # Include "other" parameters in all shards (may include position embeddings, etc.)
        for name, tensor in categories["other"]:
            shard_dict[name] = tensor

        # Save shard
        if shard_dict:
            save_file(shard_dict, shard_path / "weights.safetensors")
            shard_size = sum(t.numel() * t.element_size() for t in shard_dict.values())
            print(f"Saved shard {worker_idx}: {len(shard_dict)} tensors, {shard_size / 1e9:.2f} GB")

        # Create shard metadata
        shard_meta = {
            "worker_index": worker_idx,
            "layer_start": layer_start,
            "layer_end": layer_end,
            "is_first": is_first,
            "is_last": is_last,
            "num_tensors": len(shard_dict),
            "tensor_names": list(shard_dict.keys()),
        }

        with open(shard_path / "shard_config.json", "w", encoding="utf-8") as f:
            json.dump(shard_meta, f, indent=2)

        shard_info.append(shard_meta)

    # Copy config and tokenizer to output
    for file_name in ["config.json", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json"]:
        src = input_path / file_name
        if src.exists():
            with open(src, encoding="utf-8") as f:
                content = json.load(f)
            with open(output_path / file_name, "w", encoding="utf-8") as f:
                json.dump(content, f, indent=2)

    # Create sharding manifest
    manifest = {
        "num_workers": num_workers,
        "num_layers": num_layers,
        "layer_assignment": layer_assignment,
        "shards": shard_info,
    }

    with open(output_path / "shard_manifest.json", "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)

    print(f"\nSharding complete: {output_path}")
    return output_path


def validate_shards(shard_dir: Path) -> bool:
    """Validate that all shards are complete and consistent."""
    manifest_path = shard_dir / "shard_manifest.json"

    if not manifest_path.exists():
        print("Error: No shard manifest found")
        return False

    with open(manifest_path, encoding="utf-8") as f:
        manifest = json.load(f)

    num_workers = manifest["num_workers"]
    total_layers_covered = set()

    for i in range(num_workers):
        shard_path = shard_dir / f"shard_{i}"

        if not shard_path.exists():
            print(f"Error: Missing shard directory: {shard_path}")
            return False

        weights_path = shard_path / "weights.safetensors"
        if not weights_path.exists():
            print(f"Error: Missing weights file: {weights_path}")
            return False

        config_path = shard_path / "shard_config.json"
        if not config_path.exists():
            print(f"Error: Missing shard config: {config_path}")
            return False

        with open(config_path, encoding="utf-8") as f:
            shard_config = json.load(f)

        layer_start = shard_config["layer_start"]
        layer_end = shard_config["layer_end"]

        for layer_idx in range(layer_start, layer_end):
            if layer_idx in total_layers_covered:
                print(f"Warning: Layer {layer_idx} assigned to multiple workers")
            total_layers_covered.add(layer_idx)

    expected_layers = set(range(manifest["num_layers"]))
    if total_layers_covered != expected_layers:
        missing = expected_layers - total_layers_covered
        print(f"Error: Missing layers: {missing}")
        return False

    print(f"Validation passed: {num_workers} shards covering {len(total_layers_covered)} layers")
    return True


def main():
    parser = argparse.ArgumentParser(
        description="Shard model weights for distributed inference"
    )
    parser.add_argument(
        "--input-dir",
        default=DEFAULT_INPUT_DIR,
        help=f"Input model directory (default: {DEFAULT_INPUT_DIR})",
    )
    parser.add_argument(
        "--output-dir",
        default=DEFAULT_OUTPUT_DIR,
        help=f"Output directory (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--num-workers",
        type=int,
        default=2,
        help="Number of workers to shard for (default: 2)",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Only validate existing shards",
    )
    parser.add_argument(
        "--layer-assignment",
        type=str,
        help="Custom layer assignment as JSON array of [start, end] pairs",
    )

    args = parser.parse_args()

    output_path = Path(args.output_dir)

    if args.validate_only:
        if not output_path.exists():
            print(f"Error: Shard directory does not exist: {output_path}")
            sys.exit(1)
        success = validate_shards(output_path)
        sys.exit(0 if success else 1)

    # Check input directory
    input_path = Path(args.input_dir)
    if not input_path.exists():
        print(f"Error: Input directory does not exist: {input_path}")
        print("Run quantize_model.py first to create quantized weights.")
        sys.exit(1)

    # Parse layer assignment if provided
    layer_assignment = None
    if args.layer_assignment:
        layer_assignment = json.loads(args.layer_assignment)
        layer_assignment = [tuple(x) for x in layer_assignment]

    # Create shards
    shard_path = create_shards(
        input_dir=args.input_dir,
        output_dir=args.output_dir,
        num_workers=args.num_workers,
        layer_assignment=layer_assignment,
    )

    # Validate shards
    print("\nValidating shards...")
    success = validate_shards(shard_path)

    if success:
        print("\nShards ready for distributed inference")
        print("\nNext steps:")
        print("  1. Copy shard_N directory to each worker machine")
        print("  2. Start coordinator: python coordinator/main.py")
        print("  3. Start workers: bazel run //worker -- --shard-path=shard_N")
    else:
        print("\nError: Shard validation failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
