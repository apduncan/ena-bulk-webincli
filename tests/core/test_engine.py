import signal
import threading
import time
from collections.abc import Callable

import pytest

from ena_bulk_webincli.config import Environment
from ena_bulk_webincli.core import engine
from ena_bulk_webincli.core.engine import EngineRun, run_tasks
from ena_bulk_webincli.core.task import Status, Task, TaskResult

TIMEOUT = 5.0


class FakeTask:
    """A task whose behaviour is given by a function of the task."""

    def __init__(
        self,
        alias: str,
        behaviour: Callable[["FakeTask"], TaskResult] | None = None,
        row: object = None,
        environment: object = None,
    ) -> None:
        self.object_type = "reads"
        self.alias = alias
        self.row = row
        self.environment = environment
        self.behaviour = behaviour or (lambda task: task.result())
        self.cancelled = threading.Event()
        self.runs = 0
        self.cancel_calls = 0
        self.run_threads: list[threading.Thread] = []

    def result(self, status: Status = Status.VALIDATED, **kw) -> TaskResult:
        return TaskResult(
            object_type=self.object_type,
            alias=self.alias,
            status=status,
            **kw,
        )

    def run(self) -> TaskResult:
        self.runs += 1
        self.run_threads.append(threading.current_thread())
        return self.behaviour(self)

    def cancel(self) -> None:
        self.cancel_calls += 1
        self.cancelled.set()


def _until_cancelled(task: FakeTask) -> TaskResult:
    assert task.cancelled.wait(TIMEOUT), "cancel() never called"
    return task.result(Status.CANCELLED)


def _sequence(*results: tuple[Status, bool, float]):
    """Behaviour returning (status, retryable, duration) in turn."""
    queue = list(results)

    def behaviour(task: FakeTask) -> TaskResult:
        status, retryable, duration = queue.pop(0)
        return task.result(status, retryable=retryable, duration=duration)

    return behaviour


def test_fake_task_satisfies_protocol():
    """The fake used here really implements the Task protocol."""
    assert isinstance(FakeTask("a"), Task)


def test_run_tasks_empty():
    """An empty task list returns an empty, uninterrupted run."""
    run = run_tasks([])
    assert isinstance(run, EngineRun)
    assert run.results == []
    assert run.interrupted is False
    assert run.wall_time >= 0


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"jobs": 0}, "jobs"),
        ({"retries": -1}, "retries"),
        ({"backoff": -0.5}, "backoff"),
    ],
)
def test_run_tasks_rejects_bad_arguments(kwargs, message):
    """Invalid jobs, retries or backoff raise ValueError."""
    with pytest.raises(ValueError, match=message):
        run_tasks([FakeTask("a")], **kwargs)


@pytest.mark.parametrize("jobs", [1, 2, 3])
def test_run_tasks_peak_concurrency_equals_jobs(jobs):
    """Exactly ``jobs`` tasks run at once, never more."""
    lock = threading.Lock()
    barrier = threading.Barrier(jobs, timeout=TIMEOUT)
    state = {"now": 0, "peak": 0}

    def behaviour(task: FakeTask) -> TaskResult:
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        barrier.wait()
        with lock:
            state["now"] -= 1
        return task.result()

    tasks = [FakeTask(f"t{i}", behaviour) for i in range(jobs * 2)]
    run = run_tasks(tasks, jobs=jobs)
    assert state["peak"] == jobs
    assert all(r.status is Status.VALIDATED for r in run.results)
    workers = {thread.name for task in tasks for thread in task.run_threads}
    assert len(workers) == jobs


def test_run_tasks_preserves_order_and_reports_on_completion():
    """Results follow task order; on_result follows completion order."""
    count = 4
    done = [threading.Event() for _ in range(count)]

    def behaviour(task: FakeTask) -> TaskResult:
        index = int(task.alias)
        if index + 1 < count:
            assert done[index + 1].wait(TIMEOUT)
        done[index].set()
        return task.result()

    tasks = [FakeTask(str(i), behaviour) for i in range(count)]
    seen: list[str] = []
    run = run_tasks(
        tasks, jobs=count, on_result=lambda r: seen.append(r.alias)
    )
    assert [r.alias for r in run.results] == ["0", "1", "2", "3"]
    assert seen == ["3", "2", "1", "0"]
    assert run.interrupted is False


def test_run_tasks_callbacks_on_calling_thread():
    """on_start and on_result run on the calling thread, once per task."""
    caller = threading.current_thread()
    started: list[tuple[str, threading.Thread]] = []
    finished: list[tuple[str, threading.Thread]] = []
    tasks = [
        FakeTask(
            "a",
            _sequence(
                (Status.FAILED, True, 1.0), *[(Status.VALIDATED, False, 1.0)]
            ),
        ),
        FakeTask("b"),
    ]
    run_tasks(
        tasks,
        jobs=2,
        retries=1,
        sleep=lambda s: None,
        on_start=lambda t: started.append(
            (t.alias, threading.current_thread())
        ),
        on_result=lambda r: finished.append(
            (r.alias, threading.current_thread())
        ),
    )
    assert sorted(a for a, _ in started) == ["a", "b"]
    assert sorted(a for a, _ in finished) == ["a", "b"]
    assert all(t is caller for _, t in started + finished)
    assert all(t is not caller for task in tasks for t in task.run_threads)


def test_run_tasks_retries_retryable_failure_then_succeeds():
    """A retryable failure is re-run after backoff * attempt."""
    sleeps: list[float] = []
    task = FakeTask(
        "a",
        _sequence((Status.FAILED, True, 2.0), (Status.SUBMITTED, False, 3.0)),
    )
    run = run_tasks([task], retries=2, backoff=5.0, sleep=sleeps.append)
    result = run.results[0]
    assert result.status is Status.SUBMITTED
    assert (result.attempts, result.duration) == (2, 5.0)
    assert sleeps == [5.0]
    assert task.runs == 2


def test_run_tasks_retries_are_bounded():
    """Retries stop after ``retries`` extra attempts, backoff growing."""
    sleeps: list[float] = []
    task = FakeTask("a", _sequence(*[(Status.FAILED, True, 1.0)] * 3))
    run = run_tasks([task], retries=2, backoff=1.5, sleep=sleeps.append)
    result = run.results[0]
    assert result.status is Status.FAILED
    assert result.attempts == 3
    assert result.duration == 3.0
    assert sleeps == [1.5, 3.0]


@pytest.mark.parametrize(
    ("status", "retryable", "retries"),
    [
        (Status.FAILED, False, 3),
        (Status.FAILED, True, 0),
        (Status.CANCELLED, True, 3),
        (Status.VALIDATED, True, 3),
    ],
)
def test_run_tasks_no_retry_unless_failed_and_retryable(
    status, retryable, retries
):
    """Only FAILED + retryable results are retried, within the budget."""
    sleeps: list[float] = []
    task = FakeTask("a", _sequence((status, retryable, 1.0)))
    run = run_tasks([task], retries=retries, sleep=sleeps.append)
    assert run.results[0].status is status
    assert run.results[0].attempts == 1
    assert task.runs == 1
    assert sleeps == []


def test_run_tasks_fills_zero_duration_with_wall_time():
    """A task leaving duration at 0 gets the measured time."""

    def behaviour(task: FakeTask) -> TaskResult:
        # Longer than one poll interval, so the caller also polls idly.
        time.sleep(engine._POLL_SECONDS * 1.5)
        return task.result()

    run = run_tasks([FakeTask("a", behaviour)])
    assert engine._POLL_SECONDS <= run.results[0].duration < TIMEOUT


def test_run_tasks_isolates_exceptions():
    """An exception in one task becomes FAILED and others still run."""

    def broken(task: FakeTask) -> TaskResult:
        raise RuntimeError("boom")

    bad = FakeTask("bad", broken, row=7, environment=Environment.TEST)
    good = FakeTask("good")
    sleeps: list[float] = []
    run = run_tasks([bad, good], retries=3, sleep=sleeps.append)
    failed, ok = run.results
    assert failed.status is Status.FAILED
    assert failed.errors == ["Unexpected error: RuntimeError: boom"]
    assert failed.retryable is False
    assert (failed.alias, failed.object_type, failed.row) == (
        "bad",
        "reads",
        7,
    )
    assert failed.environment is Environment.TEST
    assert failed.duration > 0
    assert bad.runs == 1
    assert sleeps == []
    assert ok.status is Status.VALIDATED


@pytest.mark.parametrize("row", [True, "5", 3.0, None])
def test_run_tasks_ignores_non_integer_row(row):
    """Only an integer ``row`` attribute is copied to engine results."""

    def broken(task: FakeTask) -> TaskResult:
        raise ValueError("x")

    run = run_tasks([FakeTask("a", broken, row=row, environment="test")])
    assert run.results[0].row is None
    assert run.results[0].environment is None


def _interrupt_on_first(calls: list[str]):
    def callback(item) -> None:
        calls.append(item.alias)
        if len(calls) == 1:
            raise KeyboardInterrupt

    return callback


def _check_interrupted(run: EngineRun, tasks: list[FakeTask]) -> None:
    assert run.interrupted is True
    assert [r.alias for r in run.results] == [t.alias for t in tasks]
    for task, result in zip(tasks, run.results, strict=True):
        if task.runs == 0:
            assert result.status is Status.CANCELLED
            assert result.attempts == 0
            assert result.notes == [engine._NOT_STARTED_NOTE]
            assert result.row == task.row
            assert result.environment == task.environment
        else:
            assert task.cancel_calls >= 1 or task.alias == "fast"


def test_run_tasks_interrupt_from_on_result():
    """Ctrl-C cancels running tasks, skips queued ones and returns."""
    tasks = [FakeTask("fast")] + [
        FakeTask(
            f"slow{i}", _until_cancelled, row=i, environment=Environment.TEST
        )
        for i in range(5)
    ]
    calls: list[str] = []
    run = run_tasks(tasks, jobs=3, on_result=_interrupt_on_first(calls))
    _check_interrupted(run, tasks)
    assert run.results[0].status is Status.VALIDATED
    assert all(r.status is Status.CANCELLED for r in run.results[1:])
    assert tasks[1].runs == tasks[2].runs == 1
    assert sum(task.runs for task in tasks) <= 4
    assert sorted(calls) == sorted(t.alias for t in tasks)


def test_run_tasks_interrupt_from_on_start():
    """An interrupt raised while handling a start is handled the same."""
    tasks = [FakeTask(f"t{i}", _until_cancelled) for i in range(4)]
    calls: list[str] = []
    results: list[str] = []
    run = run_tasks(
        tasks,
        jobs=2,
        on_start=_interrupt_on_first(calls),
        on_result=lambda r: results.append(r.alias),
    )
    _check_interrupted(run, tasks)
    assert all(r.status is Status.CANCELLED for r in run.results)
    assert len(calls) == 1
    assert sorted(results) == ["t0", "t1", "t2", "t3"]


def test_run_tasks_interrupt_stops_retries_promptly():
    """An interrupt during the default backoff wait ends it at once."""
    first_attempt = threading.Event()

    def flaky(task: FakeTask) -> TaskResult:
        first_attempt.set()
        return task.result(Status.FAILED, retryable=True, errors=["net"])

    def trigger(task: FakeTask) -> TaskResult:
        assert first_attempt.wait(TIMEOUT)
        return task.result()

    flaky_task = FakeTask("flaky", flaky)
    calls: list[str] = []
    start = time.monotonic()
    run = run_tasks(
        [flaky_task, FakeTask("trigger", trigger)],
        jobs=2,
        retries=3,
        backoff=60.0,
        on_result=_interrupt_on_first(calls),
    )
    assert time.monotonic() - start < TIMEOUT
    assert run.interrupted is True
    result = run.results[0]
    assert result.status is Status.FAILED
    assert result.errors == ["net"]
    assert result.notes == [engine._NOT_RETRIED_NOTE]
    assert flaky_task.runs == 1


def test_run_tasks_interrupt_with_custom_sleep_skips_retry():
    """A retry whose custom wait ends after an interrupt is abandoned."""
    waiting = threading.Event()
    release = threading.Event()

    def sleep(seconds: float) -> None:
        waiting.set()
        assert release.wait(TIMEOUT)

    def trigger(task: FakeTask) -> TaskResult:
        assert waiting.wait(TIMEOUT)
        return task.result()

    flaky = FakeTask("flaky", _sequence((Status.FAILED, True, 1.0)))

    def on_result(result: TaskResult) -> None:
        if result.alias == "trigger":
            release.set()
            raise KeyboardInterrupt

    run = run_tasks(
        [flaky, FakeTask("trigger", trigger)],
        jobs=2,
        retries=1,
        sleep=sleep,
        on_result=on_result,
    )
    assert run.interrupted is True
    assert run.results[0].notes == [engine._NOT_RETRIED_NOTE]
    assert flaky.runs == 1


def test_run_tasks_repeated_interrupts_keep_waiting():
    """Further Ctrl-C while draining re-cancels but still waits."""
    tasks = [FakeTask(f"t{i}", _until_cancelled) for i in range(3)]
    tasks.insert(0, FakeTask("fast"))
    calls: list[str] = []

    def on_result(result: TaskResult) -> None:
        calls.append(result.alias)
        raise KeyboardInterrupt

    run = run_tasks(tasks, jobs=4, on_result=on_result)
    assert run.interrupted is True
    assert [r.status for r in run.results] == [
        Status.VALIDATED,
        Status.CANCELLED,
        Status.CANCELLED,
        Status.CANCELLED,
    ]
    assert sorted(calls) == ["fast", "t0", "t1", "t2"]
    assert max(task.cancel_calls for task in tasks) >= 2


def test_run_tasks_callback_error_cancels_and_reraises():
    """A bug in a callback cancels the run and is re-raised."""
    tasks = [FakeTask("fast")] + [
        FakeTask(f"t{i}", _until_cancelled) for i in range(3)
    ]
    calls: list[str] = []

    def on_result(result: TaskResult) -> None:
        calls.append(result.alias)
        raise ValueError("callback bug")

    with pytest.raises(ValueError, match="callback bug"):
        run_tasks(tasks, jobs=2, on_result=on_result)
    assert calls[0] == "fast"
    assert len(calls) == 2
    assert all(t.cancel_calls >= 1 for t in tasks[1:] if t.runs)


def test_run_tasks_ignores_errors_from_cancel():
    """A task whose cancel() raises does not break the interruption."""

    class BadCancel(FakeTask):
        def cancel(self) -> None:
            super().cancel()
            raise RuntimeError("cannot cancel")

    bad_running = threading.Event()

    def bad_run(task: FakeTask) -> TaskResult:
        bad_running.set()
        return _until_cancelled(task)

    def fast_run(task: FakeTask) -> TaskResult:
        assert bad_running.wait(TIMEOUT)
        return task.result()

    bad = BadCancel("bad", bad_run)
    tasks = [FakeTask("fast", fast_run), bad]
    calls: list[str] = []
    run = run_tasks(tasks, jobs=2, on_result=_interrupt_on_first(calls))
    assert run.interrupted is True
    assert bad.cancel_calls == 1
    assert run.results[1].status is Status.CANCELLED


def test_cancel_leaves_uncancellable_queued_task_to_its_worker():
    """A queued task whose future cannot be cancelled gets no result yet."""

    class RunningFuture:
        def cancel(self) -> bool:
            return False

    tasks = [FakeTask("a"), FakeTask("b")]
    runner = engine._Runner(tasks, retries=0, backoff=0.0, sleep=time.sleep)
    results: list[TaskResult | None] = [None, None]
    engine._cancel(runner, [RunningFuture()], results)
    assert results[0] is None
    assert results[1].status is Status.CANCELLED
    runner.work(0)
    message = runner.messages.get_nowait()
    assert message.result.status is Status.CANCELLED
    assert tasks[0].runs == 0


def test_run_tasks_interrupt_while_submitting(monkeypatch):
    """An interrupt before all tasks are queued marks the rest CANCELLED."""
    original = engine.ThreadPoolExecutor

    class Flaky(original):
        calls = 0

        def submit(self, fn, /, *args, **kwargs):
            Flaky.calls += 1
            if Flaky.calls == 2:
                raise KeyboardInterrupt
            return super().submit(fn, *args, **kwargs)

    monkeypatch.setattr(engine, "ThreadPoolExecutor", Flaky)
    tasks = [FakeTask(f"t{i}") for i in range(3)]
    run = run_tasks(tasks, jobs=1)
    assert run.interrupted is True
    assert [r.status for r in run.results][1:] == [Status.CANCELLED] * 2
    assert tasks[1].runs == tasks[2].runs == 0


@pytest.mark.skipif(
    not hasattr(signal, "raise_signal"), reason="needs signal.raise_signal"
)
def test_run_tasks_real_sigint():
    """A real SIGINT reaches the engine as KeyboardInterrupt and is handled."""
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:

        def send_sigint(task: FakeTask) -> TaskResult:
            signal.raise_signal(signal.SIGINT)
            return _until_cancelled(task)

        tasks = [FakeTask("a", send_sigint), FakeTask("b", _until_cancelled)]
        tasks += [FakeTask(f"q{i}") for i in range(3)]
        run = run_tasks(tasks, jobs=2)
    finally:
        signal.signal(signal.SIGINT, previous)
    assert run.interrupted is True
    assert run.results[0].status is Status.CANCELLED
    assert tasks[0].cancel_calls >= 1


def test_worker_reports_cancelled_when_stopped():
    """A worker that starts after the stop flag never runs its task."""
    task = FakeTask("a")
    runner = engine._Runner([task], retries=0, backoff=0.0, sleep=time.sleep)
    assert runner.interrupt() == set()
    runner.work(0)
    message = runner.messages.get_nowait()
    assert isinstance(message, engine._Finished)
    assert message.result.status is Status.CANCELLED
    assert task.runs == 0


def test_drain_ignores_start_messages_and_waits():
    """Draining skips start messages and waits for the rest."""
    tasks = [FakeTask("a"), FakeTask("b")]
    runner = engine._Runner(tasks, retries=0, backoff=0.0, sleep=time.sleep)
    runner.messages.put(engine._Started(1))
    results: list[TaskResult | None] = [tasks[0].result(), None]
    seen: list[str] = []

    def finish_later() -> None:
        time.sleep(engine._POLL_SECONDS * 1.5)
        runner.messages.put(engine._Finished(1, tasks[1].result()))

    thread = threading.Thread(target=finish_later)
    thread.start()
    engine._drain(runner, results, {0}, lambda r: seen.append(r.alias))
    thread.join()
    assert seen == ["b"]
    assert results[1] is not None


def test_attempts_no_retry_once_stopped():
    """A retryable failure after the stop flag is not retried or waited."""
    sleeps: list[float] = []
    task = FakeTask("a", _sequence((Status.FAILED, True, 1.0)))
    runner = engine._Runner(
        [task], retries=3, backoff=1.0, sleep=sleeps.append
    )
    runner.interrupt()
    result = runner._attempts(task)
    assert result.notes == [engine._NOT_RETRIED_NOTE]
    assert sleeps == []
    assert task.runs == 1


class _Gate:
    """Lets a "fast" task finish only once ``count`` slow tasks run."""

    def __init__(self, count: int) -> None:
        self.semaphore = threading.Semaphore(0)
        self.count = count

    def slow(self, task: FakeTask) -> TaskResult:
        self.semaphore.release()
        return _until_cancelled(task)

    def fast(self, task: FakeTask) -> TaskResult:
        for _ in range(self.count):
            assert self.semaphore.acquire(timeout=TIMEOUT)
        return task.result()


def _all_reported_once(tasks: list[FakeTask], calls: list[str]) -> None:
    assert sorted(calls) == sorted(task.alias for task in tasks)


def test_run_tasks_cancel_raising_interrupt_still_cancels_others():
    """A cancel() raising KeyboardInterrupt does not stop the shutdown."""

    class InterruptingCancel(FakeTask):
        def cancel(self) -> None:
            self.cancel_calls += 1
            self.cancelled.set()
            raise KeyboardInterrupt

    gate = _Gate(3)
    first = InterruptingCancel("first", gate.slow)
    others = [FakeTask(f"t{i}", gate.slow) for i in range(2)]
    tasks = [FakeTask("fast", gate.fast), first, *others]
    calls: list[str] = []
    run = run_tasks(tasks, jobs=4, on_result=_interrupt_on_first(calls))
    assert run.interrupted is True
    assert [r.status for r in run.results][1:] == [Status.CANCELLED] * 3
    assert all(task.cancel_calls >= 1 for task in others)
    _all_reported_once(tasks, calls)


def test_run_tasks_cancel_interrupted_before_acting_is_resent():
    """If cancel() is interrupted before acting, it is sent again."""

    class LateCancel(FakeTask):
        def cancel(self) -> None:
            self.cancel_calls += 1
            if self.cancel_calls == 1:
                raise KeyboardInterrupt
            self.cancelled.set()

    gate = _Gate(2)
    late = LateCancel("late", gate.slow)
    tasks = [FakeTask("fast", gate.fast), late, FakeTask("t", gate.slow)]
    calls: list[str] = []
    run = run_tasks(tasks, jobs=3, on_result=_interrupt_on_first(calls))
    assert run.interrupted is True
    assert run.results[1].status is Status.CANCELLED
    assert late.cancel_calls >= 2
    assert tasks[2].cancel_calls >= 1
    _all_reported_once(tasks, calls)


def _fail_first_call(monkeypatch, name: str, before: bool):
    """Patch engine.<name> to raise KeyboardInterrupt on its first call."""
    original = getattr(engine, name)
    state = {"calls": 0}

    def patched(*args, **kwargs):
        state["calls"] += 1
        if state["calls"] == 1:
            if not before:
                original(*args, **kwargs)
            raise KeyboardInterrupt
        return original(*args, **kwargs)

    monkeypatch.setattr(engine, name, patched)
    return state


@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize("step", ["_cancel", "_drain", "_cancel_running"])
def test_run_tasks_interrupt_inside_shutdown_step(monkeypatch, step, before):
    """An interrupt inside any shutdown step resumes the shutdown."""
    state = _fail_first_call(monkeypatch, step, before)
    tasks = [FakeTask("fast")] + [
        FakeTask(f"t{i}", _until_cancelled) for i in range(4)
    ]
    calls: list[str] = []
    run = run_tasks(tasks, jobs=3, on_result=_interrupt_on_first(calls))
    assert state["calls"] >= 2
    _check_interrupted(run, tasks)
    assert all(r.status is Status.CANCELLED for r in run.results[1:])
    assert all(t.cancel_calls >= 1 for t in tasks[1:] if t.runs)
    _all_reported_once(tasks, calls)


def test_run_tasks_interrupt_after_last_result(monkeypatch):
    """An interrupt once every result is in still returns normally."""
    _fail_first_call(monkeypatch, "_collect", before=False)
    tasks = [FakeTask(f"t{i}") for i in range(3)]
    calls: list[str] = []
    run = run_tasks(tasks, jobs=2, on_result=lambda r: calls.append(r.alias))
    assert run.interrupted is True
    assert all(r.status is Status.VALIDATED for r in run.results)
    _all_reported_once(tasks, calls)


def test_run_tasks_interrupt_during_pool_shutdown(monkeypatch):
    """An interrupt while shutting the pool down still returns."""
    original = engine.ThreadPoolExecutor

    class Slow(original):
        calls = 0

        def shutdown(self, *args, **kwargs):
            Slow.calls += 1
            if Slow.calls == 1:
                raise KeyboardInterrupt
            return super().shutdown(*args, **kwargs)

    monkeypatch.setattr(engine, "ThreadPoolExecutor", Slow)
    run = run_tasks([FakeTask("a"), FakeTask("b")], jobs=2)
    assert Slow.calls == 2
    assert run.interrupted is True
    assert [r.status for r in run.results] == [Status.VALIDATED] * 2


def test_run_tasks_internal_error_while_interrupted(monkeypatch):
    """A bug in the shutdown itself propagates instead of looping."""

    def broken(*args, **kwargs):
        raise RuntimeError("internal")

    monkeypatch.setattr(engine, "_drain", broken)
    calls: list[str] = []
    with pytest.raises(RuntimeError, match="internal"):
        run_tasks(
            [FakeTask("a"), FakeTask("b")],
            jobs=1,
            on_result=_interrupt_on_first(calls),
        )


@pytest.fixture
def default_sigint():
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, previous)


def test_run_tasks_real_sigint_after_last_result(default_sigint):
    """A real Ctrl-C after the last result gives interrupted=True."""
    tasks = [FakeTask("a"), FakeTask("b")]
    calls: list[str] = []

    def on_result(result: TaskResult) -> None:
        calls.append(result.alias)
        if len(calls) == len(tasks):
            signal.raise_signal(signal.SIGINT)

    run = run_tasks(tasks, jobs=2, on_result=on_result)
    assert run.interrupted is True
    assert all(r.status is Status.VALIDATED for r in run.results)
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_run_tasks_repeated_real_sigint_resends_cancel(default_sigint):
    """A second real Ctrl-C while draining re-sends cancel()."""

    def send_twice(task: FakeTask) -> TaskResult:
        signal.raise_signal(signal.SIGINT)
        assert task.cancelled.wait(TIMEOUT)
        task.cancelled.clear()
        signal.raise_signal(signal.SIGINT)
        assert task.cancelled.wait(TIMEOUT)
        return task.result(Status.CANCELLED)

    task = FakeTask("a", send_twice)
    run = run_tasks([task], jobs=1)
    assert run.interrupted is True
    assert task.cancel_calls >= 2
    assert run.results[0].status is Status.CANCELLED


def test_run_tasks_leaves_custom_sigint_handler(monkeypatch):
    """A caller's own SIGINT handler is not replaced."""
    seen: list[int] = []

    def handler(signum, frame):
        seen.append(signum)

    previous = signal.signal(signal.SIGINT, handler)
    try:

        def send(task: FakeTask) -> TaskResult:
            signal.raise_signal(signal.SIGINT)
            return task.result()

        run = run_tasks([FakeTask("a", send)])
        current = signal.getsignal(signal.SIGINT)
    finally:
        signal.signal(signal.SIGINT, previous)
    assert seen == [signal.SIGINT]
    assert current is handler
    assert run.interrupted is False


def test_run_tasks_outside_main_thread():
    """The engine works from a non-main thread without touching signals."""
    box: list[EngineRun] = []
    thread = threading.Thread(
        target=lambda: box.append(run_tasks([FakeTask("a")]))
    )
    thread.start()
    thread.join(TIMEOUT)
    assert box[0].results[0].status is Status.VALIDATED
