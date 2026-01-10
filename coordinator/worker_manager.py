"""
Worker Manager - Handles registration, health checks, and routing for distributed workers.
"""

import asyncio
import logging
import struct
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass
class WorkerInfo:
    """Information about a registered worker."""
    worker_id: str
    host: str
    port: int
    device_type: str  # cuda, rocm, metal, cpu
    device_name: str
    vram_gb: float
    layer_start: int
    layer_end: int
    is_first: bool
    is_last: bool

    # Runtime state
    is_healthy: bool = True
    last_heartbeat: float = field(default_factory=time.time)
    gpu_utilization: float = 0.0
    memory_utilization: float = 0.0
    requests_processed: int = 0

    # Connection for sending requests
    _reader: Optional[asyncio.StreamReader] = field(default=None, repr=False)
    _writer: Optional[asyncio.StreamWriter] = field(default=None, repr=False)


class WorkerManager:
    """
    Manages worker registration, health checks, and routing.
    """

    def __init__(self, heartbeat_timeout: float = 30.0):
        self.workers: Dict[str, WorkerInfo] = {}
        self.heartbeat_timeout = heartbeat_timeout
        self._lock = asyncio.Lock()

    async def register(self, worker: WorkerInfo) -> bool:
        """
        Register a new worker.

        Args:
            worker: Worker information

        Returns:
            True if registration successful
        """
        async with self._lock:
            # Check for duplicate registration
            if worker.worker_id in self.workers:
                existing = self.workers[worker.worker_id]
                # Allow re-registration from same host/port (reconnect)
                if existing.host == worker.host and existing.port == worker.port:
                    logger.info(f"Worker {worker.worker_id} reconnected")
                    self.workers[worker.worker_id] = worker
                    return True
                else:
                    logger.warning(
                        f"Worker ID {worker.worker_id} already registered "
                        f"from different address"
                    )
                    return False

            # Check for layer overlap
            for existing in self.workers.values():
                if (worker.layer_start < existing.layer_end and
                    worker.layer_end > existing.layer_start):
                    logger.warning(
                        f"Layer overlap: {worker.worker_id} "
                        f"({worker.layer_start}-{worker.layer_end}) "
                        f"overlaps with {existing.worker_id} "
                        f"({existing.layer_start}-{existing.layer_end})"
                    )
                    # Allow overlap but warn - might be intentional for redundancy
                    break

            # Connect to worker
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(worker.host, worker.port),
                    timeout=5.0,
                )
                worker._reader = reader
                worker._writer = writer
            except Exception as e:
                logger.error(f"Failed to connect to worker {worker.worker_id}: {e}")
                return False

            self.workers[worker.worker_id] = worker
            worker.last_heartbeat = time.time()

            logger.info(
                f"Registered worker {worker.worker_id}: "
                f"{worker.device_type} @ {worker.host}:{worker.port}, "
                f"layers {worker.layer_start}-{worker.layer_end - 1}"
            )

            return True

    async def heartbeat(
        self,
        worker_id: str,
        gpu_util: float = 0.0,
        mem_util: float = 0.0,
    ) -> bool:
        """
        Process worker heartbeat.

        Args:
            worker_id: Worker identifier
            gpu_util: GPU utilization (0-1)
            mem_util: Memory utilization (0-1)

        Returns:
            True if worker exists and heartbeat processed
        """
        if worker_id not in self.workers:
            return False

        worker = self.workers[worker_id]
        worker.last_heartbeat = time.time()
        worker.gpu_utilization = gpu_util
        worker.memory_utilization = mem_util
        worker.is_healthy = True

        return True

    async def check_health(self) -> List[str]:
        """
        Check health of all workers.

        Returns:
            List of unhealthy worker IDs
        """
        unhealthy = []
        current_time = time.time()

        for worker_id, worker in self.workers.items():
            if current_time - worker.last_heartbeat > self.heartbeat_timeout:
                if worker.is_healthy:
                    worker.is_healthy = False
                    logger.warning(
                        f"Worker {worker_id} marked unhealthy "
                        f"(no heartbeat for {self.heartbeat_timeout}s)"
                    )
                unhealthy.append(worker_id)

        return unhealthy

    async def disconnect_all(self) -> None:
        """Disconnect all workers."""
        for worker in self.workers.values():
            if worker._writer:
                try:
                    worker._writer.close()
                    await worker._writer.wait_closed()
                except Exception:
                    pass

        self.workers.clear()

    def is_pipeline_ready(self) -> bool:
        """
        Check if we have a complete pipeline of workers.

        Returns:
            True if pipeline covers all layers from embedding to lm_head
        """
        if not self.workers:
            return False

        # Check for first and last workers
        has_first = any(w.is_first for w in self.workers.values() if w.is_healthy)
        has_last = any(w.is_last for w in self.workers.values() if w.is_healthy)

        if not (has_first and has_last):
            return False

        # Check for complete layer coverage
        covered_layers = set()
        for worker in self.workers.values():
            if worker.is_healthy:
                for layer in range(worker.layer_start, worker.layer_end):
                    covered_layers.add(layer)

        # Find expected layer range
        min_layer = min(w.layer_start for w in self.workers.values())
        max_layer = max(w.layer_end for w in self.workers.values())
        expected_layers = set(range(min_layer, max_layer))

        return covered_layers == expected_layers

    def get_pipeline_order(self) -> List[WorkerInfo]:
        """
        Get workers in pipeline order (by layer_start).

        Returns:
            Workers sorted by layer_start
        """
        return sorted(
            [w for w in self.workers.values() if w.is_healthy],
            key=lambda w: w.layer_start,
        )

    async def send_to_worker(
        self,
        worker: WorkerInfo,
        msg_type: int,
        data: bytes,
    ) -> bytes:
        """
        Send request to worker and get response.

        Args:
            worker: Target worker
            msg_type: Message type byte
            data: Message payload

        Returns:
            Response data

        Raises:
            ConnectionError: If communication fails
        """
        if not worker._writer or not worker._reader:
            raise ConnectionError(f"No connection to worker {worker.worker_id}")

        # Build message: length (4 bytes) + type (1 byte) + data
        msg = bytes([msg_type]) + data
        length = len(msg)

        try:
            # Send request
            worker._writer.write(struct.pack("<I", length))
            worker._writer.write(msg)
            await worker._writer.drain()

            # Read response
            length_bytes = await asyncio.wait_for(
                worker._reader.readexactly(4),
                timeout=60.0,  # 1 minute timeout for forward pass
            )
            response_len = struct.unpack("<I", length_bytes)[0]

            response = await asyncio.wait_for(
                worker._reader.readexactly(response_len),
                timeout=60.0,
            )

            worker.requests_processed += 1
            return response

        except asyncio.TimeoutError:
            worker.is_healthy = False
            raise ConnectionError(f"Timeout communicating with {worker.worker_id}")
        except Exception as e:
            worker.is_healthy = False
            raise ConnectionError(f"Error communicating with {worker.worker_id}: {e}")
