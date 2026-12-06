from __future__ import annotations
import asyncio
import contextlib
import functools
import gc
import inspect
import io
import json
import os
import pickle
import subprocess
import sys
import sysconfig
import textwrap
import time
import types
from pathlib import Path
from tempfile import TemporaryDirectory
import pytest
from ubelt import ChDir
from line_profiler import _line_profiler, LineProfiler, LineStats


def f(x):
    """A docstring."""
    y = x + 10
    return y


def g(x):
    y = yield x + 10
    yield y + 20


async def ag(delay, start=()):
    i = 0
    for x in start:
        yield i
        i += x
    while True:
        received = await asyncio.sleep(delay, (yield i))
        if received is None:
            return
        i += received


def get_profiling_tool_name():
    return sys.monitoring.get_tool(sys.monitoring.PROFILER_ID)


def strip(s):
    return textwrap.dedent(s).strip('\n')


def get_prof_stats(prof, name='prof', **kwargs):
    with io.StringIO() as sio:
        prof.print_stats(sio, **kwargs)
        output = sio.getvalue()
        print(f'@{name}:', textwrap.indent(output, '  '), sep='\n\n')
    return output


class check_timings_and_mem:
    """
    Verify that:
    - The profiler starts without timing data and ends with some.
    - We don't leak reference counts for code objects (which are
      retrieved with a C function in the Cython code).
    """

    def __init__(
        self, prof, *, check_timings=True, check_ref_counts=True, gc=False
    ):
        self.prof = prof
        self.check_timings = bool(check_timings)
        self.check_ref_counts = bool(check_ref_counts)
        self.ref_counts = None
        # Sometimes the garbage collector seem to need extra help;
        # in those cases, explicitly garbage-collect
        self.gc = gc

    def __enter__(self):
        self._check_timings_enter()
        self._check_ref_counts_enter()
        return self.prof

    def __exit__(self, *_, **__):
        self._check_timings_exit()
        self._check_ref_counts_exit()

    def _check_timings_enter(self):
        if not self.check_timings:
            return
        timings = self.timings
        assert not any(timings.values()), (
            f'Expected no timing entries, got {timings!r}'
        )

    def _check_timings_exit(self):
        if not self.check_timings:
            return
        timings = self.timings
        assert any(timings.values()), (
            f'Expected timing entries, got {timings!r}'
        )

    def _check_ref_counts_enter(self):
        if not self.check_ref_counts:
            return
        self.ref_counts = self.get_ref_counts()

    def _check_ref_counts_exit(self):
        if not self.check_ref_counts:
            return
        assert self.ref_counts is not None
        for key, count in self.get_ref_counts().items():
            try:
                referrers = repr(
                    gc.get_referrers(
                        *(
                            code
                            for code in self.prof.code_hash_map
                            if code.co_name == key
                        )
                    )
                )
                msg = (
                    f'{key}(): '
                    f'ref count {self.ref_counts[key]} -> {count} '
                    f'(referrers: {referrers})'
                )
                if self.ref_counts[key] == count:
                    print(msg)
                else:
                    raise AssertionError(msg)
            except KeyError:
                pass

    def get_ref_counts(self):
        if self.gc:
            gc.collect()
        results = {}
        for code in self.prof.code_hash_map:
            # Note: use the name as the key to avoid messing with the
            # ref count
            key = code.co_name
            results[key] = results.get(key, 0) + sys.getrefcount(code)
        return results

    @property
    def timings(self):
        return self.prof.get_stats().timings


def test_init():
    lp = LineProfiler()
    assert lp.functions == []
    assert lp.code_map == {}
    lp = LineProfiler(f)
    assert lp.functions == [f]
    assert lp.code_map == {f.__code__: {}}
    lp = LineProfiler(f, g)
    assert lp.functions == [f, g]
    assert lp.code_map == {
        f.__code__: {},
        g.__code__: {},
    }


def test_last_time():
    """
    Test that `LineProfiler.c_last_time` and `LineProfiler.last_time`
    are consistent.
    """
    prof = LineProfiler()
    with pytest.raises(KeyError, match='[Nn]o profiling data'):
        prof.c_last_time

    def get_last_time(prof, *, c=False):
        try:
            return getattr(prof, 'c_last_time' if c else 'last_time')
        except KeyError:
            return {}

    @prof
    def func():
        return (get_last_time(prof, c=True).copy(), get_last_time(prof).copy())

    # These are always empty outside a profiling context
    # (hence the need of the above function to capture the transient
    # values)
    assert not get_last_time(prof, c=True)
    assert not get_last_time(prof)
    # Inside `func()`, both should get an entry therefor
    clt, lt = func()
    assert not get_last_time(prof, c=True)
    assert not get_last_time(prof)
    assert set(clt) == {hash(func.__wrapped__.__code__.co_code)}
    assert set(lt) == {func.__wrapped__.__code__}


@pytest.fixture(params=['legacy', 'sys.monitoring'])
def tracing_core(request, monkeypatch):
    """
    Run the test with both the legacy trace system and sys.monitoring
    """
    use_legacy = request.param == 'legacy'
    if not (use_legacy or hasattr(sys, 'monitoring')):
        pytest.skip('no sys.monitoring in version '
                    f'{".".join(str(v) for v in sys.version_info[:2])}')
    monkeypatch.setattr(_line_profiler, 'USE_LEGACY_TRACE', use_legacy)
    return request.param


@pytest.fixture
def no_wrap_trace():
    """
    Run the test with `wrap_trace` false (which, being shared by all the
    profilers, would otherwise be inherited from the tests run before, or
    from `LINE_PROFILER_WRAP_TRACE`), restoring it afterwards.
    """
    prof = LineProfiler()
    wrap_trace = prof.wrap_trace
    prof.wrap_trace = False
    try:
        yield
    finally:
        prof.wrap_trace = wrap_trace


class _Sleeper:
    """
    Sleep for multiples of delay, tallying (by tag) how long it
    actually took, since time.sleep() can be much shorter or
    longer than requested depending on the platform.
    """
    def __init__(self, delay):
        self.delay = delay
        self.slept = {}

    def __call__(self, tag, factor=1):
        start = time.perf_counter()
        time.sleep(self.delay * factor)
        duration = time.perf_counter() - start
        self.slept[tag] = self.slept.get(tag, 0) + duration


def get_tagged_line_stats(prof, func):
    func = inspect.unwrap(func)
    code = func.__code__
    lines, first_lineno = inspect.getsourcelines(func)
    tags = {first_lineno + i: line.rsplit('# ', 1)[1].strip()
            for i, line in enumerate(lines) if '# ' in line}
    stats = prof.get_stats()
    (timings,) = [
        timings for (filename, lineno, _), timings in stats.timings.items()
        if (filename, lineno) == (code.co_filename, code.co_firstlineno)]
    line_stats = dict.fromkeys(tags.values(), (0, 0.))
    for lineno, nhits, line_time in timings:
        if lineno in tags:
            line_stats[tags[lineno]] = (nhits, line_time * stats.unit)
    total_time = sum(line_time for *_, line_time in timings) * stats.unit
    return line_stats, total_time


def test_recursive_call_timing(tracing_core):
    """
    Test that a line making a recursive call is timed like any other line
    with a call in it, i.e. its time includes that of the call (the
    records of the inner calls used to overwrite those of the outer ones,
    so that the time was lost). Thanks to @notEvil for finding this bug in 2023!
    """
    prof = LineProfiler()
    delay = .01
    call_durations = []

    def timed_recurse(n):
        # this is not profiled, it just measures how long the recursive call 
        # takes since time.sleep() can be quite a bit shorter or longer than
        # requested depending on the platform
        start = time.perf_counter()
        recurse(n)
        call_durations.append(time.perf_counter() - start)

    @prof
    def recurse(n):
        if not n:
            return
        time.sleep(delay)
        timed_recurse(n - 1)

    recurse(3)
    stats = prof.get_stats()
    (timings,) = stats.timings.values()
    *_, (_, sleep_nhits, sleep_time), (_, call_nhits, call_time) = timings
    assert sleep_nhits == call_nhits == 3
    assert len(call_durations) == 3
    # the time of the line making the recursive calls should include all
    # of them (whereas it used to be lost), so we allow for some slack
    # between the profiler's timer and time.perf_counter()
    assert call_time * stats.unit >= .9 * sum(call_durations)


def test_interleaved_generator_timing(tracing_core):
    """
    Test that interleaved executions of the same generator function are
    timed separately, and that the time they spend suspended isn't
    charged to any of their lines.
    """
    prof = LineProfiler()
    sleep = _Sleeper(.01)
    idle = 5

    @prof
    def gen():
        sleep('first')  # first
        yield 1  # yield 1
        sleep('second')  # second
        yield 2  # yield 2

    with prof:
        a, b = gen(), gen()
        for expected in 1, 2:
            for g in a, b:
                assert next(g) == expected
                assert not prof.c_last_time
                sleep('idle', idle)
        for g in a, b:
            assert list(g) == []
        assert not prof.c_last_time

    line_stats, total_time = get_tagged_line_stats(prof, gen)
    assert {tag: nhits for tag, (nhits, _) in line_stats.items()} == {
        'first': 2, 'yield 1': 2, 'second': 2, 'yield 2': 2}
    for tag in 'first', 'second':
        assert line_stats[tag][1] >= .9 * sleep.slept[tag]
    slept = sleep.slept['first'] + sleep.slept['second']
    assert total_time < slept + .5 * idle * sleep.delay


def test_exception_frame_timing(tracing_core):
    """
    Test that frames exited by an exception (raised in the frame itself
    or propagated from a callee) leave no records behind, even when
    calls alternate with ones of the same depth (so that their frames
    are likely to reuse the same addresses) exiting normally.
    """
    prof = LineProfiler()
    sleep = _Sleeper(.01)
    idle = 5

    class MyException(Exception):
        pass

    @prof
    def inner(fail):
        sleep('inner')  # inner: sleep
        if fail:  # inner: check
            raise MyException  # inner: raise
        return 1  # inner: return

    @prof
    def outer(fail):
        result = inner(fail)  # outer: call
        return result  # outer: return

    with prof:
        for _ in range(3):
            with pytest.raises(MyException):
                outer(True)
            assert not prof.c_last_time
            sleep('idle', idle)
            assert outer(False) == 1
            assert not prof.c_last_time
            sleep('idle', idle)

    inner_stats, inner_total = get_tagged_line_stats(prof, inner)
    outer_stats, outer_total = get_tagged_line_stats(prof, outer)
    assert {tag: nhits for tag, (nhits, _) in inner_stats.items()} == {
        'inner: sleep': 6, 'inner: check': 6,
        'inner: raise': 3, 'inner: return': 3}
    assert {tag: nhits for tag, (nhits, _) in outer_stats.items()} == {
        'outer: call': 6, 'outer: return': 3}
    for line_stats, tag in [(inner_stats, 'inner: sleep'),
                            (outer_stats, 'outer: call')]:
        assert line_stats[tag][1] >= .9 * sleep.slept['inner']
    for total_time in inner_total, outer_total:
        assert total_time < sleep.slept['inner'] + .5 * idle * sleep.delay


def test_abandoned_generator_and_coroutine_timing(tracing_core):
    """
    Test that generators which are closed or garbage-collected, and
    coroutines which are cancelled, while suspended are timed correctly
    and leave no records behind.
    """
    prof = LineProfiler()
    sleep = _Sleeper(.01)
    idle = 5

    @prof
    def gen():
        try:
            yield 1  # gen: yield
            yield 2  # gen: unreached
        finally:
            sleep('gen')  # gen: cleanup

    @prof
    async def coro():
        try:
            await asyncio.sleep(60)  # coro: await
        finally:
            sleep('coro')  # coro: cleanup

    async def cancel_coro():
        task = asyncio.ensure_future(coro())
        await asyncio.sleep(0)  # Let `coro()` start and suspend
        assert not prof.c_last_time
        sleep('idle', idle)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with prof:
        g = gen()
        assert next(g) == 1
        assert not prof.c_last_time
        sleep('idle', idle)
        g.close()
        assert not prof.c_last_time
        g = gen()
        assert next(g) == 1
        sleep('idle', idle)
        del g  # finalized right away by refcounting
        assert not prof.c_last_time
        asyncio.run(cancel_coro())
        assert not prof.c_last_time

    for func, n, tag in [(gen, 2, 'gen'), (coro, 1, 'coro')]:
        line_stats, total_time = get_tagged_line_stats(prof, func)
        assert line_stats[f'{tag}: cleanup'][0] == n
        assert line_stats[f'{tag}: cleanup'][1] >= .9 * sleep.slept[tag]
        assert total_time < sleep.slept[tag] + .5 * idle * sleep.delay
    assert get_tagged_line_stats(prof, gen)[0]['gen: unreached'][0] == 0


@pytest.mark.parametrize('exit_via', ['return', 'raise', 'propagate'])
def test_time_between_calls_not_recorded(tracing_core, exit_via):
    """
    Test that the time spent between calls to a profiled function isn't
    attributed to its lines (i.e. that the events of its frame exiting
    are always handled), whether it returns, raises, or lets an
    exception from a callee propagate.
    """
    prof = LineProfiler()
    delay = .02

    def fail():
        raise ValueError

    def func():
        if exit_via == 'raise':
            raise ValueError
        if exit_via == 'propagate':
            fail()
        return 1

    prof.add_function(func)
    # Note: don't use prof as a decorator, which would disable it (and
    # clear the timing records) after each call
    with prof:
        for _ in range(4):
            try:
                func()
            except ValueError:
                pass
            time.sleep(delay)
    stats = prof.get_stats()
    (timings,) = stats.timings.values()
    # Each line run is hit once per call
    assert {nhits for _, nhits, _ in timings} == {4}
    assert sum(t for _, _, t in timings) * stats.unit < delay


def test_last_time_per_thread(tracing_core):
    """
    Test that `LineProfiler.c_last_time` only gives a mapping on the
    threads which have run profiled code (or disabled the profiler), and
    still does after the records of the frames which ran it are dropped
    on their exit.
    """
    import threading

    def func():
        return 1

    def get_last_time():
        try:
            return prof.c_last_time
        except KeyError:
            return None

    def worker():
        prof.enable()
        try:
            last_times.append(get_last_time())
            func()
            last_times.append(get_last_time())
        finally:
            prof.disable()

    prof = LineProfiler(func)
    last_times = []
    with prof:
        func()
        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        assert get_last_time() == {}
    assert last_times == [None, {}]


def test_code_extra_slots_exhausted(tracing_core):
    """
    Test that profiling still works (with a warning) when all the
    scratch slots on code objects (see PEP 523), on which the trace
    callbacks cache information about the code, have been taken by other
    extensions before line_profiler is imported.
    """
    # The subprocess uses the same interpreter, so check here whether it
    # can take the slots via the C API
    ctypes = pytest.importorskip('ctypes')
    if ctypes.pythonapi is None:
        pytest.skip('ctypes.pythonapi unavailable')
    script = textwrap.dedent('''
    import ctypes
    import warnings

    api = ctypes.pythonapi
    try:  # Python 3.12+
        request_index = api.PyUnstable_Eval_RequestCodeExtraIndex
    except AttributeError:
        request_index = api._PyEval_RequestCodeExtraIndex
    request_index.argtypes = [ctypes.c_void_p]
    request_index.restype = ctypes.c_ssize_t
    while request_index(None) >= 0:
        pass

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter('always')
        from line_profiler import LineProfiler
    assert any('scratch slots' in str(w.message) for w in record), record

    def func(n):
        total = 0
        for i in range(n):
            total += i
        return total

    prof = LineProfiler(func)
    with prof:
        assert func(10) == 45
    (timings,) = prof.get_stats().timings.values()
    assert {lineno: nhits for lineno, nhits, _ in timings} == {
        func.__code__.co_firstlineno + 1: 1,
        func.__code__.co_firstlineno + 2: 11,
        func.__code__.co_firstlineno + 3: 10,
        func.__code__.co_firstlineno + 4: 1,
    }, timings
    ''')
    env = {**os.environ, 'LINE_PROFILER_CORE': tracing_core}
    proc = subprocess.run([sys.executable, '-c', script], env=env,
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_enable_disable():
    lp = LineProfiler()
    assert lp.enable_count == 0
    lp.enable_by_count()
    assert lp.enable_count == 1
    lp.enable_by_count()
    assert lp.enable_count == 2
    lp.disable_by_count()
    assert lp.enable_count == 1
    lp.disable_by_count()
    assert lp.enable_count == 0
    assert lp.last_time == {}
    lp.disable_by_count()
    assert lp.enable_count == 0

    with lp:
        assert lp.enable_count == 1
        with lp:
            assert lp.enable_count == 2
        assert lp.enable_count == 1
    assert lp.enable_count == 0
    assert lp.last_time == {}

    with pytest.raises(RuntimeError):
        assert lp.enable_count == 0
        with lp:
            assert lp.enable_count == 1
            raise RuntimeError()
    assert lp.enable_count == 0
    assert lp.last_time == {}


def test_double_decoration():
    """
    Test that wrapping the same function twice does not result in
    spurious profiling entries.
    """
    profile = LineProfiler()
    f_wrapped = profile(f)
    f_double_wrapped = profile(f_wrapped)
    assert f_double_wrapped is f_wrapped

    with check_timings_and_mem(profile):
        assert profile.enable_count == 0
        value = f_wrapped(10)
        assert profile.enable_count == 0
        assert value == f(10)

    assert len(profile.get_stats().timings) == 1


def test_function_decorator():
    """
    Test for `LineProfiler.wrap_function()`.
    """
    profile = LineProfiler()
    f_wrapped = profile(f)
    assert f in profile.functions
    assert f_wrapped.__name__ == 'f'

    with check_timings_and_mem(profile):
        assert profile.enable_count == 0
        value = f_wrapped(10)
        assert profile.enable_count == 0
        assert value == f(10)


def test_gen_decorator():
    """
    Test for `LineProfiler.wrap_generator()`.
    """
    profile = LineProfiler()
    g_wrapped = profile(g)
    assert inspect.isgeneratorfunction(g_wrapped)
    assert g in profile.functions
    assert g_wrapped.__name__ == 'g'

    with check_timings_and_mem(profile):
        assert profile.enable_count == 0
        i = g_wrapped(10)
        assert profile.enable_count == 0
        assert next(i) == 20
        assert profile.enable_count == 0
        assert i.send(30) == 50
        assert profile.enable_count == 0
        with pytest.raises(StopIteration):
            next(i)
        assert profile.enable_count == 0


def test_coroutine_decorator():
    """
    Test for `LineProfiler.wrap_coroutine()`.
    """

    async def coro(delay=0.015625):
        return await asyncio.sleep(delay, 1)

    profile = LineProfiler()
    coro_wrapped = profile(coro)
    assert inspect.iscoroutinefunction(coro)
    assert coro in profile.functions

    with check_timings_and_mem(profile):
        assert profile.enable_count == 0
        assert asyncio.run(coro_wrapped()) == 1
        assert profile.enable_count == 0


@pytest.mark.parametrize('gc', [True, False])
def test_async_gen_decorator(gc):
    """
    Test for `LineProfiler.wrap_async_generator()`.
    """
    delay = 0.015625

    async def use_agen_complex(*args, delay=delay):
        results = []
        agen = ag_wrapped(delay)
        results.append(await agen.asend(None))  # Start the generator
        for send in args:
            with (
                pytest.raises(StopAsyncIteration)
                if send is None
                else contextlib.nullcontext()
            ):
                results.append(await agen.asend(send))
            if send is None:
                break
        return results

    async def use_agen_simple(*args, delay=delay):
        results = []
        async for i in ag_wrapped(delay, args):
            results.append(i)
        return results

    def has_refcount_bug():
        """
        Apparently 3.12 introduced a refcount bug involving async
        generators (CPython issue GH-100964), which is *finally*
        patched in CPython GitHub PR #141112.
        As such, we have to check the patch versions to determine
        whether refcount inconsistencies are to be expected;
        alternatively, inspect `test.test_generators.FinalizationTest`
        for the test method `.test_exhausted_generator_frame_cycle()`;
        but that seems even more fragile than checking the versions...
        """
        version = sys.version_info[:2]
        patch = sys.version_info[2]
        if version == (3, 12):  # 3.12.x all bugged
            return True
        if version == (3, 13):  # Fix backported to 3.13.12...
            return patch < 12
        if version == (3, 14):  # ... and 3.14.3
            return patch < 3
        return False

    profile = LineProfiler()
    ag_wrapped = profile(ag)
    xfail_refcount = has_refcount_bug() and not gc
    assert inspect.isasyncgenfunction(ag_wrapped)
    assert ag in profile.functions

    with check_timings_and_mem(profile):
        assert profile.enable_count == 0
        assert asyncio.run(use_agen_simple()) == [0]
        assert profile.enable_count == 0
        assert asyncio.run(use_agen_simple(1, 2, 3)) == [0, 1, 3, 6]
        assert profile.enable_count == 0
    with contextlib.ExitStack() as stack:
        if xfail_refcount:
            excinfo = stack.enter_context(
                pytest.raises(AssertionError, match=r'ag\(\): ref count')
            )
        stack.enter_context(
            check_timings_and_mem(profile, check_timings=False, gc=gc)
        )
        assert profile.enable_count == 0
        assert asyncio.run(use_agen_complex(1, 2, 3)) == [0, 1, 3, 6]
        assert profile.enable_count == 0
        assert asyncio.run(use_agen_complex(1, 2, 3, None, 4)) == [0, 1, 3, 6]
        assert profile.enable_count == 0
    if xfail_refcount:
        pytest.xfail(
            '\nsys.version={!r}..., gc={}:\n{}'.format(
                sys.version.strip().split()[0], gc, excinfo.getrepr(style='no')
            )
        )


def test_classmethod_decorator():
    """
    Test for `LineProfiler.wrap_classmethod()`.

    Notes
    -----
    This is testing for an edge case;
    for the best result, always use `@profile` as the innermost
    decorator, as auto-profile normally does.
    """
    profile = LineProfiler()

    class Object:
        @profile
        @classmethod
        def foo(cls) -> str:
            return cls.__name__ * 2

    assert isinstance(inspect.getattr_static(Object, 'foo'), classmethod)
    assert profile.enable_count == 0
    assert len(profile.functions) == 1
    assert Object.foo() == Object().foo() == 'ObjectObject'
    output = strip(get_prof_stats(profile, name='profile', summarize=True))
    # Check that we have profiled `Object.foo()`
    assert output.endswith('foo')
    (line,) = (line for line in output.splitlines() if line.endswith('* 2'))
    # Check that it has been run twice
    assert int(line.split()[1]) == 2
    assert profile.enable_count == 0


def test_staticmethod_decorator():
    """
    Test for `LineProfiler.wrap_staticmethod()`.

    Notes
    -----
    This is testing for an edge case;
    for the best result, always use `@profile` as the innermost
    decorator, as auto-profile normally does.
    """
    profile = LineProfiler()

    class Object:
        @profile
        @staticmethod
        def foo(x: int) -> int:
            return x * 2

    assert isinstance(inspect.getattr_static(Object, 'foo'), staticmethod)
    assert profile.enable_count == 0
    assert len(profile.functions) == 1
    assert Object.foo(3) == Object().foo(3) == 6
    output = strip(get_prof_stats(profile, name='profile', summarize=True))
    # Check that we have profiled `Object.foo()`
    assert output.endswith('foo')
    (line,) = (line for line in output.splitlines() if line.endswith('* 2'))
    # Check that it has been run twice
    assert int(line.split()[1]) == 2
    assert profile.enable_count == 0


def test_boundmethod_decorator():
    """
    Test for `LineProfiler.wrap_boundmethod()`.

    Notes
    -----
    This is testing for an edge case;
    for the best result, always use `@profile` as the innermost
    decorator, as auto-profile normally does.
    """
    profile = LineProfiler()

    class Object:
        def foo(self, x: int) -> int:
            return id(self) * x

    obj = Object()
    # Check that calls are aggregated
    profiled_foo_1 = profile(obj.foo)
    profiled_foo_2 = profile(obj.foo)
    assert isinstance(profiled_foo_1, types.MethodType)
    assert isinstance(profiled_foo_2, types.MethodType)
    assert profile.enable_count == 0
    # XXX: should we try do remove duplicates?
    assert profile.functions == [Object.foo, Object.foo]
    assert profiled_foo_1(2) == profiled_foo_2(2) == obj.foo(2) == id(obj) * 2
    output = strip(get_prof_stats(profile, name='profile', summarize=True))
    # Check that we have profiled `Object.foo()`
    assert output.endswith('foo')
    (line,) = (line for line in output.splitlines() if line.endswith('* x'))
    # Check that the wrapped methods has been run twice in total
    assert int(line.split()[1]) == 2
    assert profile.enable_count == 0


def test_partialmethod_decorator():
    """
    Test for `LineProfiler.wrap_partialmethod()`

    Notes
    -----
    This is testing for an edge case;
    for the best result, always use `@profile` as the innermost
    decorator in a function definition, as auto-profile normally does.
    """
    profile = LineProfiler()

    class Object:
        def foo(self, x: int) -> int:
            return id(self) * x

        bar = profile(functools.partialmethod(foo, 1))

    assert isinstance(
        inspect.getattr_static(Object, 'bar'), functools.partialmethod
    )
    obj = Object()
    assert profile.enable_count == 0
    assert profile.functions == [Object.foo]
    assert obj.foo(1) == obj.bar() == id(obj)
    output = strip(get_prof_stats(profile, name='profile', summarize=True))
    # Check that we have profiled `Object.foo()` (via `.bar()`)
    assert output.endswith('foo')
    (line,) = (line for line in output.splitlines() if line.endswith('* x'))
    # Check that the wrapped method has been run once
    assert int(line.split()[1]) == 1
    assert profile.enable_count == 0


def test_partial_decorator() -> None:
    """
    Test for `LineProfiler.wrap_partial()`.

    Notes
    -----
    This is testing for an edge case;
    for the best result, always use `@profile` as the innermost
    decorator, as auto-profile normally does.
    """
    profile = LineProfiler()

    def foo(x: int, y: int) -> int:
        return x + y

    bar = functools.partial(foo, 2)
    profiled_bar_1 = profile(bar)
    profiled_bar_2 = profile(bar)
    assert isinstance(profiled_bar_1, functools.partial)
    assert isinstance(profiled_bar_2, functools.partial)
    assert profile.enable_count == 0
    # XXX: should we try do remove duplicates?
    assert profile.functions == [foo, foo]
    assert profiled_bar_1(3) == profiled_bar_2(3) == bar(3) == foo(2, 3) == 5
    output = strip(get_prof_stats(profile, name='profile', summarize=True))
    # Check that we have profiled `foo()`
    assert output.endswith('foo')
    (line,) = (line for line in output.splitlines() if line.endswith('x + y'))
    # Check that the wrapped partials has been run twice in total
    assert int(line.split()[1]) == 2
    assert profile.enable_count == 0


def test_property_decorator():
    """
    Test for `LineProfiler.wrap_property()`.

    Notes
    -----
    This is testing for an edge case;
    for the best result, always use `@profile` as the innermost
    decorator, as auto-profile normally does.
    """
    profile = LineProfiler()

    class Object:
        def __init__(self, x: int) -> None:
            self.x = x

        @profile
        @property
        def foo(self) -> int:
            return self.x * 2

        # The profiler sees both the setter and the already-wrapped
        # getter here, but it shouldn't re-wrap the getter

        @profile
        @foo.setter
        def foo(self, foo) -> None:
            self.x = foo // 2

    assert isinstance(Object.foo, property)
    assert profile.enable_count == 0
    assert len(profile.functions) == 2
    obj = Object(3)
    assert obj.foo == 6  # Use getter
    obj.foo = 10  # Use setter
    assert obj.x == 5
    assert obj.foo == 10  # Use getter
    output = strip(get_prof_stats(profile, name='profile', summarize=True))
    # Check that we have profiled `Object.foo`
    assert output.endswith('foo')
    (getter_line,) = (
        line for line in output.splitlines() if line.endswith('* 2')
    )
    (setter_line,) = (
        line for line in output.splitlines() if line.endswith('// 2')
    )
    # Check that the getter has been run twice and the setter once
    assert int(getter_line.split()[1]) == 2
    assert int(setter_line.split()[1]) == 1
    assert profile.enable_count == 0


def test_cached_property_decorator():
    """
    Test for `LineProfiler.wrap_cached_property()`.

    Notes
    -----
    This is testing for an edge case;
    for the best result, always use `@profile` as the innermost
    decorator, as auto-profile normally does.
    """
    profile = LineProfiler()

    class Object:
        def __init__(self, x: int) -> None:
            self.x = x

        @profile
        @functools.cached_property
        def foo(self) -> int:
            return self.x * 2

    assert isinstance(Object.foo, functools.cached_property)
    assert profile.enable_count == 0
    assert len(profile.functions) == 1
    obj = Object(3)
    assert obj.foo == 6  # Use getter
    assert obj.foo == 6  # Getter not called because it's cached
    output = strip(get_prof_stats(profile, name='profile', summarize=True))
    # Check that we have profiled `Object.foo`
    assert output.endswith('foo')
    (line,) = (line for line in output.splitlines() if line.endswith('* 2'))
    # Check that the getter has been run once
    assert int(line.split()[1]) == 1
    assert profile.enable_count == 0


def test_class_decorator():
    """
    Test for `LineProfiler.wrap_class()`.
    """
    profile = LineProfiler()

    def unrelated(x):
        return str(x)

    @profile
    class Object:
        def __init__(self, x):
            self.x = self.convert(x)

        @property
        def id(self):
            return id(self)

        @classmethod
        def class_method(cls, n):
            return cls.__name__ * n

        # This is unrelated to `Object` and shouldn't be profiled
        convert = staticmethod(unrelated)

    # Are we keeping tabs on the correct entities?
    assert len(profile.functions) == 3
    assert set(profile.functions) == {
        Object.__init__.__wrapped__,
        Object.id.fget.__wrapped__,
        vars(Object)['class_method'].__func__.__wrapped__,
    }
    # Make some calls
    assert not profile.enable_count
    obj = Object(1)
    assert obj.x == '1'
    assert id(obj) == obj.id
    assert obj.class_method(3) == 'ObjectObjectObject'
    assert not profile.enable_count
    # Check the profiling results
    all_entries = sorted(sum(profile.get_stats().timings.values(), []))
    assert len(all_entries) == 3
    assert all(nhits == 1 for (_, nhits, _) in all_entries)


def test_add_class_wrapper():
    """
    Test adding a callable-wrapper object wrapping a class.
    """
    profile = LineProfiler()

    class Object:
        @classmethod
        class method:
            def __init__(self, cls, x):
                self.cls = cls
                self.x = x

            def __repr__(self):
                fmt = '{.__name__}.{.__name__}({!r})'.format
                return fmt(self.cls, type(self), self.x)

    # Bookkeeping
    profile.add_class(Object)
    method_cls = vars(Object)['method'].__func__
    assert profile.functions == [method_cls.__init__, method_cls.__repr__]
    # Actual profiling
    with profile:
        obj = Object.method(1)
        assert obj.cls == Object
        assert obj.x == 1
        assert repr(obj) == 'Object.method(1)'
    # Check data
    all_nhits = {
        func_name.rpartition('.')[-1]: sum(nhits for (_, nhits, _) in entries)
        for (*_, func_name), entries in profile.get_stats().timings.items()
    }
    assert all_nhits['__init__'] == all_nhits['__repr__'] == 2


@pytest.mark.parametrize('decorate', [True, False])
def test_profiler_c_callable_no_op(decorate):
    """
    Test that the following are no-ops on C-level callables:
    - Decoration (`.__call__()`): the callable is returned as-is.
    - `.add_callable()`: it returns 0.
    """
    profile = LineProfiler()

    for func, Type in [
        (len, types.BuiltinFunctionType),
        ('string'.split, types.BuiltinMethodType),
        (vars(int)['from_bytes'], types.ClassMethodDescriptorType),
        (str.split, types.MethodDescriptorType),
        ((1).__str__, types.MethodWrapperType),
        (int.__repr__, types.WrapperDescriptorType),
    ]:
        assert isinstance(func, Type)
        if decorate:  # Decoration is no-op
            assert profile(func) is func
        else:  # Add is no-op
            assert not profile.add_callable(func)
        assert not profile.functions


def test_show_func_column_formatting():
    from line_profiler.line_profiler import show_func
    import line_profiler
    import io

    # Use a function in this module as an example
    func = line_profiler.line_profiler.show_text
    start_lineno = func.__code__.co_firstlineno
    filename = func.__code__.co_filename
    func_name = func.__name__

    def get_func_linenos(func):
        import sys

        if sys.version_info[0:2] >= (3, 10):
            return sorted(
                set(
                    [
                        t[0] if t[2] is None else t[2]
                        for t in func.__code__.co_lines()
                    ]
                )
            )
        else:
            import dis

            return sorted(
                set([t[1] for t in dis.findlinestarts(func.__code__)])
            )

    line_numbers = get_func_linenos(func)

    unit = 1.0
    output_unit = 1.0
    stripzeros = False

    # Build fake timeings for each line in the example function
    timings = [
        (lineno, idx * 1e13, idx * (2e10 ** (idx % 3)))
        for idx, lineno in enumerate(line_numbers, start=1)
    ]
    stream = io.StringIO()
    show_func(
        filename,
        start_lineno,
        func_name,
        timings,
        unit,
        output_unit,
        stream,
        stripzeros,
    )
    text = stream.getvalue()
    print(text)

    timings = [
        (lineno, idx * 1e15, idx * 2e19)
        for idx, lineno in enumerate(line_numbers, start=1)
    ]
    stream = io.StringIO()
    show_func(
        filename,
        start_lineno,
        func_name,
        timings,
        unit,
        output_unit,
        stream,
        stripzeros,
    )
    text = stream.getvalue()
    print(text)

    # TODO: write a check to verify columns are aligned nicely


def test_show_func_non_encodable_source(tmp_path):
    """
    Source lines containing characters the output stream cannot encode
    are printed with escape-sequence placeholders instead of being
    dropped.
    """
    from line_profiler.line_profiler import show_func

    # A source file with text an ascii stream cannot encode
    mod_fpath = tmp_path / 'mod_with_unicode.py'
    mod_fpath.write_text(
        'def foo():\n    x = "∀"\n    return x\n', encoding='utf-8'
    )

    # An ascii-encoded stream raises UnicodeEncodeError on non-ascii
    # text, mimicking ``PYTHONIOENCODING=ascii``.
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding='ascii')

    timings = [(lineno, 1, 1e-6) for lineno in range(1, 4)]
    show_func(
        filename=str(mod_fpath),
        start_lineno=1,
        func_name='foo',
        timings=timings,
        unit=1e-6,
        output_unit=1e-6,
        stream=stream,
        stripzeros=False,
    )
    stream.flush()
    text = raw.getvalue().decode('ascii')

    # Every source line is still shown; the unencodable character is
    # replaced by its escape sequence.
    assert 'def foo():' in text
    assert 'return x' in text
    assert 'x = "\\u2200"' in text
    assert 'UnicodeEncodeError' not in text


@pytest.mark.skipif(
    not hasattr(sys, 'monitoring'),
    reason='no `sys.monitoring` in version '
    f'{".".join(str(v) for v in sys.version_info[:2])}',
)
def test_sys_monitoring(monkeypatch):
    """
    Test that `LineProfiler` is properly registered with
    `sys.monitoring`.
    """
    monkeypatch.setattr(_line_profiler, 'USE_LEGACY_TRACE', False)
    profile = LineProfiler()
    get_name_wrapped = profile(get_profiling_tool_name)
    tool = get_profiling_tool_name()
    assert tool is None, (
        f'Expected no active profiling tool before profiling, got {tool!r}'
    )
    tool = get_name_wrapped()
    assert tool == 'line_profiler', (
        "Expected 'line_profiler' to be registered with `sys.monitoring` "
        f'when a profiled function is run, got {tool!r}'
    )
    tool = get_profiling_tool_name()
    assert tool is None, (
        f'Expected no active profiling tool after profiling, got {tool!r}'
    )


def test_profile_generated_code():
    """
    Test that profiling shows source information with generated code.
    """
    import linecache
    from line_profiler import LineProfiler
    from line_profiler.line_profiler import is_generated_code

    # Simulate generated code in linecache

    # Note: this test will fail if the generated code name does not
    # start with "<generated: ".
    generated_code_name = "<generated: 'test_fn'>"
    assert is_generated_code(generated_code_name)

    code_lines = ['def test_fn():', '    return 42']

    linecache.cache[generated_code_name] = (
        None,
        None,
        [l + '\n' for l in code_lines],
        None,
    )

    # Compile the generated code
    ns = {}
    exec(
        compile(
            ''.join(l + '\n' for l in code_lines), generated_code_name, 'exec'
        ),
        ns,
    )
    fn = ns['test_fn']

    # Profile the generated function
    profiler = LineProfiler()
    profiled_fn = profiler(fn)
    profiled_fn()

    output = get_prof_stats(profiler, 'profiler')

    # Check that the output contains the generated code's source lines
    for line in code_lines:
        assert line in output

    # .. as well as the generated code name
    assert generated_code_name in output


def test_multiple_profilers_usage():
    """
    Test using more than one profilers simultaneously.
    """
    prof1 = LineProfiler()
    prof2 = LineProfiler()

    def sum_n(n):
        x = 0
        for n in range(1, n + 1):
            x += n
        return x

    @prof1
    def sum_n_sq(n):
        x = 0
        for n in range(1, n + 1):
            x += n**2
        return x

    @prof2
    def sum_n_cb(n):
        x = 0
        for n in range(1, n + 1):
            x += n**3
        return x

    # If we decorate a wrapper, just "register" the profiler with the
    # existing wrapper and add the wrapped function
    sum_n_wrapper_1 = prof1(sum_n)
    assert prof1.functions == [sum_n_sq.__wrapped__, sum_n]
    sum_n_wrapper_2 = prof2(sum_n_wrapper_1)
    assert sum_n_wrapper_2 is not sum_n_wrapper_1
    assert prof2.functions == [sum_n_cb.__wrapped__, sum_n]

    # Call the functions
    n = 400
    assert sum_n_wrapper_1(n) == 0.5 * n * (n + 1)
    assert sum_n_wrapper_2(n) == 0.5 * n * (n + 1)
    assert 6 * sum_n_sq(n) == n * (n + 1) * (2 * n + 1)
    assert sum_n_cb(n) == 0.25 * (n * (n + 1)) ** 2

    # Inspect the timings
    t1 = {
        fname.rpartition('.')[-1]: entries
        for (*_, fname), entries in prof1.get_stats().timings.items()
    }
    t2 = {
        fname.rpartition('.')[-1]: entries
        for (*_, fname), entries in prof2.get_stats().timings.items()
    }
    assert set(t1) == {'sum_n_sq', 'sum_n'}
    assert set(t2) == {'sum_n_cb', 'sum_n'}
    # Note: `prof1` active when both wrapper is called, but `prof2` only
    # when `sum_n_wrapper_2()` is
    assert t1['sum_n'][2][1] == 2 * n
    assert t2['sum_n'][2][1] == n
    assert t1['sum_n_sq'][2][1] == n
    assert t2['sum_n_cb'][2][1] == n


def test_duplicate_code_objects():
    """
    Test that results are correctly aggregated between duplicate code
    objects.
    """
    code = textwrap.dedent("""
    @profile
    def func(n):
        x = 0
        for n in range(1, n + 1):
            x += n
        return x
    """).strip('\n')
    profile = LineProfiler()
    # Create and call the function once
    namespace_1 = {'profile': profile}
    exec(code, namespace_1)
    assert 'func' in namespace_1
    assert len(profile.functions) == 1
    assert namespace_1['func'].__wrapped__ in profile.functions
    assert namespace_1['func'](10) == 10 * 11 // 2
    # Do it again
    namespace_2 = {'profile': profile}
    exec(code, namespace_2)
    assert 'func' in namespace_2
    assert len(profile.functions) == 2
    assert namespace_2['func'].__wrapped__ in profile.functions
    assert namespace_2['func'](20) == 20 * 21 // 2
    # Check that data from both calls are aggregated
    # (Entries are represented as tuples `(lineno, nhits, time)`)
    (entries,) = profile.get_stats().timings.values()
    assert entries[-2][1] == 10 + 20


def test_nonprofiled_clashing_bytecodes(tmp_path_factory):
    """
    Test that the profiler can distinguish between a profiled function
    and a non-profiled one compiling down to the same bytecode.
    """
    # See issue #424
    template = textwrap.dedent("""
    def {}(n):  # Any function using this compiles to the same bytecode
        x = 0
        for n in range(1, n + 1):
            x += n
        return x
    """).strip('\n')
    module_name = 'my_module'
    script_name = 'my-script.py'
    outfile = 'out.lprof'
    func_p = 'profiled_func'
    func_no_p = 'nonprofiled_func'

    # Note: bytecode padding depends on the existence of duplicates,
    # which are counted throughout the lifetime of the `LineProfiler`
    # class. To ensure that we start on a clean slate -- that
    # `LineProfiler` isn't "polluted" by running prior tests -- run the
    # profliing in a subprocess.
    with ChDir(tmp_path_factory.mktemp('test_nonprofiled_clashing_bytecodes')):
        syspath_annex = (Path.cwd() / 'syspath').resolve()
        syspath_annex.mkdir()
        with (syspath_annex / (module_name + '.py')).open('w') as fobj:
            print(
                textwrap.dedent("""
    '''
    This docstring is fluff to make the function definitions overlap in
    line numbers.
    '''


    {fp_def}
                """).strip('\n').format(fp_def=template.format(func_p)),
                file=fobj,
            )
        with open(script_name, 'w') as fobj:
            print(
                textwrap.dedent("""
    from line_profiler import LineProfiler
    from {mod} import {fp_name}


    {fnp_def}


    if __name__ == '__main__':
        prof = LineProfiler()
        prof.add_callable({fp_name})
        with prof:
            # The context turns on profiling for the call, but it
            # shouldn't do anything since the imported and profiled
            # function is not called
            {fnp_name}(10)
        prof.dump_stats({out!r})
                """).strip('\n').format(
                    mod=module_name,
                    fp_name=func_p,
                    fnp_name=func_no_p,
                    fnp_def=template.format(func_no_p),
                    out=outfile,
                ),
                file=fobj,
            )

        syspath = os.environ.get('PYTHONPATH', '')
        syspath = ('{}:{}' if syspath else '{}').format(syspath_annex, syspath)
        subprocess.run(
            [sys.executable, script_name],
            check=True, env={**os.environ, 'PYTHONPATH': syspath},
        )

        assert os.path.exists(outfile)
        stats = LineStats.from_files(outfile)
        stats.print()  # For debugging purposes

    # There should only be one function profiled (`profiled_func()`),
    # which however doesn't have any actual data because it was never
    # called
    ((*_, func_name), data), = stats.timings.items()
    assert (func_name == func_p), stats
    assert (not data), stats


@pytest.mark.parametrize('force_same_line_numbers', [True, False])
@pytest.mark.parametrize(
    'ops',
    [
        # Replication of the problematic case in issue #350
        'func1:prof_all'
        '-func2:prof_some:prof_all'
        '-func3:prof_all'
        '-func4:prof_some:prof_all',
        # Invert the order of decoration
        'func1:prof_all'
        '-func2:prof_all:prof_some'
        '-func3:prof_all'
        '-func4:prof_all:prof_some',
        # More profiler stacks
        'func1:p1:p2-func2:p2:p3-func3:p3:p4-func4:p4:p1',
        'func1:p1:p2:p3-func2:p2:p3:p4-func3:p3:p4:p1-func4:p4:p1:p2',
        'func1:p1:p2:p3-func2:p4:p3:p2-func3:p3:p4:p1-func4:p2:p1:p4',
        # Misc. edge cases
        # - Naive padding of the following case would cause `func1()`
        #   and `func2()` to end up with the same bytecode, so guard
        #   against it
        'func1:p1:p2'  # `func1()` padded once?
        '-func2:p3'  # `func2()` padded twice?
        '-func1:p4:p3',  # `func1()` padded once (again)?
        # - Check that double decoration doesn't mess things up
        'func1:p1:p2'
        '-func2:p2:p3'
        '-func3:p3:p4'
        '-func4:p4:p1'
        '-func1:p1',  # Now we're passing `func1()` to `p1` twice
    ],
)
def test_multiple_profilers_identical_bytecode(
    tmp_path, ops, force_same_line_numbers
):
    """
    Test that functions compiling down to the same bytecode are
    correctly handled between multiple profilers.

    Notes
    -----
    - `ops` should consist of chunks joined by hyphens, where each chunk
      has the format `<func_id>:<prof_name>[:<prof_name>[...]]`,
      indicating that the profilers are to be used in order to decorate
      the specified function.
    - `force_same_line_numbers` is used to coerce all functions to
      compile down to code objects with the same line numbers.
    """

    def check_seen(name, output, func_id, expected):
        lines = [
            line
            for line in output.splitlines()
            if line.startswith('Function: ')
        ]
        if any(func_id in line for line in lines) == expected:
            return
        if expected:
            raise AssertionError(f"profiler `@{name}` didn't see `{func_id}()`")
        raise AssertionError(f'profiler `@{name}` saw `{func_id}()`')

    def check_has_profiling_data(name, output, func_id, expected):
        assert func_id.startswith('func')
        nloops = func_id[len('func') :]
        try:
            line = next(
                line
                for line in output.splitlines()
                if line.endswith(f'result.append({nloops})')
            )
        except StopIteration:
            if expected:
                raise AssertionError(
                    f"profiler `@{name}` didn't see `{func_id}()`"
                )
            else:
                return
        if (line.split()[1] == nloops) == expected:
            return
        if expected:
            raise AssertionError(
                f"profiler `@{name}` didn't get data from `{func_id}()`"
            )
        raise AssertionError(f'profiler `@{name}` got data from `{func_id}()`')

    if force_same_line_numbers:
        funcs = {}
        pattern = strip("""
        def func{0}():
            result = []
            for _ in range({0}):
                result.append({0})
            return result
            """)
        for i in [1, 2, 3, 4]:
            tempfile = tmp_path / f'func{i}.py'
            source = pattern.format(i)
            tempfile.write_text(source)
            exec(compile(source, str(tempfile), 'exec'), funcs)
    else:

        def func1():
            result = []
            for _ in range(1):
                result.append(1)
            return result

        def func2():
            result = []
            for _ in range(2):
                result.append(2)
            return result

        def func3():
            result = []
            for _ in range(3):
                result.append(3)
            return result

        def func4():
            result = []
            for _ in range(4):
                result.append(4)
            return result

        funcs = {'func1': func1, 'func2': func2, 'func3': func3, 'func4': func4}

    # Apply the decorators in order
    all_dec_names = {f'func{i}': set() for i in [1, 2, 3, 4]}
    all_profs = {}
    for op in ops.split('-'):
        func_id, *profs = op.split(':')
        all_dec_names[func_id].update(profs)
        for name in profs:
            try:
                prof = all_profs[name]
            except KeyError:
                prof = all_profs[name] = LineProfiler()
            funcs[func_id] = prof(funcs[func_id])
    # Call each function once
    assert funcs['func1']() == [1]
    assert funcs['func2']() == [2, 2]
    assert funcs['func3']() == [3, 3, 3]
    assert funcs['func4']() == [4, 4, 4, 4]
    # Check that the bytecodes of the profiled functions are distinct
    profiled_funcs = {
        funcs[name].__line_profiler_id__.func
        for name, decs in all_dec_names.items()
        if decs
    }
    assert len({func.__code__.co_code for func in profiled_funcs}) == len(
        profiled_funcs
    )
    # Check the profiling results
    for name, prof in sorted(all_profs.items()):
        output = get_prof_stats(prof, name=name, summarize=True)
        for func_id, decs in all_dec_names.items():
            profiled = name in decs
            check_seen(name, output, func_id, profiled)
            check_has_profiling_data(name, output, func_id, profiled)


def test_aggregate_profiling_data_between_code_versions():
    """
    Test that profiling data from previous versions of the code object
    are preserved when another profiler causes the code object of a
    function to be overwritten.

    Note
    ----
    Now obsolete because we no longer double-pad/overwrite the function
    bytecode if it has already been seen by another profiler instance.
    """

    def func(n):
        x = 0
        for n in range(1, n + 1):
            x += n
        return x

    prof1 = LineProfiler()
    prof2 = LineProfiler()

    # Gather data with `@prof1`
    wrapper1 = prof1(func)
    assert wrapper1(10) == 10 * 11 // 2
    # Gather data with `@prof2`; the code object is overwritten here
    wrapper2 = prof2(wrapper1)
    assert wrapper2(15) == 15 * 16 // 2
    # Despite the overwrite of the code object, the old data should
    # still remain, and be aggregated with the new data when calling
    # `prof1.get_stats()`
    for prof, name, count in (prof1, 'prof1', 25), (prof2, 'prof2', 15):
        result = get_prof_stats(prof, name)
        loop_body = next(
            line for line in result.splitlines() if line.endswith('x += n')
        )
        assert loop_body.split()[1] == str(count)


@pytest.mark.xfail(
    condition=sys.version_info[:2] == (3, 9),
    reason='Handling of `finally` bugged in Python 3.9',
)
def test_profiling_exception():
    """
    Test that profiling data is reported for:
    - The line raising an exception
    - The last lines in the `except` and `finally` subblocks of a
      `try`-(`except`-)`finally` statement

    Notes
    -----
    Seems to be bugged for Python 3.9 only; may be related to CPython
    issue #83295.
    """
    prof = LineProfiler()

    class MyException(Exception):
        pass

    @prof
    def func_raise():
        pass
        raise MyException  # Raise: raise
        l.append(0)

    @prof
    def func_try_finally():
        try:
            raise MyException  # Try-finally: try
        finally:
            l.append(1)  # Try-finally: finally

    @prof
    def func_try_except_finally(reraise):
        try:
            raise MyException  # Try-except-finally: try
        except MyException:
            l.append(2)  # Try-except-finally: except
            if reraise:
                raise
        finally:
            l.append(3)  # Try-except-finally: finally

    l = []
    for func in [
        func_raise,
        func_try_finally,
        functools.partial(func_try_except_finally, True),
        functools.partial(func_try_except_finally, False),
    ]:
        try:
            func()
        except MyException:
            pass
    result = get_prof_stats(prof)
    assert l == [1, 2, 3, 2, 3]
    for stmt, nhits in [
        ('raise', 1),
        ('try-finally', 1),
        ('try-except-finally', 2),
    ]:
        for step in stmt.split('-'):
            comment = '# {}: {}'.format(stmt.capitalize(), step)
            line = next(
                line for line in result.splitlines() if line.endswith(comment)
            )
            assert line.split()[1] == str(nhits)


@pytest.mark.parametrize('n', [1, 2])
@pytest.mark.parametrize('legacy', [True, False])
def test_load_stats_files(legacy, n):
    """
    Test the loading of stats files. If ``legacy`` is true, the
    tempfiles are written from
    :py:class:`line_profiler._line_profiler.LineStats` objects instead
    of  :py:class:`line_profiler.line_profiler.LineStats` objects, so
    that we ensure that ``'.lprof'`` files written by old versions of
    :py:mod:`line_profiler` is still properly handled.
    """

    def write(stats, filename):
        if legacy:
            legacy_stats = type(stats).__base__(stats.timings, stats.unit)
            assert not isinstance(legacy_stats, LineStats)
            with open(filename, mode='wb') as fobj:
                pickle.dump(legacy_stats, fobj)
        else:
            stats.to_file(filename)
        return filename

    stats1 = LineStats({('foo', 1, 'spam.py'): [(2, 3, 3600)]}, 0.015625)
    stats2 = LineStats(
        {
            ('foo', 1, 'spam.py'): [(2, 4, 700)],
            ('bar', 10, 'spam.py'): [(10, 20, 1000)],
        },
        0.0625,
    )
    with TemporaryDirectory() as tmpdir:
        fname1 = write(stats1, os.path.join(tmpdir, '1.lprof'))
        if n == 1:
            stats_combined = stats1
            files = [fname1]
        else:
            fname2 = write(stats2, os.path.join(tmpdir, '2.lprof'))
            stats_combined = stats1 + stats2
            files = [fname1, fname2]
        stats_read = LineStats.from_files(*files)
    assert isinstance(stats_read, LineStats)
    assert stats_read == stats_combined


# -------------------------------------------------------------------- #
#     The native profiling data (line storage, registry, timer)        #
# -------------------------------------------------------------------- #


def _total_hits(prof, func):
    timings = prof.get_stats().timings
    return sum(nhits for _, nhits, _ in
               timings.get(_line_profiler.label(func.__code__), []))


def _exec_tagged(source, first_lineno, filename):
    """
    Compile ``source`` as if it started at line ``first_lineno`` of
    ``filename``, and return its namespace and the line numbers of its
    lines tagged with ``# <tag>``.
    """
    namespace = {}
    code = compile('\n' * (first_lineno - 1) + source, filename, 'exec')
    exec(code, namespace)
    tags = {line.rsplit('# ', 1)[1].strip(): first_lineno + i
            for i, line in enumerate(source.splitlines()) if '# ' in line}
    return namespace, tags


def test_line_storage_far_down_in_file(tracing_core):
    """
    Test that the profiling data of functions far down in a source file
    takes space proportional to their number of lines (not to their line
    numbers, since `PyCode_Addr2Line()` gives -1 for the bytecode without
    a line, e.g. padding, exception handling and generators), and that it
    takes space proportional to the number of lines even when the lines
    are far apart.
    """
    first = 1_000_000
    source = (
        'def plain(n):\n'
        '    return n + 1  # plain\n'
        '\n'
        'def guarded(n):\n'
        '    try:\n'
        '        return 1 // n  # divide\n'
        '    except ZeroDivisionError:\n'
        '        return 0  # zero\n'
        '\n'
        'def gen(n):\n'
        '    for i in range(n):\n'
        '        yield i  # yield\n'
        '\n'
        'def gappy(n):\n'
        '    x = n  # start\n'
        '    s = """\n'
        + '\n' * 20_000 +
        '"""\n'
        '    return x + len(s)  # end\n')
    namespace, tags = _exec_tagged(source, first, '<far down>')
    funcs = [namespace[name] for name in ('plain', 'guarded', 'gen', 'gappy')]
    prof = LineProfiler(*funcs)
    plain, guarded, gen, gappy = funcs
    with prof:
        assert plain(1) == 2
        assert guarded(0) == 0
        assert guarded(1) == 1
        assert list(gen(3)) == [0, 1, 2]
        assert gappy(1) == 20_002
    slots, ndense = prof._line_slots
    assert slots < 100, slots
    # The functions with contiguous lines use a table, the other a
    # sorted vector
    assert ndense == 3
    hits = {lineno: nhits for timings in prof.get_stats().timings.values()
            for lineno, nhits, _ in timings}
    assert {tag: hits.get(lineno, 0) for tag, lineno in tags.items()} == {
        'plain': 1, 'divide': 2, 'zero': 1, 'yield': 3, 'start': 1, 'end': 1}


def test_line_index_rebuilt(tracing_core):
    """
    Test that the line index of a profiler's data for a code block is
    rebuilt when lines are registered below its first line, and switched
    to a sorted vector when they are too far apart, by adding to the
    profiler copies of a profiled function moved up and down the file
    (which have the same bytecode, and thus share the data).
    """
    namespace, tags = _exec_tagged(
        'def func(n):\n'
        '    x = n + 1  # add\n'
        '    return x  # return\n', 1000, '<twins>')
    func = namespace['func']
    prof = LineProfiler(func)  # Pads the bytecode
    code = func.__code__
    funcs = [func]

    def add_twin(shift):
        twin_code = code.replace(co_firstlineno=code.co_firstlineno + shift)
        twin = types.FunctionType(twin_code, {})
        prof.add_function(twin)
        assert twin.__code__.co_code == code.co_code
        funcs.append(twin)
        return prof._line_slots

    # There's only one block, so one table or none
    _, ndense = prof._line_slots
    assert ndense == 1
    # Below the first line: the table is rebuilt
    _, ndense = add_twin(-10)
    assert ndense == 1
    # Far below the last line: switched to a sorted vector
    slots, ndense = add_twin(5000)
    assert ndense == 0
    assert slots < 100, slots
    with prof:
        for f in funcs:
            assert f(1) == 2
    timings = prof.get_stats().timings
    for f, shift in zip(funcs, [0, -10, 5000]):
        hits = {lineno: nhits for lineno, nhits, _ in
                timings[_line_profiler.label(f.__code__)]}
        assert hits == {tags['add'] + shift: 1, tags['return'] + shift: 1}


def test_add_function_during_execution(tracing_core):
    """
    Test that the lines run by the frames of a function after it is
    added to an active profiler are recorded, even if the frames were
    started before (with the legacy trace system, the frames of
    unprofiled code aren't traced).
    """
    def unrelated():
        pass

    prof = LineProfiler(unrelated)

    def recurse(n):
        if n:  # check
            recurse(n - 1)  # call
        else:
            prof.add_function(recurse)  # add
        return n  # return

    # Pad the bytecode now, so that adding it later doesn't replace the
    # code object of the running frames
    LineProfiler().add_function(recurse)
    code = recurse.__code__
    with prof:
        recurse(3)
    assert recurse.__code__ is code
    line_stats, _ = get_tagged_line_stats(prof, recurse)
    # All four frames run the last line after recurse() is added
    assert line_stats['return'][0] == 4


def test_add_suspended_generator(tracing_core):
    """
    Test that the lines run by a suspended generator after its function
    is added to an active profiler are recorded.
    """
    def unrelated():
        pass

    def gen():
        yield 1  # first
        yield 2  # second

    prof = LineProfiler(unrelated)
    LineProfiler().add_function(gen)  # (Pad the bytecode now; see above)
    with prof:
        g = gen()
        assert next(g) == 1
        prof.add_function(gen)
        assert next(g) == 2
    line_stats, _ = get_tagged_line_stats(prof, gen)
    assert line_stats['second'][0] == 1


def test_enable_profiler_during_execution(tracing_core):
    """
    Test that the lines run by a frame after a profiler profiling its
    function is enabled are recorded, when the frame was started while
    another profiler was active.
    """
    def unrelated():
        pass

    prof_a = LineProfiler(unrelated)
    prof_b = LineProfiler()

    def outer():
        prof_b.enable_by_count()  # enable
        x = 1  # after
        prof_b.disable_by_count()  # disable
        return x

    prof_b.add_function(outer)
    with prof_a:
        assert outer() == 1
    line_stats, _ = get_tagged_line_stats(prof_b, outer)
    assert line_stats['after'][0] == 1


def test_frame_trace_lines_untouched(monkeypatch):
    """
    Test that, with the legacy trace system, profiling doesn't turn off
    the line events of frames (whether their code is profiled by an
    active profiler on their thread, an inactive one, or one active on
    another thread), and only records those of the active profilers.
    """
    import threading

    monkeypatch.setattr(_line_profiler, 'USE_LEGACY_TRACE', True)

    def unrelated():
        pass

    def other():
        pass

    prof_a = LineProfiler(unrelated)
    prof_b = LineProfiler()
    prof_c = LineProfiler()
    trace_lines = {}

    def enable_c():
        with prof_c:
            pass

    def worker():
        frame = sys._getframe()
        trace_lines['started'] = frame.f_trace_lines
        # Adding a function to the active profiler
        prof_a.add_function(other)
        trace_lines['added'] = frame.f_trace_lines
        # Enabling a profiler of worker() on another thread
        thread = threading.Thread(target=enable_c)
        thread.start()
        thread.join()
        trace_lines['other thread'] = frame.f_trace_lines
        # Enabling a profiler of worker() on this thread
        prof_b.enable_by_count()
        trace_lines['enabled'] = frame.f_trace_lines
        x = 1  # after
        prof_b.disable_by_count()
        return x

    prof_b.add_function(worker)
    prof_c.add_function(worker)
    with prof_a:
        assert worker() == 1
    assert trace_lines == {
        'started': True, 'added': True, 'other thread': True,
        'enabled': True}
    line_stats, _ = get_tagged_line_stats(prof_b, worker)
    assert line_stats['after'][0] == 1
    assert _total_hits(prof_c, worker) == 0


def test_trace_restored_after_profiling(tracing_core, no_wrap_trace):
    """
    Test that other trace functions get the line events of the frames
    started while profiling (whose code wasn't profiled) after profiling
    stops, both in suspended generators and in running frames.
    """
    def gen():
        yield 1
        x = 2  # gen
        yield x

    events = []

    def tracer(frame, event, arg):
        if frame.f_code in (gen.__code__, worker.__code__):
            events.append((frame.f_code.co_name, event))
        return tracer

    def worker(prof):
        prof.disable_by_count()
        frame = sys._getframe()
        previous = sys.gettrace()
        frame.f_trace = tracer
        sys.settrace(tracer)
        try:
            x = 1  # worker
        finally:
            sys.settrace(previous)
        return frame.f_trace_lines

    g = gen()
    prof = LineProfiler()
    with prof:
        next(g)
    previous = sys.gettrace()
    sys.settrace(tracer)
    try:
        assert next(g) == 2
    finally:
        sys.settrace(previous)
    assert ('gen', 'line') in events

    prof.enable_by_count()
    assert worker(prof)
    assert ('worker', 'line') in events


def test_profiled_called_from_unprofiled_code(tracing_core):
    """
    Test that the profiled functions called from unprofiled code (also
    via C code, and as generators) are profiled.
    """
    def square(x):
        return x * x  # square

    def gen(n):
        for i in range(n):
            yield i  # yield

    def unprofiled():
        total = square(2) + sum(map(square, range(3)))
        total += sorted([3, 1, 2], key=square)[0]
        return total + sum(gen(3))

    prof = LineProfiler(square, gen)
    with prof:
        assert unprofiled() == 4 + 5 + 1 + 3
    assert get_tagged_line_stats(prof, square)[0]['square'][0] == 7
    assert get_tagged_line_stats(prof, gen)[0]['yield'][0] == 3


def test_unprofiled_frames_untraced(monkeypatch, no_wrap_trace):
    """
    Test that, with the legacy trace system and the frame evaluation
    hook, the frames of unprofiled code aren't traced at all.
    """
    if not _line_profiler.HAVE_EVAL_FRAME_HOOK:
        pytest.skip('no frame evaluation hook')
    monkeypatch.setattr(_line_profiler, 'USE_LEGACY_TRACE', True)

    def unrelated():
        pass

    def unprofiled():
        # (Set to the manager by the trace callback, if called)
        return sys._getframe().f_trace

    prof = LineProfiler(unrelated)
    set_frame_local_trace = prof.set_frame_local_trace
    prof.set_frame_local_trace = True
    try:
        with prof:
            assert unprofiled() is None
    finally:
        prof.set_frame_local_trace = set_frame_local_trace


def test_other_tracer_during_profiling(monkeypatch, no_wrap_trace):
    """
    Test that, with the legacy trace system, a trace function set while
    profiling gets the line events of unprofiled code (which aren't
    generated while line_profiler's is the only trace function, see
    eval_frame_hook.h and c_trace_callbacks.c), and that on Python 3.12+
    no sys.monitoring tool ID stays claimed for that.
    """
    monkeypatch.setattr(_line_profiler, 'USE_LEGACY_TRACE', True)
    mon = getattr(sys, 'monitoring', None)

    def profiled():
        return 1

    def unprofiled():
        x = 1
        return x

    lines = []

    def tracer(frame, event, arg):
        if frame.f_code is unprofiled.__code__ and event == 'line':
            lines.append(frame.f_lineno - frame.f_code.co_firstlineno)
        return tracer

    def tools():
        return [mon.get_tool(i) for i in range(6)] if mon else None

    localized = _line_profiler._legacy_line_events_localized
    before = tools()
    traced_before = sys.gettrace() is not None
    prof = LineProfiler(profiled)
    with prof:
        was_localized = localized()
        assert tools() == before
        unprofiled()
        previous = sys.gettrace()
        sys.settrace(tracer)
        try:
            assert not localized()
            unprofiled()
        finally:
            sys.settrace(previous)
        assert profiled() == 1
        assert localized() == was_localized
    assert lines == [1, 2]
    assert _total_hits(prof, profiled) == 1
    assert tools() == before
    assert not localized()
    if mon is not None and not (
            traced_before or sysconfig.get_config_var('Py_GIL_DISABLED')):
        # (Only if line_profiler's is the only trace function, and the
        # build isn't free-threaded)
        assert was_localized


def test_tracing_decided_anew_in_frame_from_before(tracing_core,
                                                   no_wrap_trace):
    """
    Test that the lines of a profiled frame are recorded after it calls
    one which starts profiling, then changes what is profiled (with the
    legacy trace system, the frame evaluation hook decides anew whether
    to trace the frames it returns to, see eval_frame_hook.h, but these
    two frames started before it was set).
    """
    def other():
        pass

    prof = LineProfiler()

    class Session:
        def __enter__(self):
            prof.enable_by_count()
            prof.add_callable(other)  # (Calls Python code)
            return self

        def __exit__(self, *_):
            prof.disable_by_count()

    def func():
        with Session():
            a = 1  # first
            b = 2  # second
        return a + b

    prof.add_function(func)
    assert func() == 3
    line_stats, _ = get_tagged_line_stats(prof, func)
    assert line_stats['first'][0] == 1
    assert line_stats['second'][0] == 1


def test_eval_frame_function_reset(tracing_core, no_wrap_trace):
    """
    Test that the profiled functions are profiled when called after the
    default frame evaluation function is set again while profiling (e.g.
    by a debugger), from a frame which the frame evaluation hook (see
    eval_frame_hook.h) ran untraced, and that profiling works again
    afterwards.
    """
    ctypes = pytest.importorskip('ctypes')
    api = getattr(ctypes, 'pythonapi', None)
    try:
        default = ctypes.cast(api._PyEval_EvalFrameDefault,
                              ctypes.c_void_p).value
        get_interp = ctypes.PYFUNCTYPE(ctypes.c_void_p)(
            ('PyInterpreterState_Get', api))
        set_eval_frame = ctypes.PYFUNCTYPE(
            None, ctypes.c_void_p, ctypes.c_void_p)(
            ('_PyInterpreterState_SetEvalFrameFunc', api))
    except AttributeError:
        pytest.skip('no access to the frame evaluation function')

    def profiled():
        x = 1  # assign
        return x  # return

    def reset():
        set_eval_frame(get_interp(), default)

    def unprofiled():
        reset()
        for _ in range(3):
            profiled()

    prof = LineProfiler(profiled)
    for sessions in 1, 2:
        with prof:
            unprofiled()
        line_stats, _ = get_tagged_line_stats(prof, profiled)
        assert line_stats['assign'][0] == 3 * sessions
        assert line_stats['return'][0] == 3 * sessions
    with prof:
        profiled()
    assert get_tagged_line_stats(prof, profiled)[0]['return'][0] == 7


def test_eval_frame_function_reset_root_cframe():
    """
    Test that the frame evaluation hook stopping when the default frame
    evaluation function is set again (see
    :py:func:`test_eval_frame_function_reset`) doesn't make it write past
    the root of the thread's chain of `CFrame`s (whose `.previous` CPython
    3.10 leaves uninitialized: here, filled with garbage by the debug
    memory allocator).
    """
    if not _line_profiler.HAVE_EVAL_FRAME_HOOK:
        pytest.skip('no frame evaluation hook')
    script = textwrap.dedent('''
    import ctypes
    from line_profiler import LineProfiler

    api = ctypes.pythonapi
    default = ctypes.cast(api._PyEval_EvalFrameDefault,
                          ctypes.c_void_p).value
    get_interp = ctypes.PYFUNCTYPE(ctypes.c_void_p)(
        ('PyInterpreterState_Get', api))
    set_eval_frame = ctypes.PYFUNCTYPE(
        None, ctypes.c_void_p, ctypes.c_void_p)(
        ('_PyInterpreterState_SetEvalFrameFunc', api))

    def profiled():
        return 1

    def reset():
        set_eval_frame(get_interp(), default)

    def unprofiled():
        reset()  # (The hook stops when it returns)
        return profiled()

    prof = LineProfiler(profiled, wrap_trace=False)
    with prof:
        assert unprofiled() == 1
    (timings,) = prof.get_stats().timings.values()
    print(sum(nhits for _, nhits, _ in timings))
    ''')
    env = {**os.environ, 'PYTHONMALLOC': 'debug'}
    proc = subprocess.run([sys.executable, '-c', script], env=env,
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == '1'


def test_chained_eval_frame_function(tmp_path):
    """
    Test that, with the legacy trace system, profiling works while another
    frame evaluation function which calls the hook's (see
    eval_frame_hook.h) is set (here: the hook of a copy of line_profiler's
    extension module, standing in for e.g. a JIT compiler's), also after
    stopping and starting again (when the hook mustn't in turn call that
    function, which would make them call each other endlessly); and that
    the original frame evaluation function is set again in the end, also
    if that function sets the hook again when removed.
    """
    if not _line_profiler.HAVE_EVAL_FRAME_HOOK:
        pytest.skip('no frame evaluation hook')
    script = textwrap.dedent('''
    import ctypes
    import importlib.util
    import os
    import shutil
    import sys
    from line_profiler import _line_profiler as a

    get_interp = ctypes.PYFUNCTYPE(ctypes.c_void_p)(
        ('PyInterpreterState_Get', ctypes.pythonapi))
    get_eval_frame = ctypes.PYFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p)(
        ('_PyInterpreterState_GetEvalFrameFunc', ctypes.pythonapi))

    def eval_frame():
        return get_eval_frame(get_interp())

    original = eval_frame()
    copy = shutil.copy(a.__file__, sys.argv[1])
    spec = importlib.util.spec_from_file_location(a.__name__, copy)
    b = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(b)
    sys.modules[a.__name__] = a
    assert b is not a

    def func():
        return 1

    def other():
        return 2

    prof_a = a.LineProfiler(func, wrap_trace=False)
    prof_b = b.LineProfiler(other, wrap_trace=False)
    prof_a.enable()
    prof_b.enable()  # (Its hook calls that of `prof_a`)
    prof_a.disable()
    assert other() == 2
    prof_a.enable()
    assert func() == 1
    prof_a.disable()
    prof_b.disable()  # (Sets the hook of `prof_a` again)
    # (Which removes itself when evaluating this call's frame)
    assert eval_frame() == original
    with prof_a:
        assert eval_frame() != original
        assert func() == 1
    assert eval_frame() == original
    (timings,) = prof_a.get_stats().timings.values()
    print(sum(nhits for _, nhits, _ in timings))
    ''')
    copy = tmp_path / os.path.basename(_line_profiler.__file__)
    proc = subprocess.run([sys.executable, '-c', script, str(copy)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == '2'


@pytest.mark.parametrize('where', ['profiled', 'unprofiled', 'other_thread'])
@pytest.mark.parametrize('core', ['legacy', 'new'])
def test_deep_recursion(core, where):
    """
    Test that recursing deeper than the default recursion limit allows
    while profiling doesn't overflow the C stack where it otherwise
    wouldn't (on Python 3.11, where Python calls are evaluated without C
    recursion, except while a frame evaluation function is set, see
    eval_frame_hook.h): in profiled code, in unprofiled code, or on another
    thread (which the legacy trace system doesn't trace, having started
    before profiling); and that profiling works afterwards.
    """
    if sys.version_info < (3, 11):
        pytest.skip('Python calls take up C stack on Python < 3.11')
    if core == 'new' and not hasattr(sys, 'monitoring'):
        pytest.skip('no sys.monitoring')
    script = textwrap.dedent(f'''
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from line_profiler import LineProfiler

    def recurse(n):
        return recurse(n - 1) + 1 if n else 0

    def after():
        pass

    depth = 50000
    sys.setrecursionlimit(2 * depth)
    where = {where!r}
    prof = LineProfiler(after, wrap_trace=False)
    if where == 'profiled':
        prof.add_function(recurse)
    with ThreadPoolExecutor(1) as pool:
        pool.submit(int).result()  # (Starts the thread)
        with prof:
            if where == 'other_thread':
                assert pool.submit(recurse, depth).result() == depth
            else:
                assert recurse(depth) == depth
            after()
    print(*sorted(f'{{name}}={{sum(nhits for _, nhits, _ in timings)}}'
                  for (_, _, name), timings
                  in prof.get_stats().timings.items()))
    ''')
    env = {**os.environ, 'LINE_PROFILER_CORE': core}
    proc = subprocess.run([sys.executable, '-c', script], env=env,
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    expected = 'after=1' + (' recurse=50001' if where == 'profiled' else '')
    assert proc.stdout.strip() == expected


def test_tool_ids_during_profiling(monkeypatch, no_wrap_trace):
    """
    Test that, with the legacy trace system on Python 3.12+, all the
    sys.monitoring tool IDs are left free for other tools while profiling
    (one is only claimed while code is re-instrumented, see
    update_legacy_lines()), and that profiling works while they are all
    taken.
    """
    mon = getattr(sys, 'monitoring', None)
    if mon is None:
        pytest.skip('no sys.monitoring')
    monkeypatch.setattr(_line_profiler, 'USE_LEGACY_TRACE', True)

    def first():
        x = 1  # line
        return x

    def second():
        x = 2  # line
        return x

    def tools():
        return [mon.get_tool(i) for i in range(6)]

    before = tools()
    prof = LineProfiler(first, second)
    with prof:
        assert tools() == before
        taken = [i for i in range(6) if mon.get_tool(i) is None]
        for i in taken:
            mon.use_tool_id(i, 'other tool')
        try:
            assert first() == 1
        finally:
            for i in taken:
                mon.free_tool_id(i)
        assert second() == 2
    assert tools() == before
    assert not _line_profiler._legacy_line_events_localized()
    for func in first, second:
        assert get_tagged_line_stats(prof, func)[0]['line'][0] == 1


def test_profilers_sharing_code(tracing_core):
    """
    Test that profilers profiling the same function record its calls
    independently, while they are enabled and disabled independently,
    and after one of them is deallocated.
    """
    def func():
        return 1

    prof_a = LineProfiler(func)
    prof_b = LineProfiler(func)
    prof_a.enable_by_count()
    func()
    prof_b.enable_by_count()
    func()
    prof_a.disable_by_count()
    func()
    prof_b.disable_by_count()
    func()
    assert _total_hits(prof_a, func) == 2
    assert _total_hits(prof_b, func) == 2
    del prof_a
    gc.collect()
    with prof_b:
        func()
    assert _total_hits(prof_b, func) == 3


def test_registry_memory_reclaimed(tracing_core):
    """
    Test that the native data of the code blocks profiled is freed when
    the profilers profiling them are deallocated, and that the code
    objects which pointed to the freed data can be profiled again.
    """
    gc.collect()
    baseline = _line_profiler._num_registered_blocks()
    funcs = []
    for i in range(200):
        namespace, _ = _exec_tagged(
            f'def f{i}(n):\n    return n + {i}\n', 1, f'<dynamic {i}>')
        func = namespace[f'f{i}']
        prof = LineProfiler(func)
        with prof:
            assert func(1) == i + 1
        assert _total_hits(prof, func) == 1
        funcs.append(func)
        del prof
    gc.collect()
    assert _line_profiler._num_registered_blocks() == baseline
    # The code objects still cache (now invalidated) pointers to the
    # freed blocks
    func = funcs[0]
    func(1)
    prof = LineProfiler(func)
    with prof:
        func(1)
    assert _total_hits(prof, func) == 1
    assert _line_profiler._num_registered_blocks() == baseline + 1


@pytest.mark.parametrize('use_tsc', ['0', '1'])
def test_timer_accuracy(use_tsc):
    """
    Test that the timings are accurate (compared with
    `time.perf_counter()`) whether the timer is allowed to use the CPU's
    timestamp counter or not, including when the thread moves between
    CPU cores (where supported).

    Note:
        Allowing the timestamp counter doesn't mean it is used (see
        `hpTimerInit()` in `timers.c`), and the test is skipped if it
        isn't supported or isn't the kernel's clock source (since it
        would just test the other timer again), but fails if it couldn't
        be calibrated.
    """
    script = textwrap.dedent('''
    import os
    import sys
    import time
    from line_profiler import LineProfiler, _line_profiler

    print(_line_profiler._tsc_status(), flush=True)

    def sleeper(cpus, delay):
        slept = 0
        for cpu in cpus:
            if cpu is not None:
                os.sched_setaffinity(0, {cpu})
            start = time.perf_counter()
            time.sleep(delay)
            slept += time.perf_counter() - start
        return slept

    cpus = [None]
    if hasattr(os, 'sched_getaffinity'):
        allowed = sorted(os.sched_getaffinity(0))
        if len(allowed) > 1:
            cpus = allowed[:2] * 3
    delay = .02
    prof = LineProfiler(sleeper)
    with prof:
        start = time.perf_counter()
        slept = sleeper(cpus, delay)
        wall = time.perf_counter() - start
    stats = prof.get_stats()
    (timings,) = stats.timings.values()
    times = {lineno: t * stats.unit for lineno, _, t in timings}
    assert all(t >= 0 for t in times.values()), times
    total = sum(times.values())
    assert .9 * delay * len(cpus) <= total <= 1.1 * wall + .005, (
        total, wall)
    # The `time.sleep()` line is timed within microseconds of what
    # `time.perf_counter()` measures around it (which a miscalibrated
    # timestamp counter would be off from by as much as it is)
    sleeps = times[sleeper.__code__.co_firstlineno + 6]
    assert abs(sleeps / slept - 1) < .01, (sleeps, slept)
    ''')
    env = {**os.environ, 'LINE_PROFILER_TSC': use_tsc}
    proc = subprocess.run([sys.executable, '-c', script], env=env,
                          capture_output=True, text=True)
    status = proc.stdout.split('\n', 1)[0].strip()
    if use_tsc == '1' and status in ('unsupported', 'not clocksource'):
        pytest.skip(f'the timestamp counter is not used on this machine '
                    f'({status}: it needs a Linux x86-64 build, a '
                    f"constant-rate TSC, and 'tsc' as the kernel's clock "
                    f'source)')
    assert proc.returncode == 0, proc.stderr
    assert status == ('disallowed' if use_tsc == '0' else 'used')


@pytest.mark.parametrize(
    ('use_tsc', 'clocksource', 'status'),
    [('1', 'tsc', 'used'),
     # The kernel doesn't trust the TSC to begin with
     ('1', 'hpet', 'not clocksource'),
     ('0', 'tsc', 'disallowed')])
def test_clocksource_change(tmp_path, use_tsc, clocksource, status):
    """
    Test that the timestamp counter is only used if it is the kernel's
    clock source when the first profiler is created (not when
    line_profiler is imported), and that `LineProfiler.get_stats()` warns
    that the timings may be inaccurate if the kernel has since stopped
    using it, but not if that can't be told (with a stand-in for the file
    giving the clock source, see `clocksource_is_tsc()` in `timers.c`).
    """
    script = textwrap.dedent('''
    import json
    import os
    import sys
    import warnings
    from line_profiler import LineProfiler, _line_profiler

    path = os.environ['_LINE_PROFILER_CLOCKSOURCE_FILE']

    def set_clocksource(clocksource):
        with open(path, 'w') as f:
            f.write(clocksource + '\\n')

    def func():
        return 1

    def get_warnings(prof):
        with warnings.catch_warnings(record=True) as record:
            warnings.simplefilter('always')
            stats = prof.get_stats()
        (timings,) = stats.timings.values()
        assert sum(nhits for _, nhits, _ in timings) == 1, timings
        return [str(w.message) for w in record]

    set_clocksource(sys.argv[1])
    prof = LineProfiler(func)
    status = _line_profiler._tsc_status()
    with prof:
        func()
    before = get_warnings(prof)
    set_clocksource('hpet')  # The kernel switches to another clock source
    after = get_warnings(prof)
    still_used = _line_profiler._using_tsc()  # (The timer isn't switched)
    os.remove(path)  # (So that it can't be told anymore)
    unknown = get_warnings(prof)
    print(json.dumps([status, still_used, before, after, unknown]))
    ''')
    clocksource_file = tmp_path / 'current_clocksource'
    # (What it says when line_profiler is imported doesn't matter)
    clocksource_file.write_text('hpet\n' if clocksource == 'tsc' else 'tsc\n')
    env = {**os.environ, 'LINE_PROFILER_TSC': use_tsc,
           '_LINE_PROFILER_CLOCKSOURCE_FILE': str(clocksource_file)}
    proc = subprocess.run(
        [sys.executable, '-c', script, clocksource], env=env,
        capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    actual_status, still_used, before, after, unknown = json.loads(
        proc.stdout)
    if actual_status == 'unsupported' and status != 'disallowed':
        pytest.skip('the timestamp counter is not supported on this '
                    'machine (it needs a Linux x86-64 build and a '
                    'constant-rate TSC)')
    assert actual_status == status
    assert still_used == (status == 'used')
    assert before == []
    assert unknown == []
    if status == 'used':
        assert len(after) == 1, after
        assert 'clock source' in after[0], after
        assert 'LINE_PROFILER_TSC=0' in after[0], after
    else:
        assert after == []
