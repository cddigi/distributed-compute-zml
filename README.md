# Distributed Compute ZML

A proof-of-concept distributed inference system for running large language models across multiple devices with heterogeneous GPU architectures using [ZML](https://zml.ai).

## Features

- **Multi-Architecture Support**: Run on NVIDIA (CUDA), AMD (ROCm), and Apple Silicon (Metal) GPUs simultaneously
- **Pipeline Parallelism**: Distribute model layers across devices for efficient memory usage
- **INT4 Quantization**: Reduce memory requirements by 75% using bitsandbytes
- **Cross-Compilation**: Build once, deploy to any supported architecture
- **Heterogeneous Clusters**: Mix different GPU vendors in the same inference pipeline

## Architecture

```
                    ┌─────────────────────┐
                    │    Coordinator      │
                    │   (Python/TCP)      │
                    └─────────┬───────────┘
                              │
            ┌─────────────────┼─────────────────┐
            │                 │                 │
            ▼                 ▼                 ▼
    ┌───────────────┐ ┌───────────────┐ ┌───────────────┐
    │  Worker 1     │ │  Worker 2     │ │  Worker 3     │
    │  (CUDA)       │ │  (ROCm)       │ │  (Metal)      │
    │  Layers 0-15  │ │  Layers 16-31 │ │  Layers 32-47 │
    └───────────────┘ └───────────────┘ └───────────────┘
```

The system uses **pipeline parallelism** where each worker handles a subset of transformer layers. Activations flow through the pipeline from the first worker (which handles embeddings) to the last worker (which produces logits).

## Supported Model

- **Qwen2.5-14B-Instruct** ([HuggingFace](https://huggingface.co/Qwen/Qwen2.5-14B-Instruct))
  - 14 billion parameters
  - 48 transformer layers
  - ~28GB FP16, ~7GB INT4

## Requirements

### Software
- Python 3.11+
- [uv](https://docs.astral.sh/uv/) (Python package manager)
- Bazelisk (Bazel version manager)
- Git

### Hardware
- At least 2 devices with GPUs
- Any combination of:
  - NVIDIA GPUs (RTX 20/30/40 series, Quadro, Tesla)
  - AMD GPUs (RX 6000/7000 series, MI series)
  - Apple Silicon (M1/M2/M3/M4)
- 16GB+ system RAM per device
- Network connectivity between devices

## Quick Start

### 1. Setup Environment (~5 minutes)

```bash
git clone <repository-url>
cd distributed-compute-zml
./scripts/setup.sh
```

### 2. Download and Prepare Model (~30-60 minutes)

```bash
# Download model (~28GB)
uv run python scripts/download_model.py

# Quantize to INT4 (~7GB)
uv run python scripts/quantize_model.py

# Shard for 2 workers
uv run python scripts/shard_weights.py --num-workers 2
```

### 3. Build Workers

```bash
# Build for your hardware
./scripts/build_all.sh cuda    # NVIDIA
./scripts/build_all.sh rocm    # AMD
./scripts/build_all.sh metal   # Apple Silicon

# Or build all architectures
./scripts/build_all.sh
```

### 4. Run Distributed Inference

#### Single Machine (2 GPUs)

```bash
# Terminal 1: Start coordinator
uv run python coordinator/main.py --model-path ./models/qwen2.5-14b-instruct-sharded --port 50050

# Terminal 2: Start worker 1 (first half of layers)
./build/linux-cuda/worker --shard-path ./models/qwen2.5-14b-instruct-sharded/shard_0 --port 50051

# Terminal 3: Start worker 2 (second half of layers)
./build/linux-cuda/worker --shard-path ./models/qwen2.5-14b-instruct-sharded/shard_1 --port 50052
```

#### Multiple Machines (Heterogeneous)

```bash
# Machine 1 (NVIDIA GPU) - Coordinator + Worker
uv run python coordinator/main.py --model-path ./models/qwen2.5-14b-instruct-sharded --port 50050
./build/linux-cuda/worker --shard-path ./models/shard_0 --coordinator-host localhost --port 50051

# Machine 2 (AMD GPU) - Worker only
./build/linux-rocm/worker --shard-path ./models/shard_1 --coordinator-host machine1.local --port 50051

# Machine 3 (Apple Silicon) - Worker only
./build/macos-metal/worker --shard-path ./models/shard_2 --coordinator-host machine1.local --port 50051
```

### 5. Test Inference

```bash
# Check cluster status
uv run python scripts/test_inference.py --status

# Send a prompt
uv run python scripts/test_inference.py --prompt "Explain quantum computing"

# Interactive mode
uv run python scripts/test_inference.py --interactive

# Run benchmark
uv run python scripts/test_inference.py --benchmark
```

## Project Structure

```
distributed-compute-zml/
├── coordinator/              # Python coordinator service
│   ├── main.py              # Entry point
│   ├── pipeline.py          # Pipeline orchestration
│   ├── worker_manager.py    # Worker registration & health
│   └── tokenizer.py         # Tokenization handling
├── worker/                   # ZML inference worker (Zig)
│   ├── BUILD.bazel          # Bazel build config
│   └── src/
│       ├── main.zig         # Worker entry point
│       └── qwen.zig         # Qwen model implementation
├── scripts/
│   ├── setup.sh             # Environment setup
│   ├── download_model.py    # HuggingFace download
│   ├── quantize_model.py    # INT4 quantization
│   ├── shard_weights.py     # Weight sharding
│   ├── build_all.sh         # Multi-arch build
│   └── test_inference.py    # Test client
├── proto/
│   └── inference.proto      # Protocol definitions
├── pyproject.toml           # Python dependencies (uv)
├── MODULE.bazel             # Bazel module config
├── BUILD.bazel              # Root build file
├── .bazelrc                 # Build configurations
├── IMPLEMENTATION_PLAN.md   # Development plan
├── models/                  # Model weights (created by scripts)
├── build/                   # Build outputs
└── README.md                # This file
```

## Configuration

### Build Configurations

The `.bazelrc` file contains configurations for different architectures:

```bash
# Build for specific architecture
bazel build --config=release --config=cuda //worker:worker   # NVIDIA
bazel build --config=release --config=rocm //worker:worker   # AMD
bazel build --config=release --config=metal //worker:worker  # Apple
bazel build --config=release --config=cpu //worker:worker    # CPU fallback
```

### Custom Layer Assignment

For uneven GPU capabilities, assign more layers to faster GPUs:

```bash
# 32 layers on GPU1 (faster), 16 layers on GPU2 (slower)
uv run python scripts/shard_weights.py \
  --num-workers 2 \
  --layer-assignment '[[0, 32], [32, 48]]'
```

### Environment Variables

```bash
export COORDINATOR_HOST=192.168.1.100
export COORDINATOR_PORT=50050
export WORKER_PORT=50051
```

## Technical Details

### Why ZML?

[ZML](https://zml.ai) is a high-performance AI inference stack built on:
- **Zig** programming language for systems-level performance
- **OpenXLA/MLIR** for optimized computation graphs
- **Bazel** for reproducible cross-compilation

Key advantages:
- Same code compiles to CUDA, ROCm, Metal, and CPU
- No Python runtime in production workers
- Demonstrated 2x performance vs TensorRT-LLM on H100

### Pipeline Parallelism

Unlike tensor parallelism (which splits individual operations), pipeline parallelism:
- Assigns complete layers to each worker
- Passes activation tensors between workers
- Works across network boundaries
- Simpler to implement for heterogeneous hardware

### Quantization

Uses bitsandbytes NF4 (Normal Float 4-bit) quantization:
- 75% memory reduction (28GB → 7GB)
- Minimal quality loss on benchmarks
- Double quantization for scale factors

## Troubleshooting

### "Pipeline not ready"
- Verify all workers are connected: `uv run python scripts/test_inference.py --status`
- Check that shards cover all layers without gaps
- Ensure workers registered with correct layer ranges

### "Out of memory"
- Use more workers with fewer layers each
- Reduce `--max-seq-len` in coordinator
- Verify INT4 quantization was applied

### "Connection refused"
- Check coordinator is running
- Verify firewall allows ports 50050-50053
- Test network connectivity between machines

### Build failures
- Ensure Bazel/bazelisk is installed
- Run `bazel clean --expunge` and retry
- Check ZML repository is accessible

## Performance Tuning

1. **Network**: Use 10GbE+ between machines
2. **Layer distribution**: Put more layers on faster GPUs
3. **Batch size**: Increase for higher throughput (needs more memory)
4. **Sequence length**: Decrease for lower latency

## References

- [ZML Documentation](https://docs.zml.ai)
- [ZML GitHub](https://github.com/zml/zml)
- [Qwen2.5 Model](https://huggingface.co/Qwen/Qwen2.5-14B-Instruct)
- [bitsandbytes Quantization](https://github.com/TimDettmers/bitsandbytes)

## License

Apache 2.0

## Acknowledgments

- [ZML](https://zml.ai) for the hardware-agnostic inference stack
- [Qwen Team](https://github.com/QwenLM) for the open-source model
- [HuggingFace](https://huggingface.co) for model hosting and transformers library
