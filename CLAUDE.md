# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Distributed inference system for running LLMs across multiple devices with heterogeneous GPU architectures (NVIDIA CUDA, AMD ROCm, Apple Metal) using ZML. The system implements pipeline parallelism where model layers are distributed across workers.

## Architecture

```
Coordinator (Python/TCP) → Worker 1 (Zig/ZML) → Worker 2 → Worker N
                            Layers 0-15          Layers 16-31   ...
```

- **Coordinator** (`coordinator/`): Python service handling tokenization, worker management, and pipeline orchestration
- **Worker** (`worker/`): Zig binary built with ZML that loads weight shards and runs forward passes
- **Communication**: TCP with custom binary protocol for activation tensor transfer

## Build Commands

### Linux/macOS

```bash
# Setup environment (installs uv, syncs dependencies)
./scripts/setup.sh

# Build worker for specific architecture
bazel build --config=release --config=cuda //worker:worker   # NVIDIA
bazel build --config=release --config=rocm //worker:worker   # AMD
bazel build --config=release --config=metal //worker:worker  # Apple Silicon
bazel build --config=release --config=cpu //worker:worker    # CPU

# Build all architectures at once
./scripts/build_all.sh

# Clean build
bazel clean --expunge
```

### Windows (PowerShell)

```powershell
# Setup environment (installs uv, syncs dependencies)
.\scripts\setup.ps1

# Build worker for specific architecture
bazel build --config=release --config=cuda //worker:worker   # NVIDIA
bazel build --config=release --config=cpu //worker:worker    # CPU

# Build all architectures at once
.\scripts\build_all.ps1

# Build specific architecture
.\scripts\build_all.ps1 cuda
.\scripts\build_all.ps1 cpu

# Clean build
bazel clean --expunge
```

**Note:** Windows supports CUDA and CPU backends. ROCm has limited Windows support; Metal is macOS-only.

## Python Commands (use uv)

All Python scripts must be run with `uv run`:

```bash
# Install/sync dependencies
uv sync

# Run scripts
uv run python scripts/download_model.py
uv run python scripts/quantize_model.py
uv run python scripts/shard_weights.py --num-workers 2
uv run python scripts/test_inference.py --status

# Run coordinator
uv run python coordinator/main.py --model-path ./models/qwen2.5-14b-instruct-sharded --port 50050

# Add new dependency
uv add <package>

# Lint code
uv run ruff check .
uv run ruff format .

# Run tests
uv run pytest
```

## Running the System

### Linux/macOS

```bash
# 1. Prepare model (download, quantize, shard)
uv run python scripts/download_model.py
uv run python scripts/quantize_model.py
uv run python scripts/shard_weights.py --num-workers 2

# 2. Start coordinator
uv run python coordinator/main.py --model-path ./models/qwen2.5-14b-instruct-sharded --port 50050

# 3. Start workers (separate terminals)
./build/linux-cuda/worker --shard-path ./models/qwen2.5-14b-instruct-sharded/shard_0 --port 50051
./build/linux-cuda/worker --shard-path ./models/qwen2.5-14b-instruct-sharded/shard_1 --port 50052

# 4. Test inference
uv run python scripts/test_inference.py --status
uv run python scripts/test_inference.py --prompt "Hello"
uv run python scripts/test_inference.py --interactive
```

### Windows (PowerShell)

```powershell
# 1. Prepare model (download, quantize, shard)
uv run python scripts/download_model.py
uv run python scripts/quantize_model.py
uv run python scripts/shard_weights.py --num-workers 2

# 2. Start coordinator
uv run python coordinator/main.py --model-path .\models\qwen2.5-14b-instruct-sharded --port 50050

# 3. Start workers (separate terminals)
.\build\windows-cuda\worker.exe --shard-path .\models\qwen2.5-14b-instruct-sharded\shard_0 --port 50051
.\build\windows-cuda\worker.exe --shard-path .\models\qwen2.5-14b-instruct-sharded\shard_1 --port 50052

# 4. Test inference
uv run python scripts/test_inference.py --status
uv run python scripts/test_inference.py --prompt "Hello"
uv run python scripts/test_inference.py --interactive
```

## Key Components

### Coordinator (Python)
- `coordinator/main.py`: Entry point, TCP server for workers and clients
- `coordinator/pipeline.py`: Routes activations through worker pipeline, handles token generation
- `coordinator/worker_manager.py`: Worker registration, health checks, connection management
- `coordinator/tokenizer.py`: Tokenization with HuggingFace transformers fallback

### Worker (Zig)
- `worker/src/main.zig`: Entry point, TCP server, weight loading, inference loop
- `worker/src/qwen.zig`: Qwen2.5 model implementation (RMSNorm, SwiGLU, RoPE, GQA)

### Scripts
- `scripts/download_model.py`: Downloads from HuggingFace Hub
- `scripts/quantize_model.py`: INT4 quantization using bitsandbytes
- `scripts/shard_weights.py`: Splits weights by layer for distributed workers
- `scripts/setup.sh` / `scripts/setup.ps1`: Environment setup (Linux/macOS and Windows)
- `scripts/build_all.sh` / `scripts/build_all.ps1`: Multi-architecture build (Linux/macOS and Windows)

### Tools
External pre-compiled binaries used by sub-agents are stored in `tools/`:
- `tools/cyber.exe`: Cyber Script interpreter for running `.cy` scripts

Usage:
```bash
./tools/cyber.exe <script.cy>      # Linux/macOS
.\tools\cyber.exe <script.cy>      # Windows
```

## Build System

Uses Bazel with ZML as external dependency (defined in `MODULE.bazel`). Architecture-specific configs are in `.bazelrc`:
- `--config=cuda`: NVIDIA GPUs
- `--config=rocm`: AMD GPUs
- `--config=metal`: Apple Silicon
- `--config=cpu`: CPU fallback
- `--config=release`: Optimized build
- `--config=debug`: Debug symbols

## Python Dependency Management

Uses `uv` for Python package management. Dependencies defined in `pyproject.toml`.

## Model Details

Target model: Qwen2.5-14B-Instruct (48 layers, 5120 hidden size)
- Original: ~28GB FP16
- Quantized: ~7GB INT4
- Sharding: Layers distributed evenly across workers

## Protocol

Workers communicate via TCP with length-prefixed binary messages:
- Message types: Forward request (0x01), Status (0x02), Registration (0x10), Heartbeat (0x11), Inference (0x20), Status request (0x21)
- Tensors serialized as: ndim (4B) + dims (N×8B) + dtype (4B) + data

## Custom Layer Assignment

For heterogeneous clusters with GPUs of different capabilities, assign more layers to faster GPUs:

```bash
# 32 layers on GPU1 (faster), 16 layers on GPU2 (slower)
uv run python scripts/shard_weights.py \
  --num-workers 2 \
  --layer-assignment '[[0, 32], [32, 48]]'
```

## Environment Variables

```bash
COORDINATOR_HOST=<ip>     # Coordinator address
COORDINATOR_PORT=50050    # Coordinator port
WORKER_PORT=50051         # Worker base port
```
