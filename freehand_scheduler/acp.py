"""Bounded newline-delimited ACP stdio requests."""
from __future__ import annotations

import contextlib
import json
import os
import queue
import select
import signal
import subprocess
import threading
import time

MAX_FRAME = 1024 * 1024
MAX_REPORT = 256 * 1024


class ACPError(RuntimeError):
    pass


class ACP:
    def __init__(self, process: subprocess.Popen[str], deadline: float):
        self.process = process
        self.deadline = deadline
        self.inbox: queue.Queue[str | None] = queue.Queue(maxsize=32)
        self.closed = threading.Event()
        self.write_fd = process.stdin.fileno()
        os.set_blocking(self.write_fd, False)
        self.request_id = 0
        self.session_id = None
        self.answer: list[str] = []
        self.answer_bytes = 0
        self.tool_calls = 0
        self.reader = threading.Thread(target=self.read_stdout, daemon=True)
        self.reader.start()

    def enqueue(self, line: str | None) -> None:
        while not self.closed.is_set():
            try:
                self.inbox.put(line, timeout=0.1)
                return
            except queue.Full:
                pass

    def read_stdout(self) -> None:
        oversized = False
        try:
            with self.process.stdout as output:
                while line := output.readline(MAX_FRAME + 1):
                    if self.closed.is_set() or oversized:
                        continue
                    self.enqueue(line)
                    oversized = len(line) > MAX_FRAME
        finally:
            self.enqueue(None)

    def send(self, message: dict, deadline: float) -> None:
        payload = memoryview((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
        while payload:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([], [self.write_fd], [], remaining)[1]:
                raise TimeoutError("Freehand ACP exceeded the job timeout")
            try:
                written = os.write(self.write_fd, payload)
            except BlockingIOError:
                continue
            payload = payload[written:]

    def request(self, method: str, params: dict) -> dict:
        self.request_id += 1
        self.send({"id": self.request_id, "method": method, "params": params}, self.deadline)
        while True:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Freehand ACP exceeded the job timeout")
            try:
                line = self.inbox.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError("Freehand ACP exceeded the job timeout") from None
            if line is None:
                raise ACPError("Freehand ACP exited before completing the request")
            if len(line) > MAX_FRAME:
                raise ACPError("Freehand ACP sent an oversized message")
            message = json.loads(line)
            if message.get("id") == self.request_id:
                if "error" in message:
                    error = message["error"]
                    raise ACPError(f"{method} failed ({error.get('code')}): {error.get('message')}")
                return message["result"]
            if message.get("method") == "session/update":
                update = message["params"]["update"]
                kind = update.get("sessionUpdate")
                if kind == "agent_message_chunk" and update.get("content", {}).get("type") == "text":
                    chunk = update["content"]["text"]
                    self.answer_bytes += len(chunk.encode())
                    if self.answer_bytes > MAX_REPORT:
                        raise ACPError("Freehand report exceeded the output limit")
                    self.answer.append(chunk)
                elif kind == "tool_call":
                    self.tool_calls += 1

    def close(self, *, cancel: bool) -> None:
        self.closed.set()
        deferred = False
        handlers = {}

        def defer_stop(signum, frame):
            nonlocal deferred
            deferred = True

        # A second stop during cleanup must not orphan the separate ACP process.
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                handlers[sig] = signal.signal(sig, defer_stop)
        try:
            if cancel and self.session_id and self.process.poll() is None:
                with contextlib.suppress(OSError):
                    self.send({"id": self.request_id + 1, "method": "session/cancel",
                               "params": {"sessionId": self.session_id}}, time.monotonic() + 0.2)
            with contextlib.suppress(OSError):
                self.process.stdin.close()
            grace = time.monotonic() + 5
            while not deferred and self.process.poll() is None and time.monotonic() < grace:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self.process.wait(timeout=0.1)
            if self.process.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.process.pid, signal.SIGTERM)
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(self.process.pid, signal.SIGKILL)
                    self.process.wait()
            self.reader.join(timeout=0.25)
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
        if deferred:
            raise KeyboardInterrupt
