"""Run tasks concurrently, with retries and clean cancellation.

Tasks run in a thread pool. Each worker thread only waits on its task
(for reads, a Webin-CLI subprocess), so threads are enough and the GIL
does not matter.

Workers never call back into the caller. They post messages to a
queue that the calling thread drains, so ``on_start`` and
``on_result`` always run on the calling thread and may safely drive a
progress display.

How Ctrl-C is handled: Python delivers SIGINT only to the main thread,
as a ``KeyboardInterrupt`` raised wherever that thread is executing.
:func:`run_tasks` spends its time either waiting on the message queue
(in short slices, so the interrupt is noticed promptly on every
platform) or inside a callback, and both are inside the ``try`` that
catches it. It then stops queued tasks, calls ``cancel()`` on running
ones, waits for them and returns with ``interrupted=True``.
"""

import contextlib
import queue
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass

from ena_bulk_webincli.config import Environment
from ena_bulk_webincli.core.task import Status, Task, TaskResult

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


type _Message = _Started | _Finished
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

    def interrupt(self) -> list[Task]:
        """Stop new work and list the tasks that have started.

        Returns:
            Tasks whose workers have begun; after this call no other
            task will start.
        """
        with self.lock:
            self.stop.set()
            return [self.tasks[index] for index in sorted(self.started)]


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
    results: list[TaskResult | None] = [None] * len(tasks)
    interrupted = False
    if tasks:
        with ThreadPoolExecutor(
            max_workers=jobs, thread_name_prefix="task"
        ) as pool:
            futures: list[Future[None]] = []
            try:
                for index in range(len(tasks)):
                    futures.append(pool.submit(runner.work, index))
                _collect(runner, results, on_start, on_result)
            except BaseException as exc:
                interrupted = True
                # Every result so far has been passed to on_result.
                reported = {
                    index
                    for index, result in enumerate(results)
                    if result is not None
                }
                _cancel(runner, futures, results)
                _drain(runner, results, reported, on_result)
                if not isinstance(exc, KeyboardInterrupt):
                    raise
    return EngineRun(
        results=[result for result in results if result is not None],
        wall_time=time.monotonic() - start,
        interrupted=interrupted,
    )


def _collect(
    runner: _Runner,
    results: list[TaskResult | None],
    on_start: Callable[[Task], None] | None,
    on_result: Callable[[TaskResult], None] | None,
) -> None:
    """Receive worker messages until every task has a result.

    Args:
        runner: The run's shared state.
        results: Filled in place, by task index.
        on_start: Called for each start message.
        on_result: Called for each final result.
    """
    while None in results:
        try:
            message = runner.messages.get(timeout=_POLL_SECONDS)
        except queue.Empty:
            continue
        if isinstance(message, _Started):
            if on_start is not None:
                on_start(runner.tasks[message.index])
        else:
            results[message.index] = message.result
            if on_result is not None:
                on_result(message.result)


def _cancel(
    runner: _Runner,
    futures: list[Future[None]],
    results: list[TaskResult | None],
) -> None:
    """Stop queued tasks and ask running ones to cancel.

    Queued tasks whose futures can be cancelled get a ``CANCELLED``
    result here; any queued task that slips through sees the stop flag
    and reports ``CANCELLED`` itself.

    Args:
        runner: The run's shared state.
        futures: One future per task, by index.
        results: Filled in place for tasks that will never run.
    """
    running = runner.interrupt()
    for index, task in enumerate(runner.tasks):
        if results[index] is not None:
            continue
        # A task whose future was never submitted or is cancelled here
        # will never post a message, so its result is made now.
        if index >= len(futures) or futures[index].cancel():
            results[index] = _not_started(task)
    for task in running:
        _safe_cancel(task)


def _drain(
    runner: _Runner,
    results: list[TaskResult | None],
    reported: set[int],
    on_result: Callable[[TaskResult], None] | None,
) -> None:
    """Wait for the remaining tasks after an interruption.

    ``on_result`` is called for every result not yet reported. If it
    raises, it is not called again. Further Ctrl-C presses while
    waiting repeat the cancel requests instead of abandoning the
    tasks, so the reports can still be written.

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
            try:
                message = runner.messages.get(timeout=_POLL_SECONDS)
            except queue.Empty:
                continue
            if isinstance(message, _Finished):
                results[message.index] = message.result
        except KeyboardInterrupt:
            for task in runner.interrupt():
                _safe_cancel(task)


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


def _safe_cancel(task: Task) -> None:
    """Ask a task to cancel, ignoring errors from a broken task.

    Args:
        task: The task to cancel.
    """
    with contextlib.suppress(Exception):
        task.cancel()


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
