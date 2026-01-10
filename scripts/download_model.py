#!/usr/bin/env python3
"""
Download Qwen2.5-14B-Instruct model from HuggingFace.

This script downloads the model weights, tokenizer, and configuration
in a format compatible with ZML.
"""

import argparse
import os
import sys
from pathlib import Path

try:
    from huggingface_hub import snapshot_download, login
    from transformers import AutoTokenizer, AutoConfig
except ImportError:
    print("Error: Required packages not installed.")
    print("Run: pip install huggingface_hub transformers")
    sys.exit(1)


DEFAULT_MODEL = "Qwen/Qwen2.5-14B-Instruct"
DEFAULT_OUTPUT_DIR = "./models/qwen2.5-14b-instruct"


def download_model(
    model_id: str,
    output_dir: str,
    token: str | None = None,
    exclude_patterns: list[str] | None = None,
) -> Path:
    """
    Download model from HuggingFace Hub.

    Args:
        model_id: HuggingFace model identifier
        output_dir: Local directory to save model
        token: HuggingFace API token (optional for public models)
        exclude_patterns: File patterns to exclude from download

    Returns:
        Path to downloaded model directory
    """
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    if token:
        login(token=token)

    # Default exclusions - skip PyTorch checkpoint files (we want safetensors)
    if exclude_patterns is None:
        exclude_patterns = [
            "*.pth",
            "*.pt",
            "*.bin",
            "original/*",
            "consolidated.*",
        ]

    print(f"Downloading {model_id} to {output_path}")
    print(f"Excluding patterns: {exclude_patterns}")

    # Download model files
    downloaded_path = snapshot_download(
        repo_id=model_id,
        local_dir=str(output_path),
        ignore_patterns=exclude_patterns,
        resume_download=True,
    )

    print(f"Download complete: {downloaded_path}")

    # Verify required files
    required_files = [
        "config.json",
        "tokenizer.json",
    ]

    safetensor_files = list(output_path.glob("*.safetensors"))
    if not safetensor_files:
        print("Warning: No safetensors files found. Model may not be compatible.")

    for f in required_files:
        if not (output_path / f).exists():
            print(f"Warning: Missing required file: {f}")

    return output_path


def print_model_info(model_dir: Path) -> None:
    """Print model information."""
    config_path = model_dir / "config.json"

    if config_path.exists():
        config = AutoConfig.from_pretrained(str(model_dir))
        print("\nModel Configuration:")
        print(f"  Architecture: {config.architectures}")
        print(f"  Hidden size: {config.hidden_size}")
        print(f"  Num layers: {config.num_hidden_layers}")
        print(f"  Num attention heads: {config.num_attention_heads}")
        print(f"  Vocab size: {config.vocab_size}")
        print(f"  Max position embeddings: {config.max_position_embeddings}")

        # Estimate memory requirements
        params_b = sum(
            [
                config.vocab_size * config.hidden_size,  # embeddings
                config.num_hidden_layers
                * (
                    4 * config.hidden_size * config.hidden_size  # attention
                    + 3 * config.hidden_size * config.intermediate_size  # MLP
                ),
                config.vocab_size * config.hidden_size,  # lm_head
            ]
        )
        print(f"\nEstimated parameters: {params_b / 1e9:.2f}B")
        print(f"FP16 memory: {params_b * 2 / 1e9:.2f} GB")
        print(f"INT4 memory: {params_b * 0.5 / 1e9:.2f} GB")

    # List weight files
    print("\nWeight files:")
    for f in sorted(model_dir.glob("*.safetensors")):
        size_gb = f.stat().st_size / (1024**3)
        print(f"  {f.name}: {size_gb:.2f} GB")


def main():
    parser = argparse.ArgumentParser(
        description="Download Qwen2.5-14B-Instruct model from HuggingFace"
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Model ID on HuggingFace (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--output-dir",
        default=DEFAULT_OUTPUT_DIR,
        help=f"Output directory (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--token",
        help="HuggingFace API token (or set HF_TOKEN env var)",
    )
    parser.add_argument(
        "--include-pytorch",
        action="store_true",
        help="Also download PyTorch checkpoint files",
    )

    args = parser.parse_args()

    # Get token from args or environment
    token = args.token or os.environ.get("HF_TOKEN")

    # Set exclusion patterns
    exclude = None if args.include_pytorch else ["*.pth", "*.pt", "*.bin"]

    # Download model
    model_dir = download_model(
        model_id=args.model,
        output_dir=args.output_dir,
        token=token,
        exclude_patterns=exclude,
    )

    # Print model info
    print_model_info(model_dir)

    print(f"\nModel ready at: {model_dir}")
    print("\nNext steps:")
    print("  1. Run quantize_model.py to create INT4 weights")
    print("  2. Run shard_weights.py to split for distributed inference")


if __name__ == "__main__":
    main()
