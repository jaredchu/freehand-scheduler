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
CANCEL_GRACE = 1.0


class ACPError(RuntimeError):
    pass


class ACP:
    def __init__(self, process: subprocess.Popen[bytes], deadline: float, *, agent: bool = False, native: bool = False):
        self.agent = agent or native
        self.native = native
        self.active_tool: str | None = None
        self.process = process
        self.deadline = deadline
        self.inbox: queue.Queue[bytes | None] = queue.Queue(maxsize=32)
        self.closed = threading.Event()
        self.write_fd = process.stdin.fileno()
        os.set_blocking(self.write_fd, False)
        self.request_id = 0
        self.session_id: str | None = None
        self.answer: list[str] = []
        self.answer_bytes = 0
        self.tool_calls = 0
        self.reader = threading.Thread(target=self.read_stdout, daemon=True)
        self.reader.start()

    def enqueue(self, line: bytes | None) -> None:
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

    def receive(self, deadline: float) -> dict:
        remaining = deadline - time.monotonic()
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
        try:
            message = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            raise ACPError("Freehand ACP sent invalid JSON") from None
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise ACPError("Freehand ACP sent an invalid JSON-RPC message")
        return message

    def update(self, params: object, *, has_id: bool) -> None:
        update = params.get("update") if isinstance(params, dict) else None
        if not isinstance(update, dict):
            raise ACPError("Freehand ACP sent an invalid session update")
        kind = update.get("sessionUpdate")
        if not self.agent and kind in ("tool_call", "tool_call_update"):
            self.tool_calls += 1
            raise ACPError("The report attempted a tool call")
        if has_id:
            raise ACPError("Freehand ACP sent a session update with a request ID")
        if self.agent:
            if not self.session_id or params.get("sessionId") != self.session_id:
                raise ACPError("Unexpected Freehand agent session")
            if kind in ("tool_call", "tool_call_update"):
                tool_id, status = update.get("toolCallId"), update.get("status")
                if not isinstance(tool_id, str) or not tool_id:
                    raise ACPError("Missing Freehand tool identity")
                if kind == "tool_call":
                    if self.active_tool or update.get("kind") != "execute" or status != "in_progress":
                        raise ACPError("Unexpected Freehand tool start")
                    self.active_tool = tool_id
                    self.tool_calls += 1
                    # Progress before a tool is not part of the final report or JSON proposal.
                    self.answer.clear()
                elif self.active_tool != tool_id:
                    raise ACPError("Unexpected Freehand tool identity")
                elif status == "completed" or (self.native and status == "failed"):
                    if self.native:
                        # Only text after the last tool is a final reply, even on recovery.
                        self.answer.clear()
                    self.active_tool = None
                elif status != "in_progress":
                    raise ACPError("Freehand tool failed or returned an invalid update")
                return
        if kind == "agent_message_chunk":
            content = update.get("content")
            if not isinstance(content, dict) or not isinstance(content.get("type"), str):
                raise ACPError("Freehand ACP sent invalid report content")
            if content["type"] == "text":
                chunk = content.get("text")
                if not isinstance(chunk, str):
                    raise ACPError("Freehand ACP sent invalid report text")
                self.answer_bytes += len(chunk.encode("utf-8"))
                if self.answer_bytes > MAX_REPORT:
                    raise ACPError("Freehand report exceeded the output limit")
                self.answer.append(chunk)

    def handle_peer_message(self, message: dict, deadline: float, *, cancelling: bool = False) -> None:
        method = message["method"]
        if not isinstance(method, str):
            raise ACPError("Freehand ACP sent an invalid method")
        if method == "session/update":
            if not cancelling:
                self.update(message.get("params"), has_id="id" in message)
            return
        peer_id = message.get("id")
        valid_id = "id" in message and type(peer_id) in (int, str, float, type(None))
        if method == "session/request_permission":
            if not cancelling and not self.agent:
                self.tool_calls += 1
            if valid_id:
                self.send({"id": peer_id, "result": {"outcome": {"outcome": "cancelled"}}}, deadline)
            if not cancelling:
                if not valid_id:
                    raise ACPError("Freehand ACP sent a permission request without a valid ID")
                raise ACPError("The agent requested tool permission" if self.agent else "The report requested tool permission")
            return
        if "id" not in message:
            return
        if not valid_id:
            raise ACPError("Freehand ACP sent an invalid request ID")
        error = {"code": -32601, "message": "Method not found"}
        self.send({"id": peer_id, "error": error}, deadline)

    def is_response(self, message: dict) -> bool:
        return "method" not in message and type(message.get("id")) is int and message["id"] == self.request_id

    def request(self, method: str, params: dict) -> dict:
        self.request_id += 1
        self.send({"id": self.request_id, "method": method, "params": params}, self.deadline)
        while True:
            message = self.receive(self.deadline)
            if "method" in message:
                self.handle_peer_message(message, self.deadline)
            elif self.is_response(message):
                if "error" in message:
                    error = message["error"]
                    if not isinstance(error, dict):
                        raise ACPError(f"{method} returned an invalid error")
                    raise ACPError(f"{method} failed ({error.get('code')}): {error.get('message')}")
                result = message.get("result")
                if not isinstance(result, dict):
                    raise ACPError(f"{method} returned an invalid result")
                return result

    def cancel_prompt(self) -> None:
        deadline = time.monotonic() + CANCEL_GRACE
        with contextlib.suppress(OSError, ACPError):
            self.send({"method": "session/cancel", "params": {"sessionId": self.session_id}}, deadline)
            while True:
                message = self.receive(deadline)
                if self.is_response(message):
                    return
                if "method" in message:
                    self.handle_peer_message(message, deadline, cancelling=True)

    def close(self, *, cancel: bool) -> None:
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
                self.cancel_prompt()
            self.closed.set()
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
