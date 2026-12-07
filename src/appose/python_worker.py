# Appose: multi-language interprocess cooperation with shared memory.
# Copyright (C) 2023 - 2026 Appose developers.
# SPDX-License-Identifier: BSD-2-Clause

"""
The Appose worker for running Python scripts.

Like all Appose workers, this program conforms to the Appose worker process
contract, meaning it accepts requests on stdin and produces responses on
stdout, both formatted according to Appose's assumptions.

For details, see the Appose README:
https://github.com/apposed/appose/blob/-/README.md#workers
"""

from __future__ import annotations

import ast
import json
import os
import sys
import traceback
from threading import Event, Lock, Thread
from time import sleep
from typing import Any
from uuid import uuid4

# NB: Avoid relative imports so that this script can be run standalone.
from appose import memory
from appose._version import __version__
from appose.service import RequestType, ResponseType
from appose.util import message
from appose.util.message import Args


class Task:
    def __init__(
        self,
        worker: Worker | None = None,
        uuid: str | None = None,
        script: str | None = None,
        inputs: Args | None = None,
    ) -> None:
        self._worker: Worker = worker or Worker()
        self._uuid: str | None = uuid
        self._script: str | None = script
        self._inputs: Args | None = inputs
        self._finished = False
        self._thread: Thread | None = None

        # Public-facing fields for use within the task script.
        self.outputs: Args = {}
        self.cancel_requested = False

    def export(self, **kwargs):
        self._worker._exports.update(kwargs)

    def update(
        self,
        message: str | None = None,
        current: int | None = None,
        maximum: int | None = None,
        info: Args | None = None,
    ) -> None:
        args = {}
        if message is not None:
            args["message"] = str(message)
        if current is not None:
            try:
                args["current"] = int(current)
            except ValueError:
                pass
        if maximum is not None:
            try:
                args["maximum"] = int(maximum)
            except ValueError:
                pass
        args["info"] = info
        self._respond(ResponseType.UPDATE, args)

    def cancel(self) -> None:
        self._respond(ResponseType.CANCELATION, None)

    def fail(self, error: str | None = None) -> None:
        args = None if error is None else {"error": error}
        self._respond(ResponseType.FAILURE, args)

    def _run(self) -> None:
        try:
            # Populate script bindings.
            binding = {"task": self}
            binding.update(self._worker._exports)
            if self._inputs is not None:
                binding.update(self._inputs)

            # Inform the calling process that the script is launching.
            self._report_launch()

            # Execute the script.
            # result = exec(script, locals=binding)
            result = None

            # NB: Execute the block, except for the last statement,
            # which we evaluate instead to get its return value.
            # Credit: https://stackoverflow.com/a/39381428/1207769

            block = ast.parse(self._script or "", mode="exec")
            last = None
            if (
                len(block.body) > 0
                and hasattr(block.body[-1], "value")
                and not isinstance(block.body[-1], ast.Assign)
            ):
                # Last statement of the script looks like an expression. Evaluate!
                last = ast.Expression(block.body.pop().value)

            # NB: When `exec` gets two separate objects as *globals* and
            # *locals*, the code will be executed as if it were embedded in
            # a class definition. This means functions and classes defined
            # in the executed code will not be able to access variables
            # assigned at the top level, because the "top level" variables
            # are treated as class variables in a class definition.
            # See: https://docs.python.org/3/library/functions.html#exec
            _globals = binding
            exec(  # noqa: S102 -- executing the requested task script is this worker's job
                compile(block, "<string>", mode="exec"), _globals, binding
            )
            if last is not None:
                result = eval(compile(last, "<string>", mode="eval"), _globals, binding)

            # Report the results to the Appose calling process.
            if isinstance(result, dict):
                # Script produced a dict; add all entries to the outputs.
                self.outputs.update(result)
            elif result is not None:
                # Script produced a non-dict; add it alone to the outputs.
                self.outputs["result"] = result
            self._report_completion()
        except BaseException:  # noqa: BLE001 -- any script failure must be reported back, not crash the worker
            self.fail(traceback.format_exc())
        finally:
            # NB: Drop the inputs and outputs, so that shared memory regions
            # among them are released as soon as the script no longer uses them.
            self._inputs = None
            self.outputs = {}

    def _report_launch(self) -> None:
        self._respond(ResponseType.LAUNCH, None)

    def _report_completion(self) -> None:
        args = None if self.outputs is None else {"outputs": self.outputs}
        self._respond(ResponseType.COMPLETION, args)

    def _respond(self, response_type: ResponseType, args: Args | None) -> None:
        already_terminated = False
        if response_type.is_terminal():
            if self._finished:
                # This is not the first terminal response. Let's
                # remember, in case an exception is generated below,
                # so that we can avoid infinite recursion loops.
                already_terminated = True
            self._finished = True

        response = {}
        if args is not None:
            response.update(args)
        response.update({"task": self._uuid, "responseType": response_type.value})
        try:
            self._worker._send(response)
        except BaseException:  # noqa: BLE001 -- any encoding failure must still reach the caller
            if already_terminated:
                # An exception triggered a failure response which
                # then triggered another exception. Let's stop here
                # to avoid the risk of infinite recursion loops.
                return
            # Encoding can fail due to unsupported types, when the
            # response or its elements are not supported by JSON encoding.
            # No matter what goes wrong, we want to tell the caller.
            self.fail(traceback.format_exc())


class _PendingCall:
    """
    A call from this worker into a service object, awaiting the service's reply.
    """

    def __init__(self) -> None:
        self.event = Event()
        self.reply: Args | None = None

    def resolve(self, reply: Args) -> None:
        self.reply = reply
        self.event.set()


class _WorkerPeer(memory.Peer):
    """The service, as the worker's memory backend may use it."""

    def __init__(self, worker: Worker) -> None:
        self._worker = worker

    def send(self, message: Args) -> None:
        self._worker._send(message)

    def call(self, function: str, *args: Any) -> Any:
        return self._worker._invoke(function, "call", args=list(args))


class Worker:
    def __init__(self):
        self._tasks: dict[str, Task] = {}
        self._queue: list[Task] = []
        self._exports: dict[str, Any] = {}
        self._calls: dict[str, _PendingCall] = {}
        self._stdout_lock = Lock()

        # Flag this process as a worker, not a service.
        message._worker_mode = True
        # Use managed shared memory only if the service provides it, via a
        # backend this worker supports; otherwise, NumPy arrays are sent as
        # proxies.
        memory.use_from_environment()
        backend = memory.backend()
        self._memory_link = None if backend is None else backend.link(_WorkerPeer(self))
        # Store reference to this worker for auto-export functionality.
        message._worker_instance = self

    def run(self) -> None:
        """
        Process tasks from the task queue.
        """
        self._running = True
        Thread(target=self._process_input, name="Appose-Receiver").start()
        Thread(target=self._cleanup_threads, name="Appose-Janitor").start()

        while self._running:
            if len(self._queue) == 0:
                # Nothing queued, so wait a bit.
                sleep(0.05)
                continue
            task = self._queue.pop()
            task._run()

    def _send(self, response: Args) -> None:
        """
        Send a message to the service.
        """
        # NB: Hold the views of managed regions the message refers to until
        # it is written, so that no release of them overtakes the message.
        managed: list = []
        encoded = message.encode(response, link=self._memory_link, managed=managed)
        # NB: Messages may be sent from multiple threads, and must not interleave.
        with self._stdout_lock:
            # NB: Flush is necessary to ensure service receives the data!
            print(encoded, flush=True)
        del managed

    def _invoke(
        self, var: str, op: str, name: str | None = None, args: list | None = None
    ) -> Any:
        """
        Perform an operation on an object living in the service process,
        blocking until the service replies with the outcome.

        Args:
            var: The name of the exported service object.
            op: The operation: "get" (attribute), "call", or "dir".
            name: The attribute name, for "get" operations.
            args: The arguments, for "call" operations.

        Returns:
            The result of the operation.

        Raises:
            RuntimeError: If the operation fails in the service process.
        """
        call_id = uuid4().hex
        pending = _PendingCall()
        self._calls[call_id] = pending
        request = {
            "responseType": ResponseType.CALL.value,
            "call": call_id,
            "var": var,
            "op": op,
        }
        if name is not None:
            request["name"] = name
        if args is not None:
            request["args"] = args
        try:
            if not getattr(self, "running", True):
                raise RuntimeError("Service connection closed")
            self._send(request)
        except BaseException:
            self._calls.pop(call_id, None)
            raise
        pending.event.wait()
        reply = pending.reply or {}
        if "error" in reply:
            raise RuntimeError(reply["error"])
        return reply.get("result")

    def _process_input(self) -> None:
        while True:
            try:
                line = input().strip()
            except EOFError:
                line = None
            if not line:
                self._running = False
                if self._memory_link is not None:
                    self._memory_link.close()
                # Release any threads still awaiting replies from the service.
                for call_id in list(self._calls):
                    pending = self._calls.pop(call_id, None)
                    if pending is not None:
                        pending.resolve({"error": "Service connection closed"})
                return

            # NB: Handle each request in its own method, so that no reference
            # to it lingers here while awaiting the next one.
            self._receive(line)

    def _receive(self, line: str) -> None:
        """
        Decode and handle a request from the service. Whatever goes wrong,
        this must not stop the receiver; and whoever awaits the outcome of
        the request must be told.
        """
        try:
            request = message.decode(line, self._memory_link)
        except BaseException:  # noqa: BLE001 -- the receiver must never die; report the failure instead
            self._reject(line, traceback.format_exc())
            return
        try:
            self._handle_request(request)
        except BaseException:  # noqa: BLE001 -- the receiver must never die; report the failure instead
            error = traceback.format_exc()
            print(f"Invalid request: {line}\n{error}", file=sys.stderr)
            # NB: If the request was meant to start a task, the service is
            # waiting for that task to finish, so we must report it failed.
            uuid = request.get("task")
            if isinstance(uuid, str) and uuid not in self._tasks:
                Task(self, uuid).fail(error)

    def _reject(self, line: str, error: str) -> None:
        """
        Report a request from the service that could not be decoded:
        fail its task, or the call awaiting it, if any.
        """
        try:
            raw = json.loads(line)
        except ValueError:
            raw = None
        request_type = raw.get("requestType") if isinstance(raw, dict) else None
        if request_type == RequestType.EXECUTE.value and raw.get("task"):
            self._send(
                {
                    "task": raw["task"],
                    "responseType": ResponseType.FAILURE.value,
                    "error": f"Worker could not decode the task request:\n{error}",
                }
            )
            return
        if request_type == RequestType.REPLY.value:
            pending = self._calls.pop(raw.get("call"), None)
            if pending is not None:
                pending.resolve(
                    {"error": f"Worker could not decode the service's reply:\n{error}"}
                )
                return
        print(
            f"Invalid request, which could not be decoded: {line}\n{error}",
            file=sys.stderr,
        )

    def _handle_request(self, request: Args) -> None:
        uuid = request.get("task")
        request_type = RequestType(request.get("requestType"))

        if request_type == RequestType.EXECUTE:
            script = request.get("script")
            inputs = request.get("inputs")
            queue = request.get("queue")
            task = Task(self, uuid, script, inputs)
            self._tasks[uuid] = task
            if queue == "main":
                # Add the task to the main thread queue.
                self._queue.append(task)
            else:
                # Create a thread and save a reference to it, in case its script
                # kills the thread. This happens e.g. if it calls sys.exit.
                #
                # Assign task._thread only AFTER start() returns. Otherwise the
                # janitor (_cleanup_threads) can observe task._thread set while
                # the thread is not yet alive (the window between Thread()
                # construction and start()) and spuriously fail the task with
                # "thread death". See apposed/appose#15.
                t = Thread(target=task._run, name=f"Appose-{uuid}")
                t.start()
                task._thread = t

        elif request_type == RequestType.REPLY:
            call_id = request.get("call")
            pending = self._calls.pop(call_id, None)
            if pending is None:
                print(f"No such call: {call_id}", file=sys.stderr)
                return
            pending.resolve(request)

        elif request_type == RequestType.CANCEL:
            task = self._tasks.get(uuid)
            if task is None:
                print(f"No such task: {uuid}", file=sys.stderr)
                return
            task.cancel_requested = True

    def _cleanup_threads(self) -> None:
        while self._running:
            sleep(0.05)
            dead = {
                uuid: task
                for uuid, task in self._tasks.items()
                if task._thread is not None and not task._thread.is_alive()
            }
            for uuid, task in dead.items():
                self._tasks.pop(uuid)
                if not task._finished:
                    # The task died before reporting a terminal status.
                    # We report this situation as failure by thread death.
                    task.fail("thread death")


def _run_startup_script(worker: Worker, env_var: str, label: str, export: bool) -> None:
    script_path = os.environ.get(env_var)
    if not script_path or not os.path.exists(script_path):
        return
    try:
        # Execute the script in its own namespace.
        namespace = {}
        with open(script_path, "r", encoding="utf-8") as f:
            code = f.read()
        exec(code, namespace)  # noqa: S102 -- executing the requested startup script is intentional

        # Export all public (non-underscore) attributes to worker.
        if export:
            for key, value in namespace.items():
                if not key.startswith("_"):
                    worker._exports[key] = value

        # Clean up the temp file.
        os.remove(script_path)
    except BaseException as e:  # noqa: BLE001 -- startup script failure must not prevent worker startup
        print(f"[WARNING] {label} script failed: {e}", file=sys.stderr)


def main() -> None:
    worker = Worker()

    # Identify this worker to the service, which checks compatibility.
    # NB: This must happen first, before any slow startup scripts.
    worker._send(
        {
            "responseType": ResponseType.HELLO.value,
            "implementation": "appose-python",
            "version": __version__,
        }
    )

    # Register libraries, then execute init script, if provided via
    # environment variables. This happens before the worker's I/O loop
    # starts, which is useful for imports that may interfere with
    # stdin/stdout operations.
    _run_startup_script(worker, "APPOSE_LIBRARY_SCRIPT", "Library", export=False)
    _run_startup_script(worker, "APPOSE_INIT_SCRIPT", "Init", export=True)

    # On Windows, we must import numpy here on the main thread before opening stdin.
    # Otherwise, the import will hang, even if run as part of a task with queue="main".
    # See: https://github.com/numpy/numpy/issues/24290.
    # The best way to do that is by creating the Python service like:
    #
    #     env.python().init("import numpy")
    #
    # or similar `init` script invocation.
    #
    # We check here whether the hanging conditions might be met: NumPy installed,
    # but not imported yet. And if so, issue a stern warning, as a kindness.
    try:
        from importlib.metadata import distributions

        numpy_installed = any(
            dist.metadata["Name"] == "numpy" for dist in distributions()
        )
        if numpy_installed and "numpy" not in sys.modules:
            print(
                "[WARNING] This environment includes numpy, but numpy was not imported via a service init script.",
                file=sys.stderr,
            )
            print(
                "[WARNING] If you attempt to `import numpy` in a task on Windows, the task will hang!",
                file=sys.stderr,
            )
            print(
                "[WARNING] See https://github.com/apposed/appose/issues/23 for details.",
                file=sys.stderr,
            )
    except Exception:  # noqa: BLE001, S110 -- best-effort warning check; failure just skips the warning
        pass

    worker.run()


if __name__ == "__main__":
    main()
