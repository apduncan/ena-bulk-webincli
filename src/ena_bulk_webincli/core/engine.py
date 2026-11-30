"""Run tasks concurrently, with retries and clean cancellation.

Tasks run in a thread pool. Each worker thread only waits on its task
(for reads, a Webin-CLI subprocess), so threads are enough and the GIL
does not matter.

Workers never call back into the caller. They post messages to a
queue that the calling thread drains, so ``on_start`` and
``on_result`` always run on the calling thread and may safely drive a
progress display.

How Ctrl-C is handled: Python delivers SIGINT only to the main thread.
While :func:`run_tasks` runs on the main thread with Python's default
SIGINT handler in place, it installs its own handler, which does not
raise but posts an interrupt message to the queue (``SimpleQueue.put``
is safe to call from a signal handler). The calling thread, waiting on
that queue, wakes at once and starts the interruption from a known
point, so a Ctrl-C can never land half-way through the shutdown. The
previous handler is restored before returning.

A ``KeyboardInterrupt`` can still be raised synchronously by a callback
or by a task's ``cancel()``, or arrive as a real signal when another
SIGINT handler is installed or the engine runs outside the main thread.
Every step after tasks are first submitted is therefore idempotent and
run in a loop that simply resumes the shutdown after each such
interrupt: started tasks still get ``cancel()``, the engine still waits
for them, every task still gets one result and one ``on_result`` call,
and the run returns with ``interrupted=True``.
"""

import queue
import signal
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from types import FrameType
from typing import Any

from ena_bulk_webincli.config import Environment
from ena_bulk_webincli.core.task import Status, Task, TaskResult

type SigintHandler = Callable[[int, FrameType | None], Any] | int | None
"""A SIGINT handler as returned by :func:`signal.signal`."""

_POLL_SECONDS: float = 0.1
"""How long the calling thread waits for a message before checking
again; bounds how late a Ctrl-C can be noticed."""

_NOT_STARTED_NOTE: str = "Not started because the run was interrupted."
"""Note on the result of a task that never ran."""

_NOT_RETRIED_NOTE: str = "Not retried because the run was interrupted."
"""Note on a failed result whose retry was abandoned."""


@dataclass
class EngineRun:
    """Outcome of :func:`run_tasks`.

    Attributes:
        results: One result per task, in the same order as the tasks.
        wall_time: Seconds from start to finish of the whole run.
        interrupted: Whether the run was stopped by Ctrl-C.
    """

    results: list[TaskResult]
    wall_time: float
    interrupted: bool


@dataclass(frozen=True)
class _Started:
    """Message: a worker has started task ``index``."""

    index: int


@dataclass(frozen=True)
class _Finished:
    """Message: task ``index`` is finished with ``result``."""

    index: int
    result: TaskResult


@dataclass(frozen=True)
class _Interrupt:
    """Message: Ctrl-C was pressed (posted by the SIGINT handler)."""


type _Message = _Started | _Finished | _Interrupt
"""A message from a worker to the calling thread."""


class _Runner:
    """State shared by the calling thread and the workers of one run.

    Args:
        tasks: The tasks to run.
        retries: Extra attempts allowed for a retryable failure.
        backoff: Base wait before a retry; attempt ``n`` waits
            ``backoff * n`` seconds.
        sleep: Function used to wait between attempts.
    """

    def __init__(
        self,
        tasks: Sequence[Task],
        retries: int,
        backoff: float,
        sleep: Callable[[float], None],
    ) -> None:
        """Set up the shared state; see the class docstring."""
        self.tasks = tasks
        self.retries = retries
        self.backoff = backoff
        self.sleep = sleep
        self.messages: queue.SimpleQueue[_Message] = queue.SimpleQueue()
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.started: set[int] = set()
        self.sigint = False
        self.recancel = False

    def on_sigint(self, signum: int, frame: FrameType | None) -> None:
        """Record a Ctrl-C; installed as the SIGINT handler.

        Runs on the main thread between bytecodes, so it only sets a
        flag and posts a message; it never raises.

        Args:
            signum: The signal number.
            frame: The interrupted stack frame.
        """
        self.sigint = True
        self.messages.put(_Interrupt())

    def work(self, index: int) -> None:
        """Run one task to its final result, in a worker thread.

        Args:
            index: Position of the task in :attr:`tasks`.
        """
        task = self.tasks[index]
        with self.lock:
            if self.stop.is_set():
                self.messages.put(_Finished(index, _not_started(task)))
                return
            self.started.add(index)
        self.messages.put(_Started(index))
        self.messages.put(_Finished(index, self._attempts(task)))

    def _attempts(self, task: Task) -> TaskResult:
        """Run a task, retrying retryable failures.

        Args:
            task: The task to run.

        Returns:
            The last attempt's result, with duration and attempts
            summed over all attempts.
        """
        duration = 0.0
        attempts = 0
        attempt = 0
        while True:
            result = _run_once(task)
            duration += result.duration
            attempts += result.attempts
            retry = (
                result.status is Status.FAILED
                and result.retryable
                and attempt < self.retries
            )
            if not retry:
                break
            if not self.stop.is_set():
                attempt += 1
                self._wait(self.backoff * attempt)
            if self.stop.is_set():
                result.notes.append(_NOT_RETRIED_NOTE)
                break
        result.duration = duration
        result.attempts = attempts
        return result

    def _wait(self, seconds: float) -> None:
        """Wait before a retry, returning early if the run stops.

        With the default :func:`time.sleep` the wait is done on the
        stop event, so an interruption wakes it at once. A custom
        ``sleep`` (used by tests) is called as is.

        Args:
            seconds: How long to wait.
        """
        if self.sleep is time.sleep:
            self.stop.wait(seconds)
        else:
            self.sleep(seconds)

    def interrupt(self) -> set[int]:
        """Stop new work and list the tasks that have started.

        Safe to call repeatedly.

        Returns:
            Indexes of tasks whose workers have begun; after this call
            no other task will start.
        """
        with self.lock:
            self.stop.set()
            return set(self.started)


def run_tasks(
    tasks: Sequence[Task],
    *,
    jobs: int = 4,
    retries: int = 1,
    backoff: float = 5.0,
    on_start: Callable[[Task], None] | None = None,
    on_result: Callable[[TaskResult], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> EngineRun:
    """Run tasks concurrently and collect their results.

    A task is run again, up to ``retries`` extra times, only when its
    result is ``FAILED`` and ``retryable``. An exception escaping
    ``task.run()`` becomes a ``FAILED``, non-retryable result, so one
    broken task never affects the others.

    Callbacks are always called on the calling thread: ``on_start``
    when a worker begins a task, ``on_result`` once per task with its
    final result, in completion order. On interruption ``on_result``
    is still called for every remaining task, including those that
    never started.

    On ``KeyboardInterrupt`` (Ctrl-C) in the calling thread, queued
    tasks are not started, ``cancel()`` is called on every started task
    and the run waits for them, then returns with ``interrupted=True``
    instead of re-raising. Tasks that never ran get a ``CANCELLED``
    result. A task may see ``cancel()`` just before its ``run()``
    begins, so it should remember the request. Any other exception
    raised by a callback cancels the run the same way and is then
    re-raised.

    If a task has an integer ``row`` attribute or an
    :class:`Environment` ``environment`` attribute, they are copied to
    results the engine makes itself (``CANCELLED`` or unexpected
    errors).

    Args:
        tasks: The tasks to run.
        jobs: Maximum number of tasks running at once.
        retries: Extra attempts for a retryable failure.
        backoff: Base wait in seconds before a retry; the ``n``-th
            retry waits ``backoff * n``.
        on_start: Called with each task as it starts.
        on_result: Called with each final result.
        sleep: Function used to wait before a retry.

    Returns:
        The results in task order, the wall time and whether the run
        was interrupted.

    Raises:
        ValueError: If ``jobs`` is less than 1, or ``retries`` or
            ``backoff`` is negative.
    """
    if jobs < 1:
        raise ValueError(f"jobs must be at least 1, got {jobs}.")
    if retries < 0:
        raise ValueError(f"retries must not be negative, got {retries}.")
    if backoff < 0:
        raise ValueError(f"backoff must not be negative, got {backoff}.")
    start = time.monotonic()
    runner = _Runner(tasks, retries, backoff, sleep)
    if not tasks:
        return EngineRun(
            results=[],
            wall_time=time.monotonic() - start,
            interrupted=False,
        )
    previous = _catch_sigint(runner)
    try:
        return _run(runner, jobs, start, on_start, on_result)
    finally:
        _restore_sigint(previous)


def _run(
    runner: _Runner,
    jobs: int,
    start: float,
    on_start: Callable[[Task], None] | None,
    on_result: Callable[[TaskResult], None] | None,
) -> EngineRun:
    """Run the tasks and shut down cleanly however often interrupted.

    The body is a loop around idempotent steps. Normally it submits
    every task and collects the results. After the first interruption
    (or callback error) each pass instead cancels, drains and shuts
    down the pool, and a ``KeyboardInterrupt`` during a pass just
    starts the next pass, so the shutdown always completes.

    Args:
        runner: The run's shared state.
        jobs: Number of worker threads.
        start: ``time.monotonic()`` at the start of the run.
        on_start: Called with each task as it starts.
        on_result: Called with each final result.

    Returns:
        The finished run.

    Raises:
        BaseException: A non-``KeyboardInterrupt`` exception raised by
            a callback, re-raised once the shutdown is complete.
    """
    count = len(runner.tasks)
    results: list[TaskResult | None] = [None] * count
    reported: set[int] = set()
    futures: list[Future[None]] = []
    pool = ThreadPoolExecutor(max_workers=jobs, thread_name_prefix="task")
    interrupted = False
    error: BaseException | None = None
    while True:
        try:
            if not interrupted:
                while len(futures) < count:
                    futures.append(pool.submit(runner.work, len(futures)))
                _collect(runner, results, reported, on_start, on_result)
            else:
                _cancel(runner, futures, results)
                _drain(runner, results, reported, on_result)
            pool.shutdown(wait=True)
            if error is not None:
                break
            return EngineRun(
                results=[r for r in results if r is not None],
                wall_time=time.monotonic() - start,
                interrupted=interrupted or runner.sigint,
            )
        except KeyboardInterrupt:
            interrupted = True
        except BaseException as exc:
            if interrupted:
                # Only an internal bug can get here; give up rather
                # than loop forever.
                raise
            interrupted = True
            error = exc
    raise error


def _collect(
    runner: _Runner,
    results: list[TaskResult | None],
    reported: set[int],
    on_start: Callable[[Task], None] | None,
    on_result: Callable[[TaskResult], None] | None,
) -> None:
    """Receive worker messages until every task has a result.

    Args:
        runner: The run's shared state.
        results: Filled in place, by task index.
        reported: Indexes passed to ``on_result``; updated in place.
        on_start: Called for each start message.
        on_result: Called for each final result.

    Raises:
        KeyboardInterrupt: When the SIGINT handler posts an interrupt.
    """
    while len(reported) < len(results):
        try:
            message = runner.messages.get(timeout=_POLL_SECONDS)
        except queue.Empty:
            continue
        if isinstance(message, _Interrupt):
            raise KeyboardInterrupt
        if isinstance(message, _Started):
            if on_start is not None:
                on_start(runner.tasks[message.index])
        else:
            results[message.index] = message.result
            reported.add(message.index)
            if on_result is not None:
                on_result(message.result)


def _cancel(
    runner: _Runner,
    futures: list[Future[None]],
    results: list[TaskResult | None],
) -> None:
    """Stop queued tasks and ask running ones to cancel.

    Safe to call repeatedly: each call re-sends ``cancel()`` to every
    started task that has no result yet. Queued tasks that will never
    start get a ``CANCELLED`` result here; any queued task that slips
    through sees the stop flag and reports ``CANCELLED`` itself.

    Args:
        runner: The run's shared state.
        futures: Futures of the tasks submitted so far, by index.
        results: Filled in place for tasks that will never run.
    """
    runner.interrupt()
    for index, task in enumerate(runner.tasks):
        if results[index] is not None or index in runner.started:
            continue
        # Not started, and the stop flag now prevents it from starting.
        # If its future cannot be cancelled the worker will post a
        # CANCELLED result too; _drain ignores that duplicate.
        if index >= len(futures) or futures[index].cancel():
            results[index] = _not_started(task)
    _cancel_running(runner, results)


def _cancel_running(runner: _Runner, results: list[TaskResult | None]) -> None:
    """Call ``cancel()`` on every started task that has no result yet.

    If a ``cancel()`` raises ``KeyboardInterrupt`` the others are still
    cancelled, and :attr:`_Runner.recancel` is set so that
    :func:`_drain` sends the requests again, as for a repeated Ctrl-C.

    Args:
        runner: The run's shared state.
        results: Results received so far, by index.
    """
    runner.recancel = False
    for index in sorted(runner.interrupt()):
        if results[index] is None and not _safe_cancel(runner.tasks[index]):
            runner.recancel = True


def _drain(
    runner: _Runner,
    results: list[TaskResult | None],
    reported: set[int],
    on_result: Callable[[TaskResult], None] | None,
) -> None:
    """Wait for the remaining tasks after an interruption.

    ``on_result`` is called for every result not yet reported. If it
    raises an ordinary exception it is not called again. Each further
    Ctrl-C while waiting (or ``KeyboardInterrupt`` from a ``cancel()``)
    re-sends ``cancel()`` to running tasks instead of abandoning them,
    so the reports can still be written.

    Args:
        runner: The run's shared state.
        results: Filled in place as tasks finish.
        reported: Indexes already passed to ``on_result``; updated in
            place.
        on_result: Called for each result not yet reported.
    """
    while True:
        try:
            for index, result in enumerate(results):
                if result is not None and index not in reported:
                    reported.add(index)
                    if on_result is not None:
                        try:
                            on_result(result)
                        except Exception:
                            on_result = None
            if len(reported) == len(results):
                return
            if runner.recancel:
                _cancel_running(runner, results)
            try:
                message = runner.messages.get(timeout=_POLL_SECONDS)
            except queue.Empty:
                continue
            if isinstance(message, _Interrupt):
                _cancel_running(runner, results)
            elif (
                isinstance(message, _Finished)
                and results[message.index] is None
            ):
                results[message.index] = message.result
        except KeyboardInterrupt:
            _cancel_running(runner, results)


def _run_once(task: Task) -> TaskResult:
    """Run a task once, turning any exception into a failed result.

    Args:
        task: The task to run.

    Returns:
        The task's result, with ``duration`` set to the measured time
        if the task left it at zero.
    """
    start = time.monotonic()
    try:
        result = task.run()
    except Exception as exc:  # isolate a broken task
        result = TaskResult(
            object_type=task.object_type,
            alias=task.alias,
            status=Status.FAILED,
            errors=[f"Unexpected error: {type(exc).__name__}: {exc}"],
            row=_task_row(task),
            environment=_task_environment(task),
        )
    if result.duration <= 0:
        result.duration = time.monotonic() - start
    return result


def _safe_cancel(task: Task) -> bool:
    """Ask a task to cancel, ignoring anything it raises.

    A ``KeyboardInterrupt`` raised by ``cancel()`` is not propagated:
    the run is already being interrupted, and letting it escape would
    stop the other tasks from being cancelled.

    Args:
        task: The task to cancel.

    Returns:
        False if ``cancel()`` raised ``KeyboardInterrupt``, else True.
    """
    try:
        task.cancel()
    except KeyboardInterrupt:
        return False
    except Exception:  # noqa: S110 - cancelling is best effort
        pass
    return True


def _not_started(task: Task) -> TaskResult:
    """Make the result of a task that never ran.

    Args:
        task: The task.

    Returns:
        A ``CANCELLED`` result with no attempts.
    """
    return TaskResult(
        object_type=task.object_type,
        alias=task.alias,
        status=Status.CANCELLED,
        notes=[_NOT_STARTED_NOTE],
        attempts=0,
        row=_task_row(task),
        environment=_task_environment(task),
    )


def _task_row(task: Task) -> int | None:
    """Return the task's sheet row, if it has one.

    Args:
        task: Any task.

    Returns:
        The task's ``row`` attribute if it is an integer, else None.
    """
    row = getattr(task, "row", None)
    if isinstance(row, int) and not isinstance(row, bool):
        return row
    return None


def _task_environment(task: Task) -> Environment | None:
    """Return the task's submission service, if it has one.

    Args:
        task: Any task.

    Returns:
        The task's ``environment`` attribute if it is an
        :class:`Environment`, else None.
    """
    environment = getattr(task, "environment", None)
    if isinstance(environment, Environment):
        return environment
    return None


def _catch_sigint(runner: _Runner) -> SigintHandler:
    """Route Ctrl-C to the runner instead of raising, if it is safe.

    Only done on the main thread and only when Python's default SIGINT
    handler is installed, so a caller's own handler is left alone.

    Args:
        runner: The run's shared state.

    Returns:
        The handler to restore afterwards, or None if nothing changed.
    """
    if threading.current_thread() is not threading.main_thread():
        return None
    if signal.getsignal(signal.SIGINT) is not signal.default_int_handler:
        return None
    return signal.signal(signal.SIGINT, runner.on_sigint)


def _restore_sigint(previous: SigintHandler) -> None:
    """Undo :func:`_catch_sigint`.

    Args:
        previous: What :func:`_catch_sigint` returned.
    """
    if previous is not None:
        signal.signal(signal.SIGINT, previous)
