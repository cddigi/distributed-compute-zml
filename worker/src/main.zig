// Distributed Inference Worker
// Runs on each device and handles forward passes through assigned layers
//
// Usage:
//   bazel run --config=cuda //worker -- --shard-path=models/shard_0 --port=50051
//   bazel run --config=rocm //worker -- --shard-path=models/shard_1 --port=50052
//   bazel run --config=metal //worker -- --shard-path=models/shard_2 --port=50053

const std = @import("std");
const zml = @import("zml");
const asynk = @import("async");
const clap = @import("clap");

const qwen = @import("qwen.zig");

const Tensor = zml.Tensor;
const Buffer = zml.Buffer;

/// Worker state
const WorkerState = struct {
    allocator: std.mem.Allocator,
    config: qwen.QwenConfig,
    model: qwen.QwenModel,
    platform: zml.Platform,
    executable: zml.CompiledModule,
    worker_id: []const u8,
    is_ready: bool = false,

    // Statistics
    requests_processed: u64 = 0,
    total_forward_time_ms: f64 = 0,
};

/// CLI arguments
const CliArgs = struct {
    shard_path: []const u8,
    config_path: []const u8,
    port: u16,
    coordinator_host: []const u8,
    coordinator_port: u16,
    worker_id: ?[]const u8,
};

/// Parse command line arguments
fn parseArgs(allocator: std.mem.Allocator) !CliArgs {
    const params = comptime clap.parseParamsComptime(
        \\-s, --shard-path <PATH>       Path to weight shard directory (required)
        \\-c, --config-path <PATH>      Path to model config.json
        \\-p, --port <PORT>             Worker gRPC port (default: 50051)
        \\--coordinator-host <HOST>     Coordinator hostname (default: localhost)
        \\--coordinator-port <PORT>     Coordinator port (default: 50050)
        \\--worker-id <ID>              Worker identifier (auto-generated if not set)
        \\-h, --help                    Show this help
        \\
    );

    var diag = clap.Diagnostic{};
    var res = clap.parse(clap.Help, params, .{
        .diagnostic = &diag,
        .allocator = allocator,
    }) catch |err| {
        diag.report();
        return err;
    };
    defer res.deinit();

    if (res.args.help != 0) {
        clap.help(std.io.getStdErr().writer(), params);
        std.process.exit(0);
    }

    const shard_path = res.args.@"shard-path" orelse {
        std.log.err("--shard-path is required", .{});
        std.process.exit(1);
    };

    return CliArgs{
        .shard_path = try allocator.dupe(u8, shard_path),
        .config_path = if (res.args.@"config-path") |p|
            try allocator.dupe(u8, p)
        else
            try std.fs.path.join(allocator, &.{ shard_path, "..", "config.json" }),
        .port = res.args.port orelse 50051,
        .coordinator_host = if (res.args.@"coordinator-host") |h|
            try allocator.dupe(u8, h)
        else
            "localhost",
        .coordinator_port = res.args.@"coordinator-port" orelse 50050,
        .worker_id = if (res.args.@"worker-id") |id| try allocator.dupe(u8, id) else null,
    };
}

/// Detect hardware platform
fn detectPlatform(allocator: std.mem.Allocator) !zml.Platform {
    std.log.info("Detecting hardware platform...", .{});

    // ZML auto-detects available accelerators
    const platforms = try zml.Platform.getAvailable(allocator);
    defer allocator.free(platforms);

    if (platforms.len == 0) {
        std.log.err("No accelerator platforms available", .{});
        return error.NoPlatformAvailable;
    }

    // Select the first available platform (usually the best one)
    const platform = platforms[0];

    const device_type = switch (platform.type) {
        .cuda => "NVIDIA CUDA",
        .rocm => "AMD ROCm",
        .metal => "Apple Metal",
        .cpu => "CPU",
        else => "Unknown",
    };

    std.log.info("Selected platform: {s}", .{device_type});
    if (platform.device_name) |name| {
        std.log.info("Device: {s}", .{name});
    }
    if (platform.vram_gb) |vram| {
        std.log.info("VRAM: {d:.1} GB", .{vram});
    }

    return platform;
}

/// Initialize the worker
fn initWorker(allocator: std.mem.Allocator, args: CliArgs) !WorkerState {
    std.log.info("Initializing worker...", .{});
    std.log.info("Shard path: {s}", .{args.shard_path});

    // Detect platform
    const platform = try detectPlatform(allocator);

    // Load configuration
    std.log.info("Loading model configuration...", .{});
    const config = try qwen.QwenConfig.fromJson(allocator, args.config_path);
    std.log.info("Model: Qwen2.5-{d}B ({d} layers, hidden_size={d})", .{
        config.num_hidden_layers * config.hidden_size / 1_000_000_000,
        config.num_hidden_layers,
        config.hidden_size,
    });

    // Load weights
    std.log.info("Loading weights from shard...", .{});
    const model = try qwen.loadWeights(allocator, args.shard_path, config);
    std.log.info("Loaded layers {d}-{d} (is_first={}, is_last={})", .{
        model.layer_start,
        model.layer_end - 1,
        model.is_first,
        model.is_last,
    });

    // Compile model for the platform
    std.log.info("Compiling model for {s}...", .{@tagName(platform.type)});

    // Define input shapes for compilation
    const batch_size = 1;
    const max_seq_len = 2048;

    const input_shape = if (model.is_first)
        zml.Shape.init(.{ batch_size, max_seq_len }, .i32)  // Token IDs
    else
        zml.Shape.init(.{ batch_size, max_seq_len, config.hidden_size }, .f16);  // Hidden states

    const positions_shape = zml.Shape.init(.{ batch_size, max_seq_len }, .i32);

    // Compile asynchronously
    var compilation = try asynk.Async(zml.compileModel, .{
        allocator,
        qwen.QwenModel.forward,
        model,
        .{ input_shape, positions_shape, null, null },
        platform,
    });

    const executable = try compilation.await();
    std.log.info("Compilation complete", .{});

    // Generate worker ID
    const worker_id = args.worker_id orelse blk: {
        var buf: [64]u8 = undefined;
        const id = try std.fmt.bufPrint(&buf, "worker-{d}-{d}", .{
            model.layer_start,
            model.layer_end - 1,
        });
        break :blk try allocator.dupe(u8, id);
    };

    return WorkerState{
        .allocator = allocator,
        .config = config,
        .model = model,
        .platform = platform,
        .executable = executable,
        .worker_id = worker_id,
        .is_ready = true,
    };
}

/// Process a forward pass request
fn processForward(
    state: *WorkerState,
    input_data: []const u8,
    positions_data: []const u8,
    kv_cache_data: ?[]const u8,
    attention_mask_data: ?[]const u8,
) !struct { output: []u8, kv_cache: ?[]u8, forward_time_ms: f64 } {
    const timer = std.time.Timer{};
    timer.reset();

    // Deserialize input tensor
    const input = try deserializeTensor(state.allocator, input_data);
    defer input.deinit();

    const positions = try deserializeTensor(state.allocator, positions_data);
    defer positions.deinit();

    // Transfer to device
    const input_buffer = try state.platform.toDevice(input);
    defer input_buffer.deinit();

    const positions_buffer = try state.platform.toDevice(positions);
    defer positions_buffer.deinit();

    // Execute forward pass
    const output_buffer = try state.executable.call(.{
        input_buffer,
        positions_buffer,
        null,  // kv_cache (TODO: implement)
        null,  // attention_mask (TODO: implement)
    });
    defer output_buffer.output.deinit();

    // Transfer output back to host
    const output_host = try output_buffer.output.toHost(state.allocator);

    const forward_time_ms = @as(f64, @floatFromInt(timer.read())) / 1_000_000.0;

    // Update statistics
    state.requests_processed += 1;
    state.total_forward_time_ms += forward_time_ms;

    // Serialize output
    const output_data = try serializeTensor(state.allocator, output_host);

    return .{
        .output = output_data,
        .kv_cache = null,  // TODO: implement
        .forward_time_ms = forward_time_ms,
    };
}

/// Serialize tensor to bytes for network transfer
fn serializeTensor(allocator: std.mem.Allocator, tensor: zml.HostBuffer) ![]u8 {
    // Simple serialization format:
    // - 4 bytes: number of dimensions
    // - N * 8 bytes: dimension sizes
    // - 4 bytes: dtype enum value
    // - remaining: raw data

    const shape = tensor.shape();
    const ndim = shape.rank();
    const dtype_val: u32 = @intFromEnum(shape.dtype);

    const header_size = 4 + ndim * 8 + 4;
    const data_size = tensor.sizeInBytes();
    const total_size = header_size + data_size;

    var buffer = try allocator.alloc(u8, total_size);
    var offset: usize = 0;

    // Write ndim
    std.mem.writeInt(u32, buffer[offset..][0..4], @intCast(ndim), .little);
    offset += 4;

    // Write dimensions
    for (0..ndim) |i| {
        std.mem.writeInt(u64, buffer[offset..][0..8], shape.dims[i], .little);
        offset += 8;
    }

    // Write dtype
    std.mem.writeInt(u32, buffer[offset..][0..4], dtype_val, .little);
    offset += 4;

    // Write data
    const data = tensor.data();
    @memcpy(buffer[offset..][0..data_size], data);

    return buffer;
}

/// Deserialize tensor from bytes
fn deserializeTensor(allocator: std.mem.Allocator, data: []const u8) !zml.HostBuffer {
    var offset: usize = 0;

    // Read ndim
    const ndim = std.mem.readInt(u32, data[offset..][0..4], .little);
    offset += 4;

    // Read dimensions
    var dims: [8]u64 = undefined;
    for (0..ndim) |i| {
        dims[i] = std.mem.readInt(u64, data[offset..][0..8], .little);
        offset += 8;
    }

    // Read dtype
    const dtype_val = std.mem.readInt(u32, data[offset..][0..4], .little);
    offset += 4;

    const dtype: zml.DataType = @enumFromInt(dtype_val);
    const shape = zml.Shape.init(dims[0..ndim], dtype);

    // Create buffer and copy data
    var buffer = try zml. buf.HostBuffer.alloc(allocator, shape);
    const tensor_data = buffer.data();
    @memcpy(tensor_data, data[offset..]);

    return buffer;
}

/// Simple TCP server for receiving requests (placeholder for gRPC)
fn runServer(allocator: std.mem.Allocator, state: *WorkerState, port: u16) !void {
    std.log.info("Starting worker server on port {d}...", .{port});

    const address = std.net.Address.initIp4(.{ 0, 0, 0, 0 }, port);
    var server = try address.listen(.{
        .kernel_backlog = 128,
        .reuse_address = true,
    });
    defer server.deinit();

    std.log.info("Worker {s} ready and listening", .{state.worker_id});

    // Accept connections
    while (true) {
        const conn = try server.accept();
        defer conn.stream.close();

        // Handle request in a separate thread (simplified)
        handleConnection(allocator, state, conn) catch |err| {
            std.log.err("Error handling connection: {}", .{err});
        };
    }
}

fn handleConnection(
    allocator: std.mem.Allocator,
    state: *WorkerState,
    conn: std.net.Server.Connection,
) !void {
    const reader = conn.stream.reader();
    const writer = conn.stream.writer();

    // Read message length
    const msg_len = try reader.readInt(u32, .little);
    if (msg_len > 100 * 1024 * 1024) {  // 100MB limit
        return error.MessageTooLarge;
    }

    // Read message
    const msg = try allocator.alloc(u8, msg_len);
    defer allocator.free(msg);
    try reader.readNoEof(msg);

    // Parse message type (first byte)
    const msg_type = msg[0];

    switch (msg_type) {
        0x01 => {  // Forward request
            // Parse input sizes
            var offset: usize = 1;
            const input_len = std.mem.readInt(u32, msg[offset..][0..4], .little);
            offset += 4;
            const positions_len = std.mem.readInt(u32, msg[offset..][0..4], .little);
            offset += 4;

            const input_data = msg[offset..][0..input_len];
            offset += input_len;
            const positions_data = msg[offset..][0..positions_len];

            // Process forward pass
            const result = try processForward(
                state,
                input_data,
                positions_data,
                null,
                null,
            );
            defer allocator.free(result.output);

            // Send response
            const response_len: u32 = @intCast(result.output.len + 8);  // output + timing
            try writer.writeInt(u32, response_len, .little);
            try writer.writeAll(result.output);
            try writer.writeInt(u64, @bitCast(result.forward_time_ms), .little);
        },
        0x02 => {  // Status request
            const status = WorkerStatus{
                .worker_id = state.worker_id,
                .is_ready = state.is_ready,
                .requests_processed = state.requests_processed,
                .avg_forward_time_ms = if (state.requests_processed > 0)
                    state.total_forward_time_ms / @as(f64, @floatFromInt(state.requests_processed))
                else
                    0,
            };

            // Serialize and send status
            var status_buf: [256]u8 = undefined;
            const status_len = try serializeStatus(&status_buf, status);
            try writer.writeInt(u32, @intCast(status_len), .little);
            try writer.writeAll(status_buf[0..status_len]);
        },
        else => {
            std.log.warn("Unknown message type: {d}", .{msg_type});
            return error.UnknownMessageType;
        },
    }
}

const WorkerStatus = struct {
    worker_id: []const u8,
    is_ready: bool,
    requests_processed: u64,
    avg_forward_time_ms: f64,
};

fn serializeStatus(buf: []u8, status: WorkerStatus) !usize {
    var offset: usize = 0;

    // Worker ID length + data
    const id_len: u32 = @intCast(status.worker_id.len);
    std.mem.writeInt(u32, buf[offset..][0..4], id_len, .little);
    offset += 4;
    @memcpy(buf[offset..][0..id_len], status.worker_id);
    offset += id_len;

    // is_ready
    buf[offset] = if (status.is_ready) 1 else 0;
    offset += 1;

    // requests_processed
    std.mem.writeInt(u64, buf[offset..][0..8], status.requests_processed, .little);
    offset += 8;

    // avg_forward_time_ms
    std.mem.writeInt(u64, buf[offset..][0..8], @bitCast(status.avg_forward_time_ms), .little);
    offset += 8;

    return offset;
}

/// Register with coordinator (placeholder)
fn registerWithCoordinator(
    allocator: std.mem.Allocator,
    state: *WorkerState,
    host: []const u8,
    port: u16,
    worker_port: u16,
) !void {
    std.log.info("Registering with coordinator at {s}:{d}...", .{ host, port });

    // TODO: Implement actual gRPC registration
    // For now, just log the intent

    const platform_name = switch (state.platform.type) {
        .cuda => "cuda",
        .rocm => "rocm",
        .metal => "metal",
        .cpu => "cpu",
        else => "unknown",
    };

    std.log.info("Registration info:", .{});
    std.log.info("  Worker ID: {s}", .{state.worker_id});
    std.log.info("  Platform: {s}", .{platform_name});
    std.log.info("  Layers: {d}-{d}", .{ state.model.layer_start, state.model.layer_end - 1 });
    std.log.info("  First: {}, Last: {}", .{ state.model.is_first, state.model.is_last });
    std.log.info("  Port: {d}", .{worker_port});

    _ = allocator;
    _ = host;
}

pub fn main() !void {
    // Initialize allocator
    var gpa = std.heap.GeneralPurposeAllocator(.{}){};
    defer _ = gpa.deinit();
    const allocator = gpa.allocator();

    // Parse arguments
    const args = try parseArgs(allocator);

    // Initialize worker
    var state = try initWorker(allocator, args);

    // Register with coordinator
    try registerWithCoordinator(
        allocator,
        &state,
        args.coordinator_host,
        args.coordinator_port,
        args.port,
    );

    // Run server
    try runServer(allocator, &state, args.port);
}
