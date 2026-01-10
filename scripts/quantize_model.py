#!/usr/bin/env python3
"""
Quantize Qwen2.5-14B-Instruct model to INT4 using bitsandbytes.

This script creates quantized weights that reduce memory usage by ~75%
while maintaining good inference quality.
"""

import argparse
import json
import os
import sys
from pathlib import Path

try:
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
    from safetensors.torch import save_file
except ImportError as e:
    print(f"Error: Required package not installed: {e}")
    print("Run: pip install torch transformers bitsandbytes safetensors accelerate")
    sys.exit(1)


DEFAULT_INPUT_DIR = "./models/qwen2.5-14b-instruct"
DEFAULT_OUTPUT_DIR = "./models/qwen2.5-14b-instruct-int4"


def create_bnb_config(bits: int = 4) -> BitsAndBytesConfig:
    """
    Create bitsandbytes quantization configuration.

    Args:
        bits: Number of bits for quantization (4 or 8)

    Returns:
        BitsAndBytesConfig for model loading
    """
    if bits == 4:
        return BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",  # Normal Float 4-bit
            bnb_4bit_compute_dtype=torch.bfloat16,
            bnb_4bit_use_double_quant=True,  # Nested quantization for scales
        )
    elif bits == 8:
        return BitsAndBytesConfig(
            load_in_8bit=True,
            llm_int8_threshold=6.0,
        )
    else:
        raise ValueError(f"Unsupported bit width: {bits}. Use 4 or 8.")


def quantize_model(
    input_dir: str,
    output_dir: str,
    bits: int = 4,
    device_map: str = "auto",
) -> Path:
    """
    Load model and quantize using bitsandbytes.

    Args:
        input_dir: Path to original model directory
        output_dir: Path to save quantized model
        bits: Quantization bit width (4 or 8)
        device_map: Device mapping for model loading

    Returns:
        Path to quantized model directory
    """
    input_path = Path(input_dir)
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    print(f"Loading model from {input_path}")
    print(f"Quantizing to INT{bits}")

    # Create quantization config
    bnb_config = create_bnb_config(bits)

    # Load model with quantization
    model = AutoModelForCausalLM.from_pretrained(
        str(input_path),
        quantization_config=bnb_config,
        device_map=device_map,
        dtype=torch.bfloat16,
        trust_remote_code=True,
    )

    # Load tokenizer
    tokenizer = AutoTokenizer.from_pretrained(
        str(input_path),
        trust_remote_code=True,
    )

    print("Model loaded and quantized")

    # Save quantized model
    print(f"Saving quantized model to {output_path}")

    # Save model state dict in safetensors format
    # Note: bitsandbytes quantized models need special handling
    state_dict = {}
    for name, param in model.named_parameters():
        if hasattr(param, "quant_state"):
            # Quantized parameter - save the quantized representation
            state_dict[name] = param.data
            # Also save quantization metadata
            quant_state = param.quant_state
            state_dict[f"{name}.quant_state.absmax"] = quant_state.absmax
            state_dict[f"{name}.quant_state.code"] = quant_state.code
        else:
            state_dict[name] = param.data

    # Save weights
    save_file(state_dict, output_path / "model.safetensors")

    # Save tokenizer
    tokenizer.save_pretrained(str(output_path))

    # Copy and update config
    config = model.config.to_dict()
    config["quantization_config"] = {
        "quant_method": "bitsandbytes",
        "bits": bits,
        "quant_type": "nf4" if bits == 4 else "int8",
        "double_quant": True if bits == 4 else False,
    }

    with open(output_path / "config.json", "w") as f:
        json.dump(config, f, indent=2)

    # Create quantization metadata file
    quant_meta = {
        "original_model": str(input_path),
        "quantization_method": "bitsandbytes",
        "bits": bits,
        "quant_type": bnb_config.bnb_4bit_quant_type if bits == 4 else "int8",
        "compute_dtype": "bfloat16",
        "double_quant": bnb_config.bnb_4bit_use_double_quant if bits == 4 else False,
    }

    with open(output_path / "quantization_config.json", "w") as f:
        json.dump(quant_meta, f, indent=2)

    print(f"Quantized model saved to {output_path}")
    return output_path


def estimate_memory_savings(config_path: Path, bits: int) -> None:
    """Print estimated memory savings from quantization."""
    with open(config_path) as f:
        config = json.load(f)

    hidden_size = config.get("hidden_size", 5120)
    num_layers = config.get("num_hidden_layers", 48)
    intermediate_size = config.get("intermediate_size", 13696)
    vocab_size = config.get("vocab_size", 152064)

    # Estimate parameter count
    params = (
        vocab_size * hidden_size  # embed_tokens
        + num_layers
        * (
            4 * hidden_size * hidden_size  # attention (q, k, v, o)
            + 3 * hidden_size * intermediate_size  # MLP (gate, up, down)
            + 2 * hidden_size  # layer norms
        )
        + hidden_size  # final norm
        + vocab_size * hidden_size  # lm_head
    )

    fp16_gb = params * 2 / (1024**3)
    int8_gb = params * 1 / (1024**3)
    int4_gb = params * 0.5 / (1024**3)

    print("\nMemory Estimates:")
    print(f"  Parameters: {params / 1e9:.2f}B")
    print(f"  FP16: {fp16_gb:.2f} GB")
    print(f"  INT8: {int8_gb:.2f} GB (50% reduction)")
    print(f"  INT4: {int4_gb:.2f} GB (75% reduction)")
    print(f"  Selected (INT{bits}): {int4_gb if bits == 4 else int8_gb:.2f} GB")


def main():
    parser = argparse.ArgumentParser(
        description="Quantize Qwen2.5-14B-Instruct to INT4 using bitsandbytes"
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
        "--bits",
        type=int,
        default=4,
        choices=[4, 8],
        help="Quantization bit width (default: 4)",
    )
    parser.add_argument(
        "--device-map",
        default="auto",
        help="Device mapping (default: auto)",
    )

    args = parser.parse_args()

    # Check input directory
    input_path = Path(args.input_dir)
    if not input_path.exists():
        print(f"Error: Input directory does not exist: {input_path}")
        print("Run download_model.py first to download the model.")
        sys.exit(1)

    config_path = input_path / "config.json"
    if config_path.exists():
        estimate_memory_savings(config_path, args.bits)

    # Quantize model
    output_path = quantize_model(
        input_dir=args.input_dir,
        output_dir=args.output_dir,
        bits=args.bits,
        device_map=args.device_map,
    )

    print(f"\nQuantized model ready at: {output_path}")
    print("\nNext steps:")
    print("  Run shard_weights.py to split for distributed inference")


if __name__ == "__main__":
    main()
