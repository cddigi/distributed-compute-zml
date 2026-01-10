// Qwen2.5 Model Implementation for ZML
// Based on the Qwen architecture with RMSNorm, SwiGLU, and RoPE
//
// This implementation is designed for distributed inference where
// different workers handle different layer ranges.

const std = @import("std");
const zml = @import("zml");
const asynk = @import("async");

const Tensor = zml.Tensor;
const Shape = zml.Shape;
const Buffer = zml.Buffer;
const BufferStore = zml.BufferStore;

/// Qwen2.5 model configuration loaded from config.json
pub const QwenConfig = struct {
    hidden_size: u32 = 5120,
    intermediate_size: u32 = 13696,
    num_hidden_layers: u32 = 48,
    num_attention_heads: u32 = 40,
    num_key_value_heads: u32 = 8,
    vocab_size: u32 = 152064,
    max_position_embeddings: u32 = 32768,
    rms_norm_eps: f32 = 1e-6,
    rope_theta: f32 = 1000000.0,
    tie_word_embeddings: bool = true,
    head_dim: u32 = 128,

    /// Calculate number of key-value groups for GQA
    pub fn numKvGroups(self: QwenConfig) u32 {
        return self.num_attention_heads / self.num_key_value_heads;
    }

    /// Load configuration from JSON file
    pub fn fromJson(allocator: std.mem.Allocator, json_path: []const u8) !QwenConfig {
        const file = try std.fs.cwd().openFile(json_path, .{});
        defer file.close();

        const content = try file.readToEndAlloc(allocator, 1024 * 1024);
        defer allocator.free(content);

        var config = QwenConfig{};
        var parser = std.json.parseFromSlice(std.json.Value, allocator, content, .{}) catch return config;
        defer parser.deinit();

        const root = parser.value.object;

        if (root.get("hidden_size")) |v| config.hidden_size = @intCast(v.integer);
        if (root.get("intermediate_size")) |v| config.intermediate_size = @intCast(v.integer);
        if (root.get("num_hidden_layers")) |v| config.num_hidden_layers = @intCast(v.integer);
        if (root.get("num_attention_heads")) |v| config.num_attention_heads = @intCast(v.integer);
        if (root.get("num_key_value_heads")) |v| config.num_key_value_heads = @intCast(v.integer);
        if (root.get("vocab_size")) |v| config.vocab_size = @intCast(v.integer);
        if (root.get("max_position_embeddings")) |v| config.max_position_embeddings = @intCast(v.integer);
        if (root.get("rms_norm_eps")) |v| config.rms_norm_eps = @floatCast(v.float);
        if (root.get("rope_theta")) |v| config.rope_theta = @floatCast(v.float);

        return config;
    }
};

/// RMS Layer Normalization
pub const RmsNorm = struct {
    weight: Tensor,
    eps: f32,

    pub fn forward(self: RmsNorm, x: Tensor) Tensor {
        // Compute RMS: sqrt(mean(x^2) + eps)
        const x_squared = x.mul(x);
        const mean_squared = x_squared.mean(.{ .dims = &.{-1}, .keep_dims = true });
        const rms = mean_squared.add(zml.constant(self.eps)).sqrt();

        // Normalize and scale
        const normalized = x.div(rms);
        return normalized.mul(self.weight);
    }
};

/// Rotary Position Embedding (RoPE)
pub const RotaryEmbedding = struct {
    config: QwenConfig,

    /// Apply rotary embeddings to query and key tensors
    pub fn apply(self: RotaryEmbedding, q: Tensor, k: Tensor, positions: Tensor) struct { q: Tensor, k: Tensor } {
        const head_dim = self.config.head_dim;
        const theta = self.config.rope_theta;

        // Split into rotation pairs
        const q_rot = q.reshape(.{ .batch, .seq, .heads, .{ head_dim / 2, 2 } });
        const k_rot = k.reshape(.{ .batch, .seq, .heads, .{ head_dim / 2, 2 } });

        // Compute rotation angles
        const freqs = computeFreqs(positions, head_dim, theta);
        const cos = freqs.cos();
        const sin = freqs.sin();

        // Apply rotation
        const q_rotated = applyRotation(q_rot, cos, sin);
        const k_rotated = applyRotation(k_rot, cos, sin);

        return .{
            .q = q_rotated.reshape(.{ .batch, .seq, .heads, head_dim }),
            .k = k_rotated.reshape(.{ .batch, .seq, .heads, head_dim }),
        };
    }

    fn computeFreqs(positions: Tensor, head_dim: u32, theta: f32) Tensor {
        // freq_i = 1 / (theta ^ (2i / head_dim))
        var freqs: [128]f32 = undefined;
        for (0..head_dim / 2) |i| {
            const exp = @as(f32, @floatFromInt(2 * i)) / @as(f32, @floatFromInt(head_dim));
            freqs[i] = 1.0 / std.math.pow(f32, theta, exp);
        }

        const freq_tensor = zml.constant(&freqs);
        return positions.outer(freq_tensor);
    }

    fn applyRotation(x: Tensor, cos: Tensor, sin: Tensor) Tensor {
        // Split into real and imaginary parts
        const x0 = x.slice(.{ .dim = -1, .start = 0, .end = 1 });
        const x1 = x.slice(.{ .dim = -1, .start = 1, .end = 2 });

        // Rotate: (x0 * cos - x1 * sin, x0 * sin + x1 * cos)
        const rot0 = x0.mul(cos).sub(x1.mul(sin));
        const rot1 = x0.mul(sin).add(x1.mul(cos));

        return zml.concat(.{ rot0, rot1 }, -1);
    }
};

/// Self-Attention with Grouped Query Attention (GQA)
pub const SelfAttention = struct {
    q_proj: Tensor,
    k_proj: Tensor,
    v_proj: Tensor,
    o_proj: Tensor,
    config: QwenConfig,
    rope: RotaryEmbedding,

    pub fn forward(
        self: SelfAttention,
        hidden_states: Tensor,
        positions: Tensor,
        kv_cache: ?*KVCache,
        attention_mask: ?Tensor,
    ) struct { output: Tensor, kv_cache: ?KVCache } {
        const batch_size = hidden_states.shape().dims[0];
        const seq_len = hidden_states.shape().dims[1];
        const num_heads = self.config.num_attention_heads;
        const num_kv_heads = self.config.num_key_value_heads;
        const head_dim = self.config.head_dim;

        // Project to Q, K, V
        var q = hidden_states.matmul(self.q_proj);
        var k = hidden_states.matmul(self.k_proj);
        var v = hidden_states.matmul(self.v_proj);

        // Reshape for multi-head attention
        q = q.reshape(.{ batch_size, seq_len, num_heads, head_dim });
        k = k.reshape(.{ batch_size, seq_len, num_kv_heads, head_dim });
        v = v.reshape(.{ batch_size, seq_len, num_kv_heads, head_dim });

        // Apply rotary embeddings
        const rotated = self.rope.apply(q, k, positions);
        q = rotated.q;
        k = rotated.k;

        // Update KV cache if provided
        if (kv_cache) |cache| {
            k = zml.concat(.{ cache.k, k }, 1);  // Concatenate along sequence dim
            v = zml.concat(.{ cache.v, v }, 1);
            cache.k = k;
            cache.v = v;
        }

        // Expand KV for GQA
        const kv_groups = self.config.numKvGroups();
        if (kv_groups > 1) {
            k = k.repeat(.{ .dim = 2, .times = kv_groups });
            v = v.repeat(.{ .dim = 2, .times = kv_groups });
        }

        // Transpose for attention: (batch, heads, seq, head_dim)
        q = q.transpose(1, 2);
        k = k.transpose(1, 2);
        v = v.transpose(1, 2);

        // Scaled dot-product attention
        const scale = 1.0 / std.math.sqrt(@as(f32, @floatFromInt(head_dim)));
        var attn_weights = q.matmul(k.transpose(-2, -1)).mul(zml.constant(scale));

        // Apply attention mask (causal mask)
        if (attention_mask) |mask| {
            attn_weights = attn_weights.add(mask);
        }

        // Softmax
        attn_weights = attn_weights.softmax(-1);

        // Apply attention to values
        var attn_output = attn_weights.matmul(v);

        // Transpose back and reshape
        attn_output = attn_output.transpose(1, 2);
        attn_output = attn_output.reshape(.{ batch_size, seq_len, num_heads * head_dim });

        // Output projection
        const output = attn_output.matmul(self.o_proj);

        const new_cache = if (kv_cache != null) KVCache{ .k = k, .v = v } else null;
        return .{ .output = output, .kv_cache = new_cache };
    }
};

/// MLP with SwiGLU activation
pub const MLP = struct {
    gate_proj: Tensor,
    up_proj: Tensor,
    down_proj: Tensor,

    pub fn forward(self: MLP, x: Tensor) Tensor {
        // SwiGLU: down(silu(gate(x)) * up(x))
        const gate = x.matmul(self.gate_proj).silu();
        const up = x.matmul(self.up_proj);
        const gated = gate.mul(up);
        return gated.matmul(self.down_proj);
    }
};

/// Single Transformer Layer
pub const TransformerLayer = struct {
    input_layernorm: RmsNorm,
    self_attn: SelfAttention,
    post_attention_layernorm: RmsNorm,
    mlp: MLP,

    pub fn forward(
        self: TransformerLayer,
        hidden_states: Tensor,
        positions: Tensor,
        kv_cache: ?*KVCache,
        attention_mask: ?Tensor,
    ) struct { output: Tensor, kv_cache: ?KVCache } {
        // Self-attention with residual
        const normed = self.input_layernorm.forward(hidden_states);
        const attn_result = self.self_attn.forward(normed, positions, kv_cache, attention_mask);
        var output = hidden_states.add(attn_result.output);

        // MLP with residual
        const normed2 = self.post_attention_layernorm.forward(output);
        const mlp_output = self.mlp.forward(normed2);
        output = output.add(mlp_output);

        return .{ .output = output, .kv_cache = attn_result.kv_cache };
    }
};

/// KV Cache for incremental generation
pub const KVCache = struct {
    k: Tensor,
    v: Tensor,
};

/// Full Qwen model or a subset of layers for distributed inference
pub const QwenModel = struct {
    config: QwenConfig,

    // Optional components (only present on certain workers)
    embed_tokens: ?Tensor = null,
    layers: []TransformerLayer,
    norm: ?RmsNorm = null,
    lm_head: ?Tensor = null,

    // Layer range for this worker
    layer_start: u32,
    layer_end: u32,
    is_first: bool,
    is_last: bool,

    /// Forward pass through assigned layers
    pub fn forward(
        self: QwenModel,
        input: Tensor,  // Either token IDs (if is_first) or hidden states
        positions: Tensor,
        kv_caches: ?[]KVCache,
        attention_mask: ?Tensor,
    ) struct { output: Tensor, kv_caches: ?[]KVCache } {
        var hidden_states = input;

        // Embedding layer (only on first worker)
        if (self.is_first) {
            if (self.embed_tokens) |embed| {
                hidden_states = embed.gather(input, 0);  // Token embedding lookup
            }
        }

        // Process assigned layers
        var new_caches: []KVCache = if (kv_caches != null)
            std.heap.page_allocator.alloc(KVCache, self.layer_end - self.layer_start) catch unreachable
        else
            undefined;

        for (self.layers, 0..) |layer, i| {
            const cache = if (kv_caches) |caches| &caches[i] else null;
            const result = layer.forward(hidden_states, positions, cache, attention_mask);
            hidden_states = result.output;
            if (kv_caches != null) {
                new_caches[i] = result.kv_cache.?;
            }
        }

        // Final normalization and LM head (only on last worker)
        if (self.is_last) {
            if (self.norm) |norm| {
                hidden_states = norm.forward(hidden_states);
            }
            if (self.lm_head) |lm_head| {
                hidden_states = hidden_states.matmul(lm_head);  // Logits
            }
        }

        return .{
            .output = hidden_states,
            .kv_caches = if (kv_caches != null) new_caches else null,
        };
    }
};

/// Load model weights from sharded safetensors files
pub fn loadWeights(
    allocator: std.mem.Allocator,
    shard_path: []const u8,
    config: QwenConfig,
) !QwenModel {
    // Load shard configuration
    const config_path = try std.fs.path.join(allocator, &.{ shard_path, "shard_config.json" });
    defer allocator.free(config_path);

    const config_file = try std.fs.cwd().openFile(config_path, .{});
    defer config_file.close();

    const config_content = try config_file.readToEndAlloc(allocator, 1024 * 1024);
    defer allocator.free(config_content);

    var shard_config = std.json.parseFromSlice(std.json.Value, allocator, config_content, .{}) catch {
        return error.InvalidShardConfig;
    };
    defer shard_config.deinit();

    const root = shard_config.value.object;
    const layer_start: u32 = @intCast(root.get("layer_start").?.integer);
    const layer_end: u32 = @intCast(root.get("layer_end").?.integer);
    const is_first = root.get("is_first").?.bool;
    const is_last = root.get("is_last").?.bool;

    // Load weights from safetensors
    const weights_path = try std.fs.path.join(allocator, &.{ shard_path, "weights.safetensors" });
    defer allocator.free(weights_path);

    var store = try BufferStore.load(allocator, weights_path);
    defer store.deinit();

    // Build model structure
    var model = QwenModel{
        .config = config,
        .layers = undefined,
        .layer_start = layer_start,
        .layer_end = layer_end,
        .is_first = is_first,
        .is_last = is_last,
    };

    // Load embedding if first worker
    if (is_first) {
        model.embed_tokens = store.get("model.embed_tokens.weight");
    }

    // Load layers
    const num_layers = layer_end - layer_start;
    model.layers = try allocator.alloc(TransformerLayer, num_layers);

    for (layer_start..layer_end, 0..) |layer_idx, i| {
        const prefix = try std.fmt.allocPrint(allocator, "model.layers.{d}.", .{layer_idx});
        defer allocator.free(prefix);

        model.layers[i] = TransformerLayer{
            .input_layernorm = RmsNorm{
                .weight = store.get(try std.fmt.allocPrint(allocator, "{s}input_layernorm.weight", .{prefix})) orelse unreachable,
                .eps = config.rms_norm_eps,
            },
            .self_attn = SelfAttention{
                .q_proj = store.get(try std.fmt.allocPrint(allocator, "{s}self_attn.q_proj.weight", .{prefix})) orelse unreachable,
                .k_proj = store.get(try std.fmt.allocPrint(allocator, "{s}self_attn.k_proj.weight", .{prefix})) orelse unreachable,
                .v_proj = store.get(try std.fmt.allocPrint(allocator, "{s}self_attn.v_proj.weight", .{prefix})) orelse unreachable,
                .o_proj = store.get(try std.fmt.allocPrint(allocator, "{s}self_attn.o_proj.weight", .{prefix})) orelse unreachable,
                .config = config,
                .rope = RotaryEmbedding{ .config = config },
            },
            .post_attention_layernorm = RmsNorm{
                .weight = store.get(try std.fmt.allocPrint(allocator, "{s}post_attention_layernorm.weight", .{prefix})) orelse unreachable,
                .eps = config.rms_norm_eps,
            },
            .mlp = MLP{
                .gate_proj = store.get(try std.fmt.allocPrint(allocator, "{s}mlp.gate_proj.weight", .{prefix})) orelse unreachable,
                .up_proj = store.get(try std.fmt.allocPrint(allocator, "{s}mlp.up_proj.weight", .{prefix})) orelse unreachable,
                .down_proj = store.get(try std.fmt.allocPrint(allocator, "{s}mlp.down_proj.weight", .{prefix})) orelse unreachable,
            },
        };
    }

    // Load final norm and lm_head if last worker
    if (is_last) {
        model.norm = RmsNorm{
            .weight = store.get("model.norm.weight") orelse unreachable,
            .eps = config.rms_norm_eps,
        };
        model.lm_head = store.get("lm_head.weight");
    }

    return model;
}
