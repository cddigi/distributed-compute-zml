#!/usr/bin/env python3
"""
Test client for distributed inference.

Usage:
    python scripts/test_inference.py --prompt "Hello, how are you?"
    python scripts/test_inference.py --interactive
"""

import argparse
import asyncio
import json
import socket
import struct
import sys
import time
from typing import Optional


class InferenceClient:
    """Client for sending inference requests to the coordinator."""

    def __init__(self, host: str = "localhost", port: int = 50050):
        self.host = host
        self.port = port
        self._socket: Optional[socket.socket] = None

    def connect(self) -> None:
        """Connect to coordinator."""
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.connect((self.host, self.port))
        self._socket.settimeout(300)  # 5 minute timeout

    def close(self) -> None:
        """Close connection."""
        if self._socket:
            self._socket.close()
            self._socket = None

    def get_status(self) -> dict:
        """Get cluster status."""
        msg = bytes([0x21])  # Status request
        self._send_message(msg)
        return json.loads(self._receive_message().decode())

    def infer(
        self,
        prompt: str,
        max_tokens: int = 128,
        temperature: float = 0.7,
        stream: bool = False,
    ) -> str:
        """
        Send inference request.

        Args:
            prompt: Input prompt
            max_tokens: Maximum tokens to generate
            temperature: Sampling temperature
            stream: Whether to stream responses

        Returns:
            Generated text
        """
        request = json.dumps({
            "prompt": prompt,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": stream,
        }).encode()

        msg = bytes([0x20]) + request  # Inference request
        self._send_message(msg)

        if stream:
            # Stream responses
            full_text = ""
            while True:
                response = json.loads(self._receive_message().decode())
                if "error" in response:
                    raise RuntimeError(response["error"])
                full_text = response.get("text", "")
                print(full_text, end="\r")
                if response.get("finished", False):
                    break
            print()  # New line after streaming
            return full_text
        else:
            response = json.loads(self._receive_message().decode())
            if "error" in response:
                raise RuntimeError(response["error"])
            return response.get("text", "")

    def _send_message(self, data: bytes) -> None:
        """Send length-prefixed message."""
        length = struct.pack("<I", len(data))
        self._socket.sendall(length + data)

    def _receive_message(self) -> bytes:
        """Receive length-prefixed message."""
        length_bytes = self._recv_exact(4)
        length = struct.unpack("<I", length_bytes)[0]
        return self._recv_exact(length)

    def _recv_exact(self, n: int) -> bytes:
        """Receive exactly n bytes."""
        data = b""
        while len(data) < n:
            chunk = self._socket.recv(n - len(data))
            if not chunk:
                raise ConnectionError("Connection closed")
            data += chunk
        return data


def run_benchmark(client: InferenceClient, num_requests: int = 5) -> None:
    """Run simple benchmark."""
    print(f"\nRunning benchmark with {num_requests} requests...")

    prompts = [
        "What is the capital of France?",
        "Explain quantum computing in simple terms.",
        "Write a haiku about programming.",
        "What are the benefits of distributed computing?",
        "How does machine learning work?",
    ]

    total_tokens = 0
    total_time = 0

    for i, prompt in enumerate(prompts[:num_requests]):
        print(f"\nRequest {i + 1}/{num_requests}: {prompt[:50]}...")

        start = time.time()
        response = client.infer(prompt, max_tokens=64, temperature=0.7)
        elapsed = time.time() - start

        # Rough token count (words * 1.3)
        tokens = int(len(response.split()) * 1.3)
        total_tokens += tokens
        total_time += elapsed

        print(f"Response ({tokens} tokens, {elapsed:.2f}s): {response[:100]}...")

    print(f"\n{'=' * 50}")
    print(f"Benchmark Results:")
    print(f"  Total tokens: {total_tokens}")
    print(f"  Total time: {total_time:.2f}s")
    print(f"  Tokens/second: {total_tokens / total_time:.2f}")


def interactive_mode(client: InferenceClient) -> None:
    """Run interactive chat mode."""
    print("\nInteractive mode (type 'quit' to exit)")
    print("=" * 50)

    while True:
        try:
            prompt = input("\nYou: ").strip()
            if prompt.lower() in ("quit", "exit", "q"):
                break
            if not prompt:
                continue

            print("Assistant: ", end="", flush=True)
            response = client.infer(prompt, max_tokens=256, temperature=0.7, stream=True)

        except KeyboardInterrupt:
            break
        except Exception as e:
            print(f"\nError: {e}")


def main():
    parser = argparse.ArgumentParser(description="Test distributed inference")
    parser.add_argument(
        "--host",
        default="localhost",
        help="Coordinator host (default: localhost)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=50050,
        help="Coordinator port (default: 50050)",
    )
    parser.add_argument(
        "--prompt",
        help="Single prompt to run",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=128,
        help="Maximum tokens to generate (default: 128)",
    )
    parser.add_argument(
        "--temperature",
        type=float,
        default=0.7,
        help="Sampling temperature (default: 0.7)",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="Run in interactive mode",
    )
    parser.add_argument(
        "--benchmark",
        action="store_true",
        help="Run benchmark",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Get cluster status",
    )

    args = parser.parse_args()

    # Create client
    client = InferenceClient(host=args.host, port=args.port)

    try:
        print(f"Connecting to coordinator at {args.host}:{args.port}...")
        client.connect()
        print("Connected!")

        if args.status:
            status = client.get_status()
            print("\nCluster Status:")
            print(f"  Pipeline ready: {status.get('pipeline_ready', False)}")
            print(f"  Workers: {len(status.get('workers', []))}")
            for w in status.get("workers", []):
                print(f"    - {w['worker_id']}: {w['device_type']} "
                      f"(layers {w['layer_start']}-{w['layer_end'] - 1})")
            return

        if args.benchmark:
            run_benchmark(client)
            return

        if args.interactive:
            interactive_mode(client)
            return

        if args.prompt:
            print(f"\nPrompt: {args.prompt}")
            print(f"Generating (max {args.max_tokens} tokens, temp={args.temperature})...")

            start = time.time()
            response = client.infer(
                args.prompt,
                max_tokens=args.max_tokens,
                temperature=args.temperature,
            )
            elapsed = time.time() - start

            print(f"\nResponse:\n{response}")
            print(f"\n(Generated in {elapsed:.2f}s)")
            return

        # Default: show status and usage
        status = client.get_status()
        print("\nCluster Status:")
        print(f"  Pipeline ready: {status.get('pipeline_ready', False)}")
        print(f"  Workers: {len(status.get('workers', []))}")

        print("\nUsage:")
        print("  --prompt 'Your prompt here'  Send a prompt")
        print("  --interactive               Interactive chat mode")
        print("  --benchmark                 Run benchmark")
        print("  --status                    Show cluster status")

    except ConnectionRefusedError:
        print(f"Error: Could not connect to coordinator at {args.host}:{args.port}")
        print("Make sure the coordinator is running:")
        print(f"  python coordinator/main.py --model-path ./models/sharded")
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)
    finally:
        client.close()


if __name__ == "__main__":
    main()
