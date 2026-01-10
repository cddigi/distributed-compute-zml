#!/usr/bin/env python3
"""
Distributed Inference Coordinator

Orchestrates LLM inference across multiple ZML workers running on
different devices with heterogeneous GPU architectures.

Usage:
    python coordinator/main.py --port 50050 --model-path ./models/qwen2.5-14b-instruct-sharded
"""

import argparse
import asyncio
import json
import logging
import signal
import sys
from pathlib import Path
from typing import Optional

from worker_manager import WorkerManager, WorkerInfo
from pipeline import Pipeline
from tokenizer import TokenizerWrapper

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


class Coordinator:
    """
    Main coordinator that manages workers and routes inference requests.
    """

    def __init__(
        self,
        model_path: str,
        port: int = 50050,
        max_batch_size: int = 1,
        max_seq_len: int = 2048,
    ):
        self.model_path = Path(model_path)
        self.port = port
        self.max_batch_size = max_batch_size
        self.max_seq_len = max_seq_len

        self.worker_manager = WorkerManager()
        self.pipeline: Optional[Pipeline] = None
        self.tokenizer: Optional[TokenizerWrapper] = None

        self._shutdown_event = asyncio.Event()
        self._server: Optional[asyncio.Server] = None

    async def initialize(self) -> None:
        """Initialize coordinator components."""
        logger.info(f"Initializing coordinator with model path: {self.model_path}")

        # Load model configuration
        config_path = self.model_path / "config.json"
        if not config_path.exists():
            raise FileNotFoundError(f"Model config not found: {config_path}")

        with open(config_path) as f:
            self.model_config = json.load(f)

        logger.info(f"Model: {self.model_config.get('architectures', ['Unknown'])[0]}")
        logger.info(f"Layers: {self.model_config.get('num_hidden_layers', 'Unknown')}")

        # Load shard manifest
        manifest_path = self.model_path / "shard_manifest.json"
        if manifest_path.exists():
            with open(manifest_path) as f:
                self.shard_manifest = json.load(f)
            logger.info(f"Expected workers: {self.shard_manifest['num_workers']}")
        else:
            self.shard_manifest = None
            logger.warning("No shard manifest found - will accept any workers")

        # Initialize tokenizer
        logger.info("Loading tokenizer...")
        self.tokenizer = TokenizerWrapper(str(self.model_path))
        logger.info(f"Tokenizer loaded (vocab size: {self.tokenizer.vocab_size})")

        # Initialize pipeline (will be fully configured when workers register)
        self.pipeline = Pipeline(
            model_config=self.model_config,
            max_batch_size=self.max_batch_size,
            max_seq_len=self.max_seq_len,
        )

    async def start(self) -> None:
        """Start the coordinator server."""
        await self.initialize()

        # Start TCP server for worker registration and client requests
        self._server = await asyncio.start_server(
            self._handle_connection,
            host="0.0.0.0",
            port=self.port,
            reuse_address=True,
        )

        logger.info(f"Coordinator listening on port {self.port}")

        # Start background tasks
        asyncio.create_task(self._health_check_loop())
        asyncio.create_task(self._status_loop())

        # Wait for shutdown
        async with self._server:
            await self._shutdown_event.wait()

    async def stop(self) -> None:
        """Stop the coordinator."""
        logger.info("Shutting down coordinator...")
        self._shutdown_event.set()

        if self._server:
            self._server.close()
            await self._server.wait_closed()

        # Disconnect all workers
        await self.worker_manager.disconnect_all()

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Handle incoming connections from workers or clients."""
        addr = writer.get_extra_info("peername")
        logger.debug(f"Connection from {addr}")

        try:
            # Read message length
            length_bytes = await reader.readexactly(4)
            msg_len = int.from_bytes(length_bytes, "little")

            if msg_len > 100 * 1024 * 1024:  # 100MB limit
                logger.warning(f"Message too large from {addr}: {msg_len}")
                return

            # Read message
            msg = await reader.readexactly(msg_len)
            msg_type = msg[0]

            if msg_type == 0x10:  # Worker registration
                await self._handle_worker_registration(msg[1:], writer)
            elif msg_type == 0x11:  # Worker heartbeat
                await self._handle_worker_heartbeat(msg[1:], writer)
            elif msg_type == 0x20:  # Inference request
                await self._handle_inference_request(msg[1:], writer)
            elif msg_type == 0x21:  # Status request
                await self._handle_status_request(writer)
            else:
                logger.warning(f"Unknown message type: {msg_type}")

        except asyncio.IncompleteReadError:
            logger.debug(f"Connection closed by {addr}")
        except Exception as e:
            logger.error(f"Error handling connection from {addr}: {e}")
        finally:
            writer.close()
            await writer.wait_closed()

    async def _handle_worker_registration(
        self,
        data: bytes,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Handle worker registration request."""
        try:
            # Parse worker info from JSON
            worker_data = json.loads(data.decode())
            worker = WorkerInfo(
                worker_id=worker_data["worker_id"],
                host=worker_data["host"],
                port=worker_data["port"],
                device_type=worker_data["device_type"],
                device_name=worker_data.get("device_name", "Unknown"),
                vram_gb=worker_data.get("vram_gb", 0),
                layer_start=worker_data["layer_start"],
                layer_end=worker_data["layer_end"],
                is_first=worker_data["is_first"],
                is_last=worker_data["is_last"],
            )

            # Register worker
            success = await self.worker_manager.register(worker)

            if success:
                logger.info(
                    f"Registered worker {worker.worker_id} "
                    f"({worker.device_type}, layers {worker.layer_start}-{worker.layer_end - 1})"
                )

                # Check if pipeline is ready
                if self.pipeline and self.worker_manager.is_pipeline_ready():
                    workers = self.worker_manager.get_pipeline_order()
                    self.pipeline.set_workers(workers)
                    logger.info(f"Pipeline ready with {len(workers)} workers")

            # Send response
            response = json.dumps({
                "success": success,
                "assigned_worker_id": worker.worker_id,
                "error_message": "" if success else "Registration failed",
            }).encode()

            writer.write(len(response).to_bytes(4, "little"))
            writer.write(response)
            await writer.drain()

        except Exception as e:
            logger.error(f"Error registering worker: {e}")
            response = json.dumps({
                "success": False,
                "error_message": str(e),
            }).encode()
            writer.write(len(response).to_bytes(4, "little"))
            writer.write(response)
            await writer.drain()

    async def _handle_worker_heartbeat(
        self,
        data: bytes,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Handle worker heartbeat."""
        try:
            heartbeat_data = json.loads(data.decode())
            worker_id = heartbeat_data["worker_id"]

            await self.worker_manager.heartbeat(
                worker_id,
                gpu_util=heartbeat_data.get("gpu_utilization", 0),
                mem_util=heartbeat_data.get("memory_utilization", 0),
            )

            response = json.dumps({
                "acknowledged": True,
                "should_shutdown": False,
            }).encode()

            writer.write(len(response).to_bytes(4, "little"))
            writer.write(response)
            await writer.drain()

        except Exception as e:
            logger.error(f"Error processing heartbeat: {e}")

    async def _handle_inference_request(
        self,
        data: bytes,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Handle inference request from client."""
        try:
            request = json.loads(data.decode())

            if not self.pipeline or not self.pipeline.is_ready():
                response = json.dumps({
                    "error": "Pipeline not ready - waiting for workers",
                }).encode()
                writer.write(len(response).to_bytes(4, "little"))
                writer.write(response)
                await writer.drain()
                return

            prompt = request["prompt"]
            max_tokens = request.get("max_tokens", 128)
            temperature = request.get("temperature", 0.7)
            stream = request.get("stream", False)

            logger.info(f"Inference request: {len(prompt)} chars, max_tokens={max_tokens}")

            # Tokenize input
            input_ids = self.tokenizer.encode(prompt)
            logger.debug(f"Tokenized to {len(input_ids)} tokens")

            # Generate tokens
            generated_ids = []
            async for token_id in self.pipeline.generate(
                input_ids=input_ids,
                max_new_tokens=max_tokens,
                temperature=temperature,
            ):
                generated_ids.append(token_id)

                if stream:
                    # Stream partial response
                    partial_text = self.tokenizer.decode(generated_ids)
                    response = json.dumps({
                        "text": partial_text,
                        "token_ids": generated_ids,
                        "finished": False,
                    }).encode()
                    writer.write(len(response).to_bytes(4, "little"))
                    writer.write(response)
                    await writer.drain()

            # Final response
            generated_text = self.tokenizer.decode(generated_ids)
            response = json.dumps({
                "text": generated_text,
                "token_ids": generated_ids,
                "finished": True,
                "prompt_tokens": len(input_ids),
                "completion_tokens": len(generated_ids),
            }).encode()
            writer.write(len(response).to_bytes(4, "little"))
            writer.write(response)
            await writer.drain()

            logger.info(f"Generated {len(generated_ids)} tokens")

        except Exception as e:
            logger.error(f"Error during inference: {e}")
            response = json.dumps({"error": str(e)}).encode()
            writer.write(len(response).to_bytes(4, "little"))
            writer.write(response)
            await writer.drain()

    async def _handle_status_request(self, writer: asyncio.StreamWriter) -> None:
        """Handle cluster status request."""
        workers = [
            {
                "worker_id": w.worker_id,
                "host": w.host,
                "port": w.port,
                "device_type": w.device_type,
                "device_name": w.device_name,
                "layer_start": w.layer_start,
                "layer_end": w.layer_end,
                "is_healthy": w.is_healthy,
            }
            for w in self.worker_manager.workers.values()
        ]

        status = {
            "workers": workers,
            "pipeline_ready": self.pipeline.is_ready() if self.pipeline else False,
            "model_config": {
                "hidden_size": self.model_config.get("hidden_size"),
                "num_layers": self.model_config.get("num_hidden_layers"),
                "vocab_size": self.model_config.get("vocab_size"),
            },
        }

        response = json.dumps(status).encode()
        writer.write(len(response).to_bytes(4, "little"))
        writer.write(response)
        await writer.drain()

    async def _health_check_loop(self) -> None:
        """Periodically check worker health."""
        while not self._shutdown_event.is_set():
            await asyncio.sleep(10)  # Check every 10 seconds

            unhealthy = await self.worker_manager.check_health()
            for worker_id in unhealthy:
                logger.warning(f"Worker {worker_id} is unhealthy")

    async def _status_loop(self) -> None:
        """Periodically log cluster status."""
        while not self._shutdown_event.is_set():
            await asyncio.sleep(60)  # Log every minute

            num_workers = len(self.worker_manager.workers)
            healthy = sum(1 for w in self.worker_manager.workers.values() if w.is_healthy)
            pipeline_ready = self.pipeline.is_ready() if self.pipeline else False

            logger.info(
                f"Cluster status: {healthy}/{num_workers} workers healthy, "
                f"pipeline_ready={pipeline_ready}"
            )


def main():
    parser = argparse.ArgumentParser(
        description="Distributed Inference Coordinator"
    )
    parser.add_argument(
        "--port",
        type=int,
        default=50050,
        help="Coordinator port (default: 50050)",
    )
    parser.add_argument(
        "--model-path",
        required=True,
        help="Path to sharded model directory",
    )
    parser.add_argument(
        "--max-batch-size",
        type=int,
        default=1,
        help="Maximum batch size (default: 1)",
    )
    parser.add_argument(
        "--max-seq-len",
        type=int,
        default=2048,
        help="Maximum sequence length (default: 2048)",
    )

    args = parser.parse_args()

    # Create coordinator
    coordinator = Coordinator(
        model_path=args.model_path,
        port=args.port,
        max_batch_size=args.max_batch_size,
        max_seq_len=args.max_seq_len,
    )

    # Handle signals
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    def signal_handler():
        logger.info("Received shutdown signal")
        asyncio.create_task(coordinator.stop())

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, signal_handler)

    try:
        loop.run_until_complete(coordinator.start())
    except KeyboardInterrupt:
        logger.info("Interrupted")
    finally:
        loop.run_until_complete(coordinator.stop())
        loop.close()


if __name__ == "__main__":
    main()
