"""
Pipeline - Orchestrates distributed inference through worker pipeline.
"""

import asyncio
import logging
import struct
import numpy as np
from typing import AsyncIterator, Dict, List, Optional

from worker_manager import WorkerInfo, WorkerManager

logger = logging.getLogger(__name__)


class Pipeline:
    """
    Manages the inference pipeline across distributed workers.

    Implements pipeline parallelism where each worker handles a subset
    of model layers and passes activations to the next worker.
    """

    def __init__(
        self,
        model_config: Dict,
        max_batch_size: int = 1,
        max_seq_len: int = 2048,
    ):
        self.model_config = model_config
        self.max_batch_size = max_batch_size
        self.max_seq_len = max_seq_len

        self.hidden_size = model_config.get("hidden_size", 5120)
        self.vocab_size = model_config.get("vocab_size", 152064)
        self.num_layers = model_config.get("num_hidden_layers", 48)

        self.workers: List[WorkerInfo] = []
        self._ready = False

    def set_workers(self, workers: List[WorkerInfo]) -> None:
        """
        Set the pipeline workers.

        Args:
            workers: Workers in pipeline order
        """
        self.workers = workers
        self._ready = len(workers) > 0 and workers[0].is_first and workers[-1].is_last

        if self._ready:
            logger.info(f"Pipeline configured with {len(workers)} workers:")
            for i, w in enumerate(workers):
                logger.info(
                    f"  {i}: {w.worker_id} ({w.device_type}) "
                    f"layers {w.layer_start}-{w.layer_end - 1}"
                )

    def is_ready(self) -> bool:
        """Check if pipeline is ready for inference."""
        return self._ready and all(w.is_healthy for w in self.workers)

    async def generate(
        self,
        input_ids: List[int],
        max_new_tokens: int = 128,
        temperature: float = 0.7,
        top_p: float = 0.9,
        top_k: int = 50,
    ) -> AsyncIterator[int]:
        """
        Generate tokens using the distributed pipeline.

        Args:
            input_ids: Input token IDs
            max_new_tokens: Maximum tokens to generate
            temperature: Sampling temperature
            top_p: Nucleus sampling probability
            top_k: Top-k sampling

        Yields:
            Generated token IDs
        """
        if not self.is_ready():
            raise RuntimeError("Pipeline not ready")

        # Convert input IDs to numpy array
        current_ids = np.array(input_ids, dtype=np.int32)
        seq_len = len(input_ids)

        # KV cache (stored per-worker)
        kv_caches: Dict[str, bytes] = {}

        logger.debug(f"Starting generation with {seq_len} prompt tokens")

        # Prefill phase - process entire prompt
        positions = np.arange(seq_len, dtype=np.int32)
        hidden_states = await self._forward_pass(
            input_tensor=current_ids,
            positions=positions,
            kv_caches=kv_caches,
            is_prefill=True,
        )

        # Get logits from last hidden state
        logits = hidden_states[-1]  # Shape: [vocab_size]

        # Sample first token
        next_token = self._sample_token(logits, temperature, top_p, top_k)
        yield next_token

        # Decode phase - generate one token at a time
        for i in range(max_new_tokens - 1):
            # Prepare single-token input
            token_input = np.array([next_token], dtype=np.int32)
            positions = np.array([seq_len + i], dtype=np.int32)

            # Forward pass for single token
            hidden_states = await self._forward_pass(
                input_tensor=token_input,
                positions=positions,
                kv_caches=kv_caches,
                is_prefill=False,
            )

            # Get logits
            logits = hidden_states[-1]

            # Sample next token
            next_token = self._sample_token(logits, temperature, top_p, top_k)

            # Check for EOS
            if next_token == self._get_eos_token():
                break

            yield next_token

    async def _forward_pass(
        self,
        input_tensor: np.ndarray,
        positions: np.ndarray,
        kv_caches: Dict[str, bytes],
        is_prefill: bool,
    ) -> np.ndarray:
        """
        Run forward pass through all pipeline workers.

        Args:
            input_tensor: Input token IDs or hidden states
            positions: Position IDs
            kv_caches: KV cache per worker
            is_prefill: Whether this is prefill or decode phase

        Returns:
            Final output (logits or hidden states)
        """
        current_tensor = input_tensor

        for worker in self.workers:
            # Serialize tensors
            input_data = self._serialize_tensor(current_tensor)
            positions_data = self._serialize_tensor(positions)
            kv_cache_data = kv_caches.get(worker.worker_id, b"")

            # Build forward request
            request = self._build_forward_request(
                input_data=input_data,
                positions_data=positions_data,
                kv_cache_data=kv_cache_data,
                is_prefill=is_prefill,
            )

            # Send to worker
            response = await self._send_to_worker(worker, 0x01, request)

            # Parse response
            output_data, new_kv_cache, forward_time = self._parse_forward_response(response)
            current_tensor = self._deserialize_tensor(output_data)

            # Update KV cache
            if new_kv_cache:
                kv_caches[worker.worker_id] = new_kv_cache

            logger.debug(
                f"Worker {worker.worker_id}: "
                f"forward_time={forward_time:.2f}ms"
            )

        return current_tensor

    def _serialize_tensor(self, tensor: np.ndarray) -> bytes:
        """
        Serialize numpy array to bytes.

        Format:
        - 4 bytes: number of dimensions
        - N * 8 bytes: dimension sizes
        - 4 bytes: dtype enum
        - remaining: raw data
        """
        ndim = tensor.ndim
        shape = tensor.shape
        dtype_map = {
            np.dtype("int32"): 0,
            np.dtype("int64"): 1,
            np.dtype("float16"): 2,
            np.dtype("float32"): 3,
            np.dtype("bfloat16"): 4,
        }
        dtype_val = dtype_map.get(tensor.dtype, 3)  # Default to float32

        header = struct.pack("<I", ndim)
        for dim in shape:
            header += struct.pack("<Q", dim)
        header += struct.pack("<I", dtype_val)

        return header + tensor.tobytes()

    def _deserialize_tensor(self, data: bytes) -> np.ndarray:
        """Deserialize bytes to numpy array."""
        offset = 0

        ndim = struct.unpack_from("<I", data, offset)[0]
        offset += 4

        shape = []
        for _ in range(ndim):
            dim = struct.unpack_from("<Q", data, offset)[0]
            shape.append(dim)
            offset += 8

        dtype_val = struct.unpack_from("<I", data, offset)[0]
        offset += 4

        dtype_map = {
            0: np.int32,
            1: np.int64,
            2: np.float16,
            3: np.float32,
            4: np.float16,  # bfloat16 -> float16 for numpy
        }
        dtype = dtype_map.get(dtype_val, np.float32)

        return np.frombuffer(data[offset:], dtype=dtype).reshape(shape)

    def _build_forward_request(
        self,
        input_data: bytes,
        positions_data: bytes,
        kv_cache_data: bytes,
        is_prefill: bool,
    ) -> bytes:
        """Build forward request message."""
        # Format: input_len (4) + positions_len (4) + kv_len (4) + is_prefill (1) + data
        header = struct.pack(
            "<IIIB",
            len(input_data),
            len(positions_data),
            len(kv_cache_data),
            1 if is_prefill else 0,
        )
        return header + input_data + positions_data + kv_cache_data

    def _parse_forward_response(self, data: bytes) -> tuple[bytes, bytes, float]:
        """Parse forward response message."""
        offset = 0

        output_len = struct.unpack_from("<I", data, offset)[0]
        offset += 4

        kv_len = struct.unpack_from("<I", data, offset)[0]
        offset += 4

        forward_time = struct.unpack_from("<d", data, offset)[0]
        offset += 8

        output_data = data[offset:offset + output_len]
        offset += output_len

        kv_cache_data = data[offset:offset + kv_len] if kv_len > 0 else b""

        return output_data, kv_cache_data, forward_time

    async def _send_to_worker(
        self,
        worker: WorkerInfo,
        msg_type: int,
        data: bytes,
    ) -> bytes:
        """Send request to worker and get response."""
        if not worker._writer or not worker._reader:
            raise ConnectionError(f"No connection to worker {worker.worker_id}")

        msg = bytes([msg_type]) + data
        length = len(msg)

        try:
            worker._writer.write(struct.pack("<I", length))
            worker._writer.write(msg)
            await worker._writer.drain()

            length_bytes = await asyncio.wait_for(
                worker._reader.readexactly(4),
                timeout=300.0,  # 5 minute timeout for long sequences
            )
            response_len = struct.unpack("<I", length_bytes)[0]

            response = await asyncio.wait_for(
                worker._reader.readexactly(response_len),
                timeout=300.0,
            )

            return response

        except Exception as e:
            worker.is_healthy = False
            raise ConnectionError(f"Error communicating with {worker.worker_id}: {e}")

    def _sample_token(
        self,
        logits: np.ndarray,
        temperature: float,
        top_p: float,
        top_k: int,
    ) -> int:
        """
        Sample next token from logits using temperature, top-p, and top-k.

        Args:
            logits: Vocabulary logits
            temperature: Sampling temperature
            top_p: Nucleus sampling probability
            top_k: Top-k sampling

        Returns:
            Sampled token ID
        """
        # Apply temperature
        if temperature > 0:
            logits = logits / temperature
        else:
            # Greedy sampling
            return int(np.argmax(logits))

        # Apply softmax
        logits = logits - np.max(logits)  # Numerical stability
        probs = np.exp(logits) / np.sum(np.exp(logits))

        # Top-k filtering
        if top_k > 0:
            top_k_indices = np.argsort(probs)[-top_k:]
            mask = np.zeros_like(probs)
            mask[top_k_indices] = 1
            probs = probs * mask
            probs = probs / np.sum(probs)

        # Top-p (nucleus) filtering
        if top_p < 1.0:
            sorted_indices = np.argsort(probs)[::-1]
            sorted_probs = probs[sorted_indices]
            cumsum = np.cumsum(sorted_probs)
            mask = cumsum <= top_p
            mask[np.sum(mask)] = True  # Include first token exceeding threshold
            filtered_indices = sorted_indices[mask]
            probs = np.zeros_like(probs)
            probs[filtered_indices] = sorted_probs[mask]
            probs = probs / np.sum(probs)

        # Sample
        return int(np.random.choice(len(probs), p=probs))

    def _get_eos_token(self) -> int:
        """Get EOS token ID from config."""
        return self.model_config.get("eos_token_id", 151643)  # Qwen default
