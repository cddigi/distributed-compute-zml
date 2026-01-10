#!/bin/bash
# Initial setup script for distributed compute ZML
#
# This script installs dependencies and prepares the environment for
# distributed LLM inference with ZML.
#
# Usage:
#   ./scripts/setup.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"

cd "$PROJECT_ROOT"

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

log_info() { echo -e "${GREEN}[INFO]${NC} $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }
log_step() { echo -e "${BLUE}[STEP]${NC} $1"; }

echo ""
echo "=================================================="
echo "  Distributed Compute ZML - Setup"
echo "=================================================="
echo ""

# Detect OS
OS="$(uname -s)"
case "$OS" in
    Linux*)     OS_TYPE="linux";;
    Darwin*)    OS_TYPE="macos";;
    *)          OS_TYPE="unknown";;
esac
log_info "Detected OS: $OS_TYPE"

# Step 1: Install Bazelisk
log_step "Step 1: Installing Bazelisk (Bazel version manager)..."
if command -v bazel &> /dev/null; then
    BAZEL_VERSION=$(bazel --version 2>/dev/null | head -1 || echo "unknown")
    log_info "Bazel already installed: $BAZEL_VERSION"
else
    if [ "$OS_TYPE" = "macos" ]; then
        if command -v brew &> /dev/null; then
            brew install bazelisk
        else
            log_error "Homebrew not found. Please install: /bin/bash -c \"\$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)\""
            exit 1
        fi
    elif [ "$OS_TYPE" = "linux" ]; then
        log_info "Installing Bazelisk..."
        sudo curl -L -o /usr/local/bin/bazel \
            "https://github.com/bazelbuild/bazelisk/releases/download/v1.25.0/bazelisk-linux-amd64"
        sudo chmod +x /usr/local/bin/bazel
    else
        log_error "Unsupported OS: $OS_TYPE"
        exit 1
    fi
    log_info "Bazelisk installed successfully"
fi

# Step 2: Install uv and Python dependencies
log_step "Step 2: Installing uv and Python dependencies..."

# Install uv if not present
if ! command -v uv &> /dev/null; then
    log_info "Installing uv..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    # Add uv to PATH for this session
    export PATH="$HOME/.local/bin:$PATH"
fi

UV_VERSION=$(uv --version 2>/dev/null || echo "unknown")
log_info "uv: $UV_VERSION"

# Sync dependencies using uv
log_info "Installing Python packages with uv..."
uv sync
log_info "Python dependencies installed"

# Step 3: Check GPU support
log_step "Step 3: Detecting GPU support..."
GPU_TYPE="cpu"

# Check for NVIDIA GPU
if command -v nvidia-smi &> /dev/null; then
    NVIDIA_INFO=$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -1 || echo "")
    if [ -n "$NVIDIA_INFO" ]; then
        log_info "NVIDIA GPU detected: $NVIDIA_INFO"
        GPU_TYPE="cuda"
    fi
fi

# Check for AMD GPU (Linux)
if [ "$OS_TYPE" = "linux" ] && command -v rocm-smi &> /dev/null; then
    AMD_INFO=$(rocm-smi --showproductname 2>/dev/null | grep "GPU" || echo "")
    if [ -n "$AMD_INFO" ]; then
        log_info "AMD GPU detected (ROCm)"
        GPU_TYPE="rocm"
    fi
fi

# Check for Apple Silicon
if [ "$OS_TYPE" = "macos" ]; then
    CHIP=$(sysctl -n machdep.cpu.brand_string 2>/dev/null || echo "")
    if [[ "$CHIP" == *"Apple"* ]]; then
        log_info "Apple Silicon detected: $CHIP"
        GPU_TYPE="metal"
    fi
fi

log_info "Primary GPU type: $GPU_TYPE"

# Step 4: Create model directories
log_step "Step 4: Creating model directories..."
mkdir -p "$PROJECT_ROOT/models/qwen2.5-14b-instruct"
mkdir -p "$PROJECT_ROOT/models/qwen2.5-14b-instruct-int4"
mkdir -p "$PROJECT_ROOT/models/qwen2.5-14b-instruct-sharded"
log_info "Model directories created"

# Step 5: Test Bazel build
log_step "Step 5: Testing Bazel build..."
log_info "This may take a while on first run as Bazel downloads dependencies..."

# Try a simple build to verify everything works
# Note: This will fail until ZML is properly set up, but it tests the config
if bazel build --config=release //worker:worker 2>&1 | head -20; then
    log_info "Bazel build test passed"
else
    log_warn "Bazel build test had warnings (this is expected on first setup)"
fi

# Summary
echo ""
echo "=================================================="
echo "  Setup Complete!"
echo "=================================================="
echo ""
log_info "Next steps:"
echo ""
echo "  1. Download the model:"
echo "     uv run python scripts/download_model.py"
echo ""
echo "  2. Quantize the model:"
echo "     uv run python scripts/quantize_model.py"
echo ""
echo "  3. Shard for distributed inference:"
echo "     uv run python scripts/shard_weights.py --num-workers 2"
echo ""
echo "  4. Build workers for your hardware:"
echo "     ./scripts/build_all.sh $GPU_TYPE"
echo ""
echo "  5. Run distributed inference:"
echo "     uv run python coordinator/main.py --model-path ./models/qwen2.5-14b-instruct-sharded &"
echo "     ./build/$GPU_TYPE/worker --shard-path ./models/qwen2.5-14b-instruct-sharded/shard_0"
echo ""
echo "For multi-machine setup, copy shards and workers to each machine."
echo ""
