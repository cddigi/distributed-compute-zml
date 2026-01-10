#!/bin/bash
# Build workers for all supported architectures
#
# Usage:
#   ./scripts/build_all.sh              # Build all architectures
#   ./scripts/build_all.sh cuda         # Build CUDA only
#   ./scripts/build_all.sh rocm metal   # Build ROCm and Metal

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"

cd "$PROJECT_ROOT"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

log_info() {
    echo -e "${GREEN}[INFO]${NC} $1"
}

log_warn() {
    echo -e "${YELLOW}[WARN]${NC} $1"
}

log_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

# Architectures to build
if [ $# -eq 0 ]; then
    ARCHITECTURES=("cuda" "rocm" "metal" "cpu")
else
    ARCHITECTURES=("$@")
fi

# Build output directory
BUILD_OUTPUT="$PROJECT_ROOT/build"
mkdir -p "$BUILD_OUTPUT"

# Check for bazel
if ! command -v bazel &> /dev/null; then
    log_error "bazel not found. Please install bazelisk:"
    echo "  macOS: brew install bazelisk"
    echo "  Linux: curl -L -o /usr/local/bin/bazel https://github.com/bazelbuild/bazelisk/releases/download/v1.25.0/bazelisk-linux-amd64"
    exit 1
fi

log_info "Building workers for architectures: ${ARCHITECTURES[*]}"

# Build each architecture
for arch in "${ARCHITECTURES[@]}"; do
    log_info "Building for $arch..."

    case "$arch" in
        cuda)
            BUILD_FLAGS="--config=release --config=cuda"
            PLATFORM_DIR="linux-cuda"
            ;;
        rocm)
            BUILD_FLAGS="--config=release --config=rocm"
            PLATFORM_DIR="linux-rocm"
            ;;
        metal)
            BUILD_FLAGS="--config=release --config=metal"
            PLATFORM_DIR="macos-metal"
            ;;
        cpu)
            BUILD_FLAGS="--config=release --config=cpu"
            PLATFORM_DIR="cpu"
            ;;
        *)
            log_warn "Unknown architecture: $arch, skipping"
            continue
            ;;
    esac

    # Create output directory
    OUTPUT_DIR="$BUILD_OUTPUT/$PLATFORM_DIR"
    mkdir -p "$OUTPUT_DIR"

    # Build worker
    if bazel build $BUILD_FLAGS //worker:worker 2>&1 | tee "$OUTPUT_DIR/build.log"; then
        log_info "Built $arch worker successfully"

        # Copy binary to output
        BINARY_PATH=$(bazel cquery $BUILD_FLAGS --output=files //worker:worker 2>/dev/null | head -1)
        if [ -n "$BINARY_PATH" ] && [ -f "$BINARY_PATH" ]; then
            cp "$BINARY_PATH" "$OUTPUT_DIR/worker"
            chmod +x "$OUTPUT_DIR/worker"
            log_info "Binary copied to $OUTPUT_DIR/worker"
        fi
    else
        log_error "Failed to build $arch worker"
        # Continue with other architectures
    fi
done

# Summary
log_info "Build complete. Outputs:"
find "$BUILD_OUTPUT" -name "worker" -type f -exec ls -lh {} \;

# Create deployment package
log_info "Creating deployment package..."
PACKAGE_NAME="distributed-worker-$(date +%Y%m%d)"
PACKAGE_DIR="$BUILD_OUTPUT/$PACKAGE_NAME"
mkdir -p "$PACKAGE_DIR"

# Copy binaries
for arch_dir in "$BUILD_OUTPUT"/*/; do
    if [ -f "$arch_dir/worker" ]; then
        arch_name=$(basename "$arch_dir")
        cp "$arch_dir/worker" "$PACKAGE_DIR/worker-$arch_name"
    fi
done

# Copy scripts and configs
cp -r "$PROJECT_ROOT/scripts" "$PACKAGE_DIR/"
cp -r "$PROJECT_ROOT/coordinator" "$PACKAGE_DIR/"
cp "$PROJECT_ROOT/IMPLEMENTATION_PLAN.md" "$PACKAGE_DIR/" 2>/dev/null || true

# Create tarball
cd "$BUILD_OUTPUT"
tar -czvf "$PACKAGE_NAME.tar.gz" "$PACKAGE_NAME"
log_info "Package created: $BUILD_OUTPUT/$PACKAGE_NAME.tar.gz"

echo ""
log_info "Deployment instructions:"
echo "  1. Copy the appropriate worker binary to each machine"
echo "  2. Copy the model shards to each machine"
echo "  3. Start the coordinator: python coordinator/main.py --model-path ./models/sharded"
echo "  4. Start workers on each machine:"
echo "     ./worker-linux-cuda --shard-path ./models/shard_0 --port 50051"
echo "     ./worker-linux-rocm --shard-path ./models/shard_1 --port 50052"
echo "     ./worker-macos-metal --shard-path ./models/shard_2 --port 50053"
