# cython: language_level=3
# cython: infer_types=True
# cython: legacy_implicit_noexcept=True
# distutils: language=c++
# distutils: include_dirs = python25.pxd
r"""
This is the Cython backend used in :py:mod:`line_profiler.line_profiler`.

Ignore:
    # Standalone compile instructions for developers
    # Assuming the cwd is the repo root.
    cythonize --annotate --inplace \
        ./line_profiler/_line_profiler.pyx \
        ./line_profiler/timers.c
"""
from collections.abc import Callable
from functools import wraps
import os
import sys
cimport cython
from cython.operator cimport dereference as deref
from cpython.object cimport PyObject_Hash
from cpython.bytes cimport PyBytes_AS_STRING, PyBytes_GET_SIZE
from cpython.exc cimport PyErr_Clear
from cpython.version cimport PY_VERSION_HEX
from libc.stdint cimport int64_t

from libcpp.unordered_map cimport unordered_map
from libcpp.vector cimport vector
import functools
import threading
import types
import weakref
from warnings import warn

from line_profiler._diagnostics import (
    WRAP_TRACE, SET_FRAME_LOCAL_TRACE, USE_LEGACY_TRACE, USE_TSC,
    _CLOCKSOURCE_FILE,
)

from ._profile_data cimport (
    Block, CodeCache, LastLine, LineData, ProfileEntry,
    free_code_cache, new_code_cache,
)
from ._profiler_base cimport (
    _LineProfilerBase, compute_line_hash, note_events_disabled,
    restart_disabled_events,
)
from ._sys_monitoring cimport _SysMonitoringState

# Most of the non-tracing code lives in these modules, so that the
# extension modules can be compiled in parallel; re-export what used to
# be defined here
from ._profiler_base import (  # noqa: F401
    NOP_VALUE, NOP_BYTES_LEN, NOP_BYTES, HAS_CO_QUALNAME,
    _CAN_USE_SYS_MONITORING, CANNOT_LINE_TRACE_CYTHON,
    label, find_cython_source_file, _code_replace, _copy_local_sysmon_events,
)
from ._sys_monitoring import _patch_events  # noqa: F401

if not (USE_LEGACY_TRACE or _CAN_USE_SYS_MONITORING):
    # Shouldn't happen since we're already checking the existence of
    # `sys.monitoring` in `line_profiler._diagnostics`, but just to be
    # absolutely sure...
    warn("`sys.monitoring`-based line profiling selected but unavailable "
         f"in Python {sys.version}; falling back to the legacy trace system")
    USE_LEGACY_TRACE = True

from ._profiler_base cimport int64, uint64

cdef extern from "Python_wrapper.h":
    ctypedef struct PyObject
    ctypedef struct PyCodeObject
    ctypedef struct PyFrameObject
    ctypedef Py_ssize_t Py_hash_t
    ctypedef long long PY_LONG_LONG
    ctypedef int (*Py_tracefunc)(
        object self, PyFrameObject *py_frame, int what, PyObject *arg)

    cdef PyCodeObject* PyFrame_GetCode(PyFrameObject* frame)
    cdef int PyCode_Addr2Line(PyCodeObject *co, int byte_offset)

    cdef void PyEval_SetTrace(Py_tracefunc func, object arg)
    cdef PyObject* PyObject_Call(
        PyObject *callable, PyObject *args, PyObject *kwargs) except *

    # They're actually #defines, but whatever.
    cdef int PyTrace_CALL
    cdef int PyTrace_EXCEPTION
    cdef int PyTrace_LINE
    cdef int PyTrace_RETURN
    cdef int PyTrace_OPCODE
    cdef int PyTrace_C_CALL
    cdef int PyTrace_C_EXCEPTION
    cdef int PyTrace_C_RETURN

    cdef int PyFrame_GetLineNumber(PyFrameObject *frame)
    cdef void Py_INCREF(PyObject *o)
    cdef void Py_XDECREF(PyObject *o)
    cdef void *get_current_frame_key()

    cdef unsigned long PyThread_get_thread_ident()

    ctypedef void (*freefunc)(void *)
    cdef Py_ssize_t PyUnstable_Eval_RequestCodeExtraIndex(freefunc free)
    cdef int PyUnstable_Code_GetExtra(object code, Py_ssize_t index,
                                      void **extra)
    cdef int PyUnstable_Code_SetExtra(object code, Py_ssize_t index,
                                      void *extra)

ctypedef PyCodeObject *PyCodeObjectPtr

cdef extern from "c_trace_callbacks.h":  # Legacy tracing
    ctypedef unsigned long long Py_uintptr_t

    ctypedef struct TraceCallback:
        Py_tracefunc c_tracefunc
        PyObject *c_traceobj

    cdef TraceCallback *alloc_callback() except *
    cdef void free_callback(TraceCallback *callback)
    cdef void populate_callback(TraceCallback *callback)
    cdef void restore_callback(TraceCallback *callback)
    cdef int call_callback(
        PyObject *disabler, TraceCallback *callback,
        PyFrameObject *py_frame, int what, PyObject *arg)
    cdef void set_local_trace(PyObject *manager, PyFrameObject *py_frame)
    cdef Py_uintptr_t monitoring_restart_version()
    cdef int legacy_lines(PyObject *code, int on)
    cdef int only_tracing_with(Py_tracefunc func)
    cdef int tracing_with(Py_tracefunc func)
    cdef object traced_frames(Py_tracefunc func)
    cdef void resync_legacy_trace_events()
    cdef int free_tool_quietly(int tool_id, PyObject *name)

cdef extern from "eval_frame_hook.h":  # Legacy tracing on Python < 3.12
    int LP_HAVE_EVAL_FRAME_HOOK
    ctypedef int (*lp_tracing_decision)(
        PyObject *traceobj, PyObject *code) noexcept
    void lp_eval_frame_hook_acquire(Py_tracefunc tracefunc,
                                    lp_tracing_decision decision)
    void lp_eval_frame_hook_release()
    void lp_hook_changed()

cdef extern from "timers.c":
    PY_LONG_LONG hpTimer()
    double hpTimerUnit()
    double hpTimerTicksToUnits()
    int hpTimerInit(int allow_tsc, const char *clocksource_file)
    int hpTimerIsReliable()
    int LP_TSC_USED
    int LP_TSC_DISALLOWED
    int LP_TSC_UNSUPPORTED
    int LP_TSC_NOT_CLOCKSOURCE
    int LP_TSC_CALIBRATION_FAILED

cdef bytes _clocksource_file = (
    os.fsencode(_CLOCKSOURCE_FILE) if _CLOCKSOURCE_FILE else None)
cdef dict _TSC_STATUSES = {
    LP_TSC_USED: 'used',
    LP_TSC_DISALLOWED: 'disallowed',
    LP_TSC_UNSUPPORTED: 'unsupported',
    LP_TSC_NOT_CLOCKSOURCE: 'not clocksource',
    LP_TSC_CALIBRATION_FAILED: 'calibration failed'}


cdef int init_timer() noexcept:
    """
    Choose the timer if it hasn't been yet (see ``hpTimerInit()`` in
    ``timers.c``).

    Returns:
        Why the timer is or isn't the CPU's timestamp counter
    """
    cdef const char *clocksource_file = NULL
    if _clocksource_file is not None:
        clocksource_file = _clocksource_file
    return hpTimerInit(USE_TSC, clocksource_file)


def _tsc_status():
    """
    Returns:
        Why the timer is or isn't the CPU's timestamp counter (TSC, see
        ``timers.c``): ``'used'``; ``'disallowed'`` (by the environment
        variable :envvar:`LINE_PROFILER_TSC`); ``'unsupported'`` (not
        x86-64 Linux, or the TSC doesn't tick at a constant rate);
        ``'not clocksource'`` (the kernel doesn't use it as its clock
        source); or ``'calibration failed'`` (its frequency couldn't be
        measured reliably)

    Note:
        The timer is chosen (and the TSC calibrated, which takes ~1.5ms)
        when the first profiler is created (or this is called), rather
        than when this module is imported.
    """
    return _TSC_STATUSES[init_timer()]


def _using_tsc():
    """
    Returns:
        Whether the timer is the CPU's timestamp counter (see
        :py:func:`_tsc_status`), in which case the raw timings are in
        ticks, and are converted to timer units (``hpTimerUnit()``) in
        the views of the data (e.g. :py:meth:`LineProfiler.get_stats`)
    """
    return init_timer() == LP_TSC_USED


HAVE_EVAL_FRAME_HOOK = bool(LP_HAVE_EVAL_FRAME_HOOK)


# sys.monitoring event ids, looked up once here rather than on every
# event in the callbacks
cdef int _LINE_EVENT = 0
cdef int _PY_RETURN_EVENT = 0
cdef int _PY_YIELD_EVENT = 0
cdef int _RAISE_EVENT = 0
cdef int _RERAISE_EVENT = 0
cdef object _DISABLE = None
if _CAN_USE_SYS_MONITORING:
    _DISABLE = sys.monitoring.DISABLE
    _LINE_EVENT = sys.monitoring.events.LINE
    _PY_RETURN_EVENT = sys.monitoring.events.PY_RETURN
    _PY_YIELD_EVENT = sys.monitoring.events.PY_YIELD
    _RAISE_EVENT = sys.monitoring.events.RAISE
    _RERAISE_EVENT = sys.monitoring.events.RERAISE


cdef inline Py_hash_t compute_block_hash(object code) noexcept:
    """
    Compute the hash identifying the code block, which is the hash of
    the bytecode for Python code and of the code object for Cython code.
    """
    cdef object py_bytes_obj = code.co_code
    cdef char* data = PyBytes_AS_STRING(py_bytes_obj)
    cdef Py_ssize_t size = PyBytes_GET_SIZE(py_bytes_obj)

    # Loop over every byte to check if any are not NULL
    # if there are any non-NULL, that indicates we're profiling Python code
    for i in range(size):
        if data[i]:
            return hash(py_bytes_obj)
    # fallback for Cython functions
    return hash(code)


# Registry of the code blocks being profiled (by any instance), keyed by
# block hash: code objects with the same bytecode share the data of the
# block.  A block is freed when the last profiler profiling it is
# deallocated, so that the memory used is bounded by what the live
# profilers profile.
cdef unordered_map[Py_hash_t, Block *] _blocks
# Incremented when blocks are added or removed, invalidating the lookups
# cached on the code objects (see get_block()), so that they never use a
# freed block
cdef unsigned long _blocks_generation = 1

# Ownership of the native profiling data, and what makes using it safe:
# - The registry owns the Blocks, and each profiler owns its
#   ProfileEntries (see _LineProfilerBase._entries), which the Blocks
#   only borrow.  The CodeCache on each code object (freed with the code
#   object) borrows the Block of the code.
# - The generation check in get_block() only tells whether a cached Block
#   may have been freed since; it doesn't keep the Block alive.  What
#   does is that all access to the registry, the caches and the profiling
#   data is serialized by the GIL, and that the trace callbacks don't run
#   Python code (which could deallocate a profiler, and so free Blocks)
#   while using a Block.
# - So the extension modules mustn't declare that they can run without
#   the GIL (they leave Cython's freethreading_compatible directive off,
#   so free-threaded builds of Python enable the GIL when importing
#   them).  Without the GIL, a thread could pass the generation check
#   and get a Block just before another thread frees it (which making
#   _blocks_generation atomic wouldn't prevent), and threads would update
#   the same timings and last-line records concurrently.  Supporting free
#   threading needs synchronization covering both the registry lookups
#   and the lifetime of the Blocks they return, as well as the profiling
#   data.


def _num_registered_blocks():
    """
    Returns:
        The number of code blocks in the registry (for checking the
        memory use in tests).
    """
    return _blocks.size()

# Index of the per-code-object scratch slot (see PEP 523) in which a
# CodeCache is stored; negative if none is available
cdef Py_ssize_t _CODE_CACHE_INDEX = (
    PyUnstable_Eval_RequestCodeExtraIndex(free_code_cache))
if _CODE_CACHE_INDEX < 0:
    PyErr_Clear()
    warn('All the scratch slots on code objects (see PEP 523) are taken '
         'by other extensions; line profiling still works, but with more '
         'overhead')


cdef Block *get_or_add_block(Py_hash_t block_hash) noexcept:
    global _blocks_generation
    cdef unordered_map[Py_hash_t, Block *].iterator it = (
        _blocks.find(block_hash))
    if it != _blocks.end():
        return deref(it).second
    cdef Block *block = new Block(block_hash)
    _blocks[block_hash] = block
    _blocks_generation += 1
    return block


cdef Block *find_block(Py_hash_t block_hash) noexcept:
    cdef unordered_map[Py_hash_t, Block *].iterator it = (
        _blocks.find(block_hash))
    if it == _blocks.end():
        return NULL
    return deref(it).second


cdef Block *lookup_block(object code, CodeCache *cache) noexcept:
    """
    Slow path of :c:func:`get_block` (when the code object is seen for
    the first time or blocks have been added since): find the block of
    the code and cache it on the code object.

    Note:
        If the block can't be cached (there's no scratch slot, or no
        memory for the cache), it is still found, just without caching.
    """
    cdef Py_hash_t block_hash
    if cache == NULL:
        block_hash = compute_block_hash(code)
        if _CODE_CACHE_INDEX < 0:
            return find_block(block_hash)
        cache = new_code_cache(block_hash)
        if cache == NULL:
            return find_block(block_hash)
        if PyUnstable_Code_SetExtra(
                code, _CODE_CACHE_INDEX, <void *>cache) < 0:
            PyErr_Clear()
            free_code_cache(cache)
            return find_block(block_hash)
    cache.generation = _blocks_generation
    cache.block = find_block(cache.block_hash)
    return cache.block


cdef inline Block *get_block(object code) noexcept:
    """
    Returns:
        The block of the code object, NULL if it isn't being profiled
    """
    cdef void *cache = NULL
    if _CODE_CACHE_INDEX >= 0:
        if PyUnstable_Code_GetExtra(code, _CODE_CACHE_INDEX, &cache) < 0:
            # Only fails if code isn't a code object, which there's
            # nothing to cache on
            PyErr_Clear()
            return find_block(compute_block_hash(code))
        if (cache != NULL
                and (<CodeCache *>cache).generation == _blocks_generation):
            return (<CodeCache *>cache).block
    return lookup_block(code, <CodeCache *>cache)


# With the legacy trace system on Python 3.12+ (see update_legacy_lines()):
# the name with which a sys.monitoring tool ID is claimed (only while
# re-instrumenting code, see claim_tool()), whether the line events of
# sys.settrace() are restricted to the code being profiled, whether that
# failed (in which case they aren't, until no profiler is active), and the
# code objects given local ones
cdef str _LEGACY_LINES_TOOL = 'line_profiler (legacy)'
cdef bint _legacy_lines_localized = False
cdef bint _legacy_lines_failed = False
# (Weakly referenced, so that they don't outlive their functions, taking
# their local line events with them)
cdef object _legacy_lines_codes = weakref.WeakSet()
# The `_blocks_generation` when `_legacy_lines_codes` was last checked for
# code which isn't profiled anymore
cdef unsigned long _legacy_lines_generation = 0
# The numbers of `_LineProfilerManager`s with active profilers, and of
# those which trace all code (see `_LineProfilerManager._update_state()`),
# kept so that what to do (on every enable and disable) doesn't depend on
# the number of threads ever profiled
cdef Py_ssize_t _active_managers = 0
cdef Py_ssize_t _tracing_all_managers = 0


def _legacy_line_events_localized():
    """
    Returns:
        Whether the line events of the legacy trace system are restricted
        to the code being profiled (on Python 3.12+, see
        ``update_legacy_lines()``; any call to :py:func:`sys.settrace`
        makes them global again)
    """
    return _legacy_lines_localized and legacy_lines(NULL, -1) == 0


cdef object claim_tool():
    """
    Returns:
        A free :py:mod:`sys.monitoring` tool ID, now claimed (to be freed
        with :py:func:`release_tool` once done with it), or
        :py:data:`None`
    """
    mon = sys.monitoring
    for tool in 4, 3, 5, 1, 0, 2:  # (Those without a set purpose first)
        if mon.get_tool(tool) is None:
            mon.use_tool_id(tool, _LEGACY_LINES_TOOL)
            return tool
    return None


cdef void release_tool(object tool) noexcept:
    """
    Free the tool ID from :py:func:`claim_tool` (unless something else
    claimed it since).
    """
    mon = sys.monitoring
    try:
        if (mon.get_tool(tool) is _LEGACY_LINES_TOOL
                and free_tool_quietly(
                    tool, <PyObject *>_LEGACY_LINES_TOOL) != 1):
            mon.free_tool_id(tool)
    except Exception:
        pass


cdef void refresh_code(object tool, object code, int lines=-1) except *:
    """
    Re-instrument ``code`` (as setting its local events does) with the
    claimed ``tool``, having given it local line events of
    :py:func:`sys.settrace` if ``lines`` is 1 (or removed them if 0).
    """
    set_local_events = sys.monitoring.set_local_events
    # (Also allocates the monitoring data of the code object if needed)
    set_local_events(tool, code, _PY_RETURN_EVENT)
    try:
        if lines >= 0:
            legacy_lines(<PyObject *>code, lines)
    finally:
        set_local_events(tool, code, 0)


cdef void stop_localizing() noexcept:
    """
    Make the line events of :py:func:`sys.settrace` global again, until no
    profiler is active (e.g. if code couldn't be re-instrumented).
    """
    global _legacy_lines_localized, _legacy_lines_failed
    _legacy_lines_failed = True
    _legacy_lines_localized = False
    resync_legacy_trace_events()


cdef void localize_lines(object code) noexcept:
    """
    Give ``code`` (if profiled) local line events of
    :py:func:`sys.settrace`, if it doesn't have them yet.
    """
    if (legacy_lines(<PyObject *>code, -1) == 1
            or get_block(code) == NULL):
        return
    tool = None
    try:
        tool = claim_tool()
        if tool is None:
            raise LookupError('no free sys.monitoring tool ID')
        refresh_code(tool, code, 1)
        _legacy_lines_codes.add(code)
    except Exception:  # (E.g. shim code objects can't be instrumented)
        stop_localizing()
    finally:
        if tool is not None:
            release_tool(tool)


cdef void update_legacy_lines() noexcept:
    """
    With the legacy trace system on Python 3.12+, while line_profiler's
    trace callback is the only trace function (and doesn't wrap others,
    nor profile Cython code, which only gets global line events), restrict
    the line events of :py:func:`sys.settrace` to the code being profiled,
    so that the rest of the code runs uninstrumented (see
    ``c_trace_callbacks.c``); else make them global again.  (The profiled
    code keeps its local line events until it isn't profiled anymore.)
    """
    global _legacy_lines_localized, _legacy_lines_failed
    global _legacy_lines_generation
    cdef bint localize, active = _active_managers > 0
    if not USE_LEGACY_TRACE or legacy_lines(NULL, -1) < 0:
        return
    localize = (
        active and not _tracing_all_managers and not _legacy_lines_failed
        and only_tracing_with(<Py_tracefunc>legacy_trace_callback))
    if not active:
        _legacy_lines_failed = False
    tool = None
    try:
        if localize:
            # Give the profiled code which is running local line events
            # (the rest gets them when called, see legacy_trace_callback()),
            # so that it keeps getting them (when it is next instrumented)
            # Note: the running frames' code was instrumented with the
            # global line events (if just added), and isn't instrumented
            # anew without them (which would cost more, the more frames and
            # threads there are): so those of the frames which run more
            # lines while profiling get line events, as before profiling
            # started
            todo = [code for code in running_codes()
                    if legacy_lines(<PyObject *>code, -1) != 1
                    and get_block(code) != NULL]
            if todo:
                tool = claim_tool()
                if tool is None:
                    raise LookupError('no free sys.monitoring tool ID')
            if legacy_lines(NULL, -1) == 1:
                legacy_lines(NULL, 0)
            _legacy_lines_localized = True
            for code in todo:
                if legacy_lines(<PyObject *>code, -1) != 1:  # (Repeated)
                    refresh_code(tool, code, 1)
                    _legacy_lines_codes.add(code)
        else:
            _legacy_lines_localized = False
            if legacy_lines(NULL, -1) == 0:
                resync_legacy_trace_events()
            # The code which isn't profiled anymore (which can only be
            # since profilers were added or removed) loses its local line
            # events (which the profiled code keeps, as it would only get
            # them back when profiled again, at a cost on every enable)
            if not active and _legacy_lines_generation != _blocks_generation:
                todo = [code for code in list(_legacy_lines_codes)
                        if get_block(code) == NULL]
                if todo:
                    tool = claim_tool()
                if not todo or tool is not None:  # (Else retry next time)
                    for code in todo:
                        try:
                            refresh_code(tool, code, 0)
                        except Exception:
                            pass
                        _legacy_lines_codes.discard(code)
                    _legacy_lines_generation = _blocks_generation
    except Exception:
        stop_localizing()
    finally:
        if tool is not None:
            release_tool(tool)


cdef list running_codes():
    """
    Returns:
        The code of the frames running on this thread, and on the other
        threads tracing with ``legacy_trace_callback()`` (the others get no
        line events, see ``update_legacy_lines()``)
    """
    # (A list, since hashing code objects is costly; it may repeat them)
    codes = []
    frame = sys._getframe()
    while frame is not None:
        codes.append(frame.f_code)
        frame = frame.f_back
    for frame in traced_frames(<Py_tracefunc>legacy_trace_callback):
        while frame is not None:
            codes.append(frame.f_code)
            frame = frame.f_back
    return codes


def disable_line_events(trace_func: Callable) -> Callable:
    """
    Returns:
        trace_func (Callable)
            If it is a wrapper created by
            :py:attr:`_LineProfilerManager.wrap_local_f_trace`;
            ``trace_func.disable_line_events`` is also set to true
        wrapper (Callable)
            Otherwise, a thin wrapper around ``trace_func()`` which
            withholds line events.

    Note:
        This is for when a frame-local :py:attr:`~frame.f_trace`
        disables :py:attr:`~frame.f_trace_lines` -- we would like to
        keep line events enabled (so that line profiling works) while
        "unsubscribing" the trace function from it.
    """
    @wraps(trace_func)
    def wrapper(frame, event, arg):
        if event == 'line':
            return
        return trace_func(frame, event, arg)

    try:  # Disable the wrapper directly
        if hasattr(trace_func, '__line_profiler_manager__'):
            trace_func.disable_line_events = True
            return trace_func
    except AttributeError:
        pass
    return wrapper


# Looked up once here rather than on every event when wrapping around
# legacy trace callbacks
cdef object _disable_line_events = disable_line_events
cdef object _gettrace = sys.gettrace
cdef dict _TRACE_EVENT_IDS = {'call': PyTrace_CALL,
                              'exception': PyTrace_EXCEPTION,
                              'line': PyTrace_LINE,
                              'return': PyTrace_RETURN,
                              'opcode': PyTrace_OPCODE}


# Note: this is a regular Python class to allow easy pickling.
class LineStats(object):
    """
    Object to encapsulate line-profile statistics.

    Attributes:

        timings (dict[tuple[str, int, str], \
list[tuple[int, int, int]]]):
            Mapping from ``(filename, first_lineno, function_name)`` of
            the profiled function to a list of
            ``(lineno, nhits, total_time)`` tuples for each profiled
            line. ``total_time`` is an integer in the native units of
            the timer.

        unit (float):
            The number of seconds per timer unit.
    """
    def __init__(self, timings, unit):
        self.timings = timings
        self.unit = unit


cdef class _LineProfilerManager:
    """
    Helper object for managing the thread-local state.
    Supports being called with the same signature as a legacy trace
    function (see :py:func:`sys.settrace`).

    Other methods of interest:

    :py:meth:`~.handle_line_event`
        Callback for |LINE|_ events
    :py:meth:`~.handle_return_event`
        Callback for |PY_RETURN|_ events
    :py:meth:`~.handle_yield_event`
        Callback for |PY_YIELD|_ events
    :py:meth:`~.handle_raise_event`
        Callback for |RAISE|_ events
    :py:meth:`~.handle_reraise_event`
        Callback for |RERAISE|_ events

    Note:
        Documentations are for reference only, and all APIs are to be
        considered private and subject to change.

    .. |LINE| replace:: :py:attr:`!sys.monitoring.events.LINE`
    .. |PY_RETURN| replace:: :py:attr:`!sys.monitoring.events.PY_RETURN`
    .. |PY_YIELD| replace:: :py:attr:`!sys.monitoring.events.PY_YIELD`
    .. |RAISE| replace:: :py:attr:`!sys.monitoring.events.RAISE`
    .. |RERAISE| replace:: :py:attr:`!sys.monitoring.events.RERAISE`
    .. _LINE: https://docs.python.org/3/library/\
sys.monitoring.html#monitoring-event-LINE
    .. _PY_RETURN: https://docs.python.org/3/library/\
sys.monitoring.html#monitoring-event-PY_RETURN
    .. _PY_YIELD: https://docs.python.org/3/library/\
sys.monitoring.html#monitoring-event-PY_YIELD
    .. _RAISE: https://docs.python.org/3/library/\
sys.monitoring.html#monitoring-event-RAISE
    .. _RERAISE: https://docs.python.org/3/library/\
sys.monitoring.html#monitoring-event-RERAISE
    """
    cdef TraceCallback *legacy_callback
    cdef _SysMonitoringState mon_state
    # The active LineProfiler instances, holding references of their
    # own; a vector because the trace callbacks iterate over it, which
    # is cheaper than over a set
    cdef vector[PyObject *] _active
    cdef int _wrap_trace
    cdef int _set_frame_local_trace
    cdef int recursion_guard
    # Whether to trace all the code with the legacy trace system, not just
    # that being profiled (see eval_frame_hook.h and update_legacy_lines()):
    # if wrapping other trace functions, or if an active profiler profiles
    # Cython code (which is traced via the frames calling it)
    cdef bint _trace_all
    # Whether the instance is counted in `_active_managers` and
    # `_tracing_all_managers`
    cdef bint _counted_active, _counted_trace_all

    def __init__(
            self, tool_id: int, wrap_trace: bool, set_frame_local_trace: bool):
        """
        Arguments:
            tool_id (int)
                Tool ID for use with :py:mod:`sys.monitoring`.
            wrap_trace (bool)
                Whether to wrap around legacy and
                :py:mod:`sys.monitoring` trace functions and call them.
            set_frame_local_trace (bool)
                If using the legacy trace system, whether to insert the
                instance as a frame's :py:attr:`~frame.f_trace` upon
                entering a function scope (if the frame is traced, see
                :py:class:`~.LineProfiler`).

        See also:
            :py:class:`~.LineProfiler`
        """
        self.legacy_callback = NULL
        self.mon_state = _SysMonitoringState(tool_id)

        self.wrap_trace = wrap_trace
        self.set_frame_local_trace = set_frame_local_trace
        self.recursion_guard = 0

    def __dealloc__(self):
        cdef PyObject *prof
        for prof in self._active:
            Py_XDECREF(prof)
        self._active.clear()
        self._update_state()

    property active_instances:
        def __get__(self):
            # type: () -> frozenset[LineProfiler]
            # (A frozenset since changing it wouldn't do anything)
            return frozenset([<object>prof for prof in self._active])

    cdef bint _add_active(self, object prof) noexcept:
        """
        Returns:
            Whether ``prof`` wasn't already active
        """
        cdef PyObject *prof_ = <PyObject *>prof
        cdef PyObject *active
        for active in self._active:
            if active == prof_:
                return False
        Py_INCREF(prof_)
        self._active.push_back(prof_)
        self._update_state()
        lp_hook_changed()
        return True

    cdef void _remove_active(self, object prof) noexcept:
        cdef PyObject *prof_ = <PyObject *>prof
        cdef size_t i
        for i in range(self._active.size()):
            if self._active[i] == prof_:
                self._active.erase(self._active.begin() + i)
                self._update_state()
                lp_hook_changed()
                Py_XDECREF(prof_)
                return

    cdef void _update_state(self) noexcept:
        """
        Update :py:attr:`._trace_all`, and the counts of the managers
        which are active and trace all code.
        """
        global _active_managers, _tracing_all_managers
        cdef PyObject *prof
        cdef bint active = not self._active.empty()
        self._trace_all = self._wrap_trace
        for prof in self._active:
            if (<_LineProfilerBase><object>prof)._profiles_cython:
                self._trace_all = True
        _active_managers += <Py_ssize_t>active - self._counted_active
        _tracing_all_managers += (<Py_ssize_t>(active and self._trace_all)
                                  - self._counted_trace_all)
        self._counted_active = active
        self._counted_trace_all = active and self._trace_all

    @cython.profile(False)
    def __call__(self, frame: types.FrameType, event: str, arg):
        """
        Calls |legacy_trace_callback|_.  If :py:func:`sys.gettrace`
        returns this instance, replaces the default C-level trace
        function |trace_trampoline|_ with |legacy_trace_callback|_ to
        reduce overhead.

        Returns:
            self (_LineProfilerManager):
                This instance.

        .. |legacy_trace_callback| replace:: \
:c:func:`!legacy_trace_callback`
        .. |trace_trampoline| replace:: :c:func:`!trace_trampoline`
        .. _legacy_trace_callback: https://github.com/pyutils/\
line_profiler/blob/main/line_profiler/_line_profiler.pyx
        .. _trace_trampoline: https://github.com/python/cpython/blob/\
6cb20a219a860eaf687b2d968b41c480c7461909/Python/sysmodule.c#L1124
        """
        return self._trace(frame, event, arg)

    @cython.profile(False)
    cdef object _trace(self, object frame, object event, object arg):
        """
        Implementation of :py:meth:`~.__call__` (which is also called
        directly by the wrappers from :py:meth:`~.wrap_local_f_trace`).
        """
        cdef int what = _TRACE_EVENT_IDS[event]
        if not self.recursion_guard:
            # Prevent recursion (e.g. when `.wrap_trace` and
            # `.set_frame_local_trace` are both true)
            legacy_trace_callback(self, <PyFrameObject *>frame,
                                  what, <PyObject *>arg)
        # Set the C-level trace callback back to
        # `legacy_trace_callback()` where appropriate, so that future
        # calls can bypass this `.__call__()` method
        if (not tracing_with(<Py_tracefunc>legacy_trace_callback)
                and _gettrace() is self):
            PyEval_SetTrace(legacy_trace_callback, self)
            update_legacy_lines()
        return self

    def wrap_local_f_trace(self, trace_func: Callable) -> Callable:
        """
        Arguments:
            trace_func (Callable[[frame, str, Any], Any])
                Frame-local trace function, presumably set by another
                global trace function.

        Returns:
            wrapper (Callable[[frame, str, Any], Any])
                Thin wrapper around ``trace_func()`` which calls it,
                calls the instance, then returns the return value of
                ``trace_func()``.  This helps prevent other frame-local
                trace functions from displacing the instance when its
                :py:attr:`~.set_frame_local_trace` is true.

        Note:
            * The ``.__line_profiler_manager__`` attribute of the
              returned wrapper is set to the instance.
            * Line events are not passed to the wrapped callable if
              ``wrapper.disable_line_events`` is set to true.
        """
        @wraps(trace_func)
        def wrapper(frame, event, arg):
            if wrapper.disable_line_events and event == 'line':
                result = None
            else:
                result = trace_func(frame, event, arg)
            self._trace(frame, event, arg)
            return result

        wrapper.__line_profiler_manager__ = self
        wrapper.disable_line_events = False
        try:  # Unwrap the wrapper
            if trace_func.__line_profiler_manager__ is self:
                trace_func = trace_func.__wrapped__
        except AttributeError:
            pass
        return wrapper

    # If we allowed these `sys.monitoring` callbacks to be profiled
    # (i.e. to emit line events), we may fall into an infinite recusion;
    # so disable profiling for them pre-emptively
    # Note: these are non-binding def methods (i.e. builtin methods,
    # like those of builtin types) because those are cheaper for
    # sys.monitoring to call than Cython function objects

    @cython.profile(False)
    @cython.binding(False)
    def handle_line_event(self, object code, int lineno):
        """
        Line-event callback for :py:attr:`!sys.monitoring.events.LINE`,
        passed to :py:func:`sys.monitoring.register_callback`.
        """
        return on_line_event(self, code, lineno)

    @cython.profile(False)
    @cython.binding(False)
    def handle_return_event(
            self, object code, int instruction_offset, object retval):
        """
        Return-event callback for :py:attr:`!sys.monitoring.events.PY_RETURN`,
        passed to :py:func:`sys.monitoring.register_callback`.
        """
        return on_exit_event(
            self, _PY_RETURN_EVENT, code, instruction_offset, retval, True)

    @cython.profile(False)
    @cython.binding(False)
    def handle_yield_event(
            self, object code, int instruction_offset, object retval):
        """
        Yield-event callback for :py:attr:`!sys.monitoring.events.PY_YIELD`,
        passed to :py:func:`sys.monitoring.register_callback`.
        """
        return on_exit_event(
            self, _PY_YIELD_EVENT, code, instruction_offset, retval, True)

    @cython.profile(False)
    @cython.binding(False)
    def handle_raise_event(
            self, object code, int instruction_offset, object exception):
        """
        Raise-event callback for :py:attr:`!sys.monitoring.events.RAISE`,
        passed to :py:func:`sys.monitoring.register_callback`.
        """
        return on_exit_event(
            self, _RAISE_EVENT, code, instruction_offset, exception, False)

    @cython.profile(False)
    @cython.binding(False)
    def handle_reraise_event(
            self, object code, int instruction_offset, object exception):
        """
        Re-raise-event callback for :py:attr:`!sys.monitoring.events.RERAISE`,
        passed to :py:func:`sys.monitoring.register_callback`.
        """
        return on_exit_event(
            self, _RERAISE_EVENT, code, instruction_offset, exception, False)

    cpdef _handle_enable_event(self, prof):
        cdef TraceCallback* legacy_callback
        cdef bint already_active = not self._active.empty()
        if not self._add_active(prof):
            return
        # The code profiled by prof may have had its events disabled while
        # it wasn't being profiled
        if not USE_LEGACY_TRACE:
            restart_disabled_events()
        if already_active:
            update_legacy_lines()  # (prof's running code may need lines)
            return
        if USE_LEGACY_TRACE:
            legacy_callback = alloc_callback()
            populate_callback(legacy_callback)
            self.legacy_callback = legacy_callback
            PyEval_SetTrace(legacy_trace_callback, self)
            lp_eval_frame_hook_acquire(
                <Py_tracefunc>legacy_trace_callback, legacy_frame_tracing)
            update_legacy_lines()
        else:
            self.mon_state.register(self.handle_line_event,
                                    self.handle_return_event,
                                    self.handle_yield_event,
                                    self.handle_raise_event,
                                    self.handle_reraise_event)

    cpdef _handle_disable_event(self, prof):
        cdef TraceCallback* legacy_callback
        self._remove_active(prof)
        if not self._active.empty():
            return
        # Only use the legacy trace-callback system if Python < 3.12 or
        # if explicitly requested with `LINE_PROFILER_CORE=legacy`;
        # otherwise, use `sys.monitoring`
        # see: https://docs.python.org/3/library/sys.monitoring.html
        if USE_LEGACY_TRACE:
            legacy_callback = self.legacy_callback
            restore_callback(legacy_callback)
            free_callback(legacy_callback)
            self.legacy_callback = NULL
            lp_eval_frame_hook_release()
            update_legacy_lines()
        else:
            # Let other tools using the tool ID (now or later) receive the
            # events we disabled for ourselves again (freeing the tool ID
            # doesn't reset them)
            restart_disabled_events()
            self.mon_state.deregister()

    property wrap_trace:
        def __get__(self):
            return bool(self._wrap_trace)
        def __set__(self, wrap_trace):
            if wrap_trace and not self._wrap_trace:
                # The wrapped callbacks need the events we may have
                # disabled while not wrapping
                restart_disabled_events()
            self._wrap_trace = 1 if wrap_trace else 0
            self._update_state()
            lp_hook_changed()
            update_legacy_lines()

    property set_frame_local_trace:
        def __get__(self):
            return bool(self._set_frame_local_trace)
        def __set__(self, set_frame_local_trace):
            # Note: as noted in `LineProfiler.__doc__`, there is no
            # point in tempering with `.f_trace` when using
            # `sys.monitoring`... so just set it to false
            self._set_frame_local_trace = (
                1 if set_frame_local_trace and USE_LEGACY_TRACE else 0)


cdef inline object on_line_event(
        _LineProfilerManager manager, object code, int lineno):
    """
    Handle a :py:attr:`!sys.monitoring.events.LINE` event.

    Returns:
        :py:data:`sys.monitoring.DISABLE` if the event isn't needed at
        the location, else :py:data:`None`
    """
    cdef bint profiled = inner_trace_callback(
        1, &manager._active, code, lineno, NULL)
    if manager._wrap_trace:
        manager.mon_state.call_callback(_LINE_EVENT, code, lineno, None, False)
    elif not profiled:
        # Not being profiled and no wrapped callbacks need the event:
        # stop it from firing here at all
        note_events_disabled()
        return _DISABLE
    return None


cdef inline object on_exit_event(
        _LineProfilerManager manager, int event_id, object code,
        int offset, object obj, bint can_disable):
    """
    Handle a frame-exit (e.g. via returning or yielding) event.

    Returns:
        :py:data:`sys.monitoring.DISABLE` if the event isn't needed at
        the location and ``can_disable`` is true, else :py:data:`None`
    """
    # Note: the line number isn't needed for exit events
    cdef bint profiled = inner_trace_callback(
        0, &manager._active, code, -1, NULL)
    if manager._wrap_trace:
        manager.mon_state.call_callback(event_id, code, offset, obj, True)
        return None
    if profiled or not can_disable:
        return None
    note_events_disabled()
    return _DISABLE


cdef class LineProfiler(_LineProfilerBase):
    """
    Time the execution of lines of Python code.

    This is the Cython base class for
    :py:class:`line_profiler.line_profiler.LineProfiler`.

    Arguments:
        *functions (function)
            Function objects to be profiled.
        wrap_trace (bool | None)
            What to do for existing :py:mod:`sys` trace callbacks when
            an instance is :py:meth:`.enable`-ed:

            :py:data:`True`:
                *Wrap around* said callbacks: when our profiling trace
                callbacks run, they call the corresponding existing
                callbacks (where applicable).
            :py:data:`False`:
                *Suspend* said callbacks as long as
                :py:class:`LineProfiler` instances are enabled.
            :py:data:`None` (default):
                For the first instance created, resolves to

                :py:data:`True`
                    If the environment variable
                    :envvar:`LINE_PROFILER_WRAP_TRACE` is set to any of
                    ``{'1', 'on', 'true', 'yes'}`` (case-insensitive).

                :py:data:`False`
                    Otherwise.

                If other instances already exist, the value is inherited
                therefrom.

            In any case, when all instances are :py:meth:`.disable`-ed,
            the :py:mod:`sys` trace system is restored to the state from
            when the first instance was :py:meth:`.enable`-ed.
            See the :ref:`caveats <warning-trace-caveats>` and also the
            :ref:`extra explanation <note-wrap_trace>`.
        set_frame_local_trace (bool | None)
            When using the
            :ref:`"legacy" trace system <note-backends>`), what to do
            when entering a function or code block (i.e. an event of
            type :c:data:`PyTrace_CALL` or ``'call'`` is encountered)
            when an instance is :py:meth:`.enable`-ed:

            :py:data:`True`:
                Set the frame's :py:attr:`~frame.f_trace` to
                an object associated with the profiler.
            :py:data:`False`:
                Don't do so.
            :py:data:`None` (default):
                For the first instance created, resolves to

                :py:data:`True`
                    If the environment variable
                    :envvar:`LINE_PROFILER_SET_FRAME_LOCAL_TRACE` is set
                    to any of ``{'1', 'on', 'true', 'yes'}``
                    (case-insensitive).

                :py:data:`False`
                    Otherwise.

                If other instances already exist, the value is inherited
                therefrom.

            Only the frames which are traced get the events: on Python
            3.10 and 3.11, those of code which no active profiler
            profiles run untraced (unless :py:attr:`.wrap_trace` is
            true, Cython code is profiled, or a profile function is set,
            see :py:func:`sys.setprofile`), so their
            :py:attr:`~frame.f_trace` is left as it is.
            See the :ref:`caveats <warning-trace-caveats>` and also the
            :ref:`extra explanation <note-set_frame_local_trace>`.

    Example:
        >>> import copy
        >>> import line_profiler
        >>> # Create a LineProfiler instance
        >>> self = line_profiler.LineProfiler()
        >>> # Wrap a function
        >>> copy_fn = self(copy.copy)
        >>> # Call the function
        >>> copy_fn(self)
        >>> # Inspect internal properties
        >>> self.functions
        >>> self.c_last_time
        >>> self.c_code_map
        >>> self.code_map
        >>> self.last_time
        >>> # Print stats
        >>> self.print_stats()

    .. _warning-trace-caveats:

    Warning:
        * Setting :py:attr:`.wrap_trace` and/or
          :py:attr:`.set_frame_local_trace` helps with using
          :py:class:`LineProfiler` cooperatively with other tools, like
          coverage and debugging tools, especially when using the
          :ref:`"legacy" trace system <note-backends>`.  However, these
          parameters should be considered **experimental** and to be
          used at one's own risk -- because tools generally assume that
          they have sole control over system-wide tracing (if using
          "legacy" tracing), or at least over the
          :py:mod:`sys.monitoring` tool ID it acquired.
        * When setting :py:attr:`.wrap_trace` and
          :py:attr:`.set_frame_local_trace`, they are set process-wide
          for all instances.

    .. _note-backends:

    Note:
        There are two "cores"/"backends" for :py:class:`LineProfiler`
        between which users can choose:

        ``'new'``, ``'sys.monitoring'``, or ``'sysmon'``
            Use :py:mod:`sys.monitoring` events and callbacks.  Only
            available on (and is the default for) Python 3.12 and newer.
        ``'old'``, ``'legacy'``, or ``'ctrace'``
            Use the `"legacy" trace system`_ (:py:func:`sys.gettrace`,
            :py:func:`sys.settrace`, and :c:func:`PyEval_SetTrace`).
            Default for Python < 3.12.

        Where both cores are available, the user can choose between the
        two by supplying a suitable value to the environment variable
        :envvar:`LINE_PROFILER_CORE`.

    .. _note-timer:

    Note:
        On x86-64 Linux, the timings are taken with the CPU's timestamp
        counter (TSC), which is cheaper to read than
        :c:func:`clock_gettime`, where the kernel uses it as its clock
        source (it is calibrated, in ~1.5ms, when the first instance is
        created).  To time with :c:func:`clock_gettime` instead, set the
        environment variable :envvar:`LINE_PROFILER_TSC` to ``0`` (or
        any of ``{'off', 'false', 'no'}``, case-insensitive).  If the
        kernel stops using the TSC as its clock source while the
        timings are taken, :py:meth:`.get_stats` warns that they may be
        inaccurate.

    .. _note-wrap_trace:

    Note:
        More on :py:attr:`.wrap_trace`:

        * In general, Python allows for trace callbacks to unset
          themselves, either intentionally (via
          ``sys.settrace(None)`` or
          ``sys.monitoring.register_callback(..., None)``) or if they
          error out.  If the wrapped/cached trace callbacks do so,
          profiling would continue, but:

          * The cached callbacks are cleared and are no longer called,
            and
          * The trace callbacks are unset when all profiler instances
            are :py:meth:`.disable`-ed.
        * If a wrapped/cached frame-local
          :ref:`"legacy" trace callable <note-backends>`
          (:py:attr:`~frame.f_trace`) sets
          :py:attr:`~frame.f_trace_lines` to false in a frame to
          disable local line events, :py:attr:`~.frame.f_trace_lines`
          is restored (so that profiling can continue), but said
          callable will no longer receive said events.
        * Likewise, wrapped/cached :py:mod:`sys.monitoring` callbacks
          can also disable events:

          * At *specific code locations* by returning
            :py:data:`sys.monitoring.DISABLE`;
          * By calling :py:func:`sys.monitoring.set_events` and
            changing the *global event set*; or
          * By calling :py:func:`sys.monitoring.register_callback` and
            *replacing itself* with alternative callbacks (or
            :py:data:`None`).

          When that happens, said disabling acts are again suitably
          intercepted so that line profiling continues, but:

          * Said callbacks will no longer receive the corresponding
            events, and
          * The :py:mod:`sys.monitoring` callbacks and event set are
            updated correspondingly when all profiler instances are
            :py:meth:`.disable`-ed.

          Note that:

          * As with when line profiling is not used, if 
            :py:func:`sys.monitoring.restart_events` is called, the list
            of code locations where events are suppressed is cleared,
            and the wrapped/cached callbacks will once again receive
            events from the
            previously-:py:data:`~sys.monitoring.DISABLE`-d locations.
          * Callbacks which only listen to and alter code-object-local
            events (via :py:func:`sys.monitoring.set_local_events`) do
            not interfere with line profiling, and such changes are
            therefore not intercepted.

    .. _note-set_frame_local_trace:

    Note:
        More on :py:attr:`.set_frame_local_trace`:

        * Since frame-local trace functions is no longer a useful
          concept in the new :py:mod:`sys.monitoring`-based system
          (see also the :ref:`Note on "cores" <note-backends>`), the
          parameter/attribute always resolves to :py:data:`False` when
          using the new :py:class:`LineProfiler` core.
        * With the :ref:`"legacy" trace system <note-backends>`, when
          :py:class:`LineProfiler` instances are :py:meth:`.enable`-ed,
          :py:func:`sys.gettrace` returns an object which manages
          profiling on the thread between all active profiler instances.
          Said object has the same call signature as callables that
          :py:func:`sys.settrace` takes, so that pure-Python code which
          temporarily overrides the trace callable (e.g.
          :py:meth:`doctest.DocTestRunner.run`) can function with
          profiling.  After the object is restored with
          :py:func:`sys.settrace` by said code:

          * If :py:attr:`set_frame_local_trace` is true, line
            profiling resumes *immediately*, because the object has
            already been set to the frame's :py:attr:`~frame.f_trace`.
          * However, if :py:attr:`set_frame_local_trace` is false,
            line profiling only resumes *upon entering another code
            block* (e.g. by calling a callable), because trace
            callables set via :py:func:`sys.settrace` is only called
            for ``'call'`` events (see the `C implementation`_ of
            :py:mod:`sys`).

    .. _C implementation: https://github.com/python/cpython/blob/\
6cb20a219a860eaf687b2d968b41c480c7461909/Python/sysmodule.c#L1124
    .. _"legacy" trace system: https://github.com/python/cpython/blob/\
3.13/Python/legacy_tracing.c
    """
    # These are shared between instances and threads
    if _CAN_USE_SYS_MONITORING:
        # Note: just in case we ever need to override this, e.g. for
        # testing
        tool_id = sys.monitoring.PROFILER_ID  # type: ClassVar[int]
    else:
        # Note: the value doesn't matter here... but set it to be
        # consistent (because the value is public API)
        tool_id = 2
    # type: ClassVar[dict[int, _LineProfilerManager]], int = thread id
    _managers = {}

    def __init__(self, *functions,
                 wrap_trace=None, set_frame_local_trace=None):
        self.functions = []
        self.code_hash_map = {}
        self.dupes_map = {}
        self.timer_unit = hpTimerUnit()
        # Create a data store for thread-local objects
        # https://docs.python.org/3/library/threading.html#thread-local-data
        self.threaddata = threading.local()
        if wrap_trace is not None:
            self.wrap_trace = wrap_trace
        if set_frame_local_trace is not None:
            self.set_frame_local_trace = set_frame_local_trace

        for func in functions:
            self.add_function(func)

    # These three are shared between instances, but thread-local
    # (Ideally speaking they could've been class attributes...)

    property wrap_trace:
        def __get__(self):
            return self._manager.wrap_trace
        def __set__(self, wrap_trace):
            # Make sure we have a manager
            manager = self._manager
            # Sync values between all thread states
            for manager in self._managers.values():
                manager.wrap_trace = wrap_trace

    property set_frame_local_trace:
        def __get__(self):
            return self._manager.set_frame_local_trace
        def __set__(self, set_frame_local_trace):
            # Make sure we have a manager
            manager = self._manager
            # Sync values between all thread states
            for manager in self._managers.values():
                manager.set_frame_local_trace = set_frame_local_trace

    property _manager:
        def __get__(self):
            thread_id = PyThread_get_thread_ident()
            try:
                return self._managers[thread_id]
            except KeyError:
                pass
            # First profiler instance on the thread, get the correct
            # `wrap_trace` and `set_frame_local_trace` values and set up
            # a `_LineProfilerManager`
            try:
                manager, *_ = self._managers.values()
            except ValueError:
                # First thread in the interpretor: load default values
                # from the environment (at package startup time)
                wrap_trace = WRAP_TRACE
                set_frame_local_trace = SET_FRAME_LOCAL_TRACE
            else:
                # Fetch the values from an existing manager
                wrap_trace = manager.wrap_trace
                set_frame_local_trace = manager.set_frame_local_trace
            self._managers[thread_id] = manager = _LineProfilerManager(
                self.tool_id, wrap_trace, set_frame_local_trace)
            return manager

    def enable(self):
        self._manager._handle_enable_event(self)

    def __cinit__(self, *args, **kwargs):
        # Choose the timer if it hasn't been yet (see `_tsc_status()`)
        init_timer()
        self._ticks_to_units = hpTimerTicksToUnits()

    def __dealloc__(self):
        global _blocks_generation
        cdef ProfileEntry *entry
        cdef Block *block
        cdef size_t i, j
        cdef bint removed_blocks = False
        for i in range(self._entries.size()):
            entry = self._entries[i]
            block = find_block(entry.block_hash)
            if block != NULL:
                for j in range(block.entries.size()):
                    if block.entries[j] == entry:
                        block.entries.erase(block.entries.begin() + j)
                        break
                if block.entries.empty():
                    # No profiler profiles the block anymore
                    _blocks.erase(block.block_hash)
                    del block
                    removed_blocks = True
            del entry
        self._entries.clear()
        if removed_blocks:
            # Invalidate the pointers to the freed blocks cached on the
            # code objects
            # Note: the trace callbacks don't hold on to blocks across
            # anything which can run Python code (and thus deallocate
            # profilers), so there's no dangling pointer in use
            _blocks_generation += 1

    cdef list _register_lines(self, Py_hash_t block_hash, object linenos):
        cdef Block *block = get_or_add_block(block_hash)
        cdef ProfileEntry *entry = NULL
        cdef size_t i
        for i in range(block.entries.size()):
            if block.entries[i].profiler == <PyObject *>self:
                entry = block.entries[i]
                break
        if entry == NULL:
            # Note: the entry references the instance without holding a
            # reference, and is removed from the block when the instance
            # is deallocated
            entry = new ProfileEntry(<PyObject *>self, block_hash)
            block.entries.push_back(entry)
            self._entries.push_back(entry)
        new_linenos = []
        for lineno in linenos:
            if entry.register_line(lineno):
                new_linenos.append(lineno)
        # The code may be running untraced (or without line events), or
        # be Cython code (see _LineProfilerManager._trace_all)
        for manager in self._managers.values():
            (<_LineProfilerManager>manager)._update_state()
        lp_hook_changed()
        update_legacy_lines()
        return new_linenos

    cpdef disable(self):
        cdef size_t i
        cdef unsigned long ident = PyThread_get_thread_ident()
        # Forget the lines last executed (there'll be no events to record
        # their times)
        for i in range(self._entries.size()):
            self._entries[i].clear_last_lines(ident)
        self._threads_with_last_time.add(ident)
        self._manager._handle_disable_event(self)

    def reset_stats(self):
        """
        Reset the currently accumulated timings information.
        """
        it = self._c_code_map.begin()
        while it != self._c_code_map.end():
            cython.operator.dereference(it).second.clear()
            cython.operator.preincrement(it)

    def get_stats(self):
        """
        Returns:
            :py:class:`LineStats` object containing the timings.
        """
        cdef dict cmap = self.c_code_map

        if not hpTimerIsReliable():
            warn("The kernel has stopped using the CPU's timestamp "
                 'counter (TSC) as its clock source, deeming it unstable; '
                 'the timings, which were taken with the TSC, may be '
                 'inaccurate (set the environment variable '
                 'LINE_PROFILER_TSC=0 to profile without it, see '
                 'LineProfiler)')

        all_entries = {}
        for code in self.code_hash_map:
            entries = []
            for entry in self.code_hash_map[code]:
                entries.extend(cmap[entry].values())
            key = label(code)

            # Merge duplicate line numbers, which occur for branch
            # entrypoints like `if`
            entries_by_lineno = all_entries.setdefault(key, {})

            for line_dict in entries:
                 _, lineno, total_time, nhits = line_dict.values()
                 orig_nhits, orig_total_time = entries_by_lineno.get(
                     lineno, (0, 0))
                 entries_by_lineno[lineno] = (orig_nhits + nhits,
                                              orig_total_time + total_time)

        # Aggregate the timing data
        stats = {
            key: sorted((line, nhits, time)
                        for line, (nhits, time) in entries_by_lineno.items())
            for key, entries_by_lineno in all_entries.items()}
        return LineStats(stats, self.timer_unit)


cdef inline bint is_profiled(
        Block *block, vector[PyObject *] *instances) noexcept:
    """
    Returns:
        Whether any of the ``instances`` profiles the code ``block``
    """
    cdef size_t i, j
    if block == NULL:
        return False
    for i in range(block.entries.size()):
        for j in range(deref(instances).size()):
            if deref(instances)[j] == block.entries[i].profiler:
                return True
    return False


cdef int legacy_frame_tracing(PyObject *traceobj, PyObject *code) noexcept:
    """
    Whether the frame evaluation hook is to trace the frames of ``code``
    on the thread whose :py:class:`_LineProfilerManager` is ``traceobj``
    (see eval_frame_hook.h): if a profiler active on it profiles the
    code, or if it is to trace all code (see
    :py:attr:`_LineProfilerManager._trace_all`).
    """
    cdef _LineProfilerManager manager = <_LineProfilerManager><object>traceobj
    if manager._trace_all:
        return True
    return is_profiled(get_block(<object>code), &manager._active)


@cython.boundscheck(False)
@cython.wraparound(False)
cdef inline bint inner_trace_callback(
        int is_line_event, vector[PyObject *] *instances, object code,
        int lineno, PyFrameObject *py_frame):
    """
    The basic building block for the trace callbacks.

    Arguments:
        is_line_event (bool)
            Whether it is a line event, else the exit (e.g. returning or
            yielding) from the code
        lineno (int)
            Line number of the line event (unused for exit events)
        py_frame (PyFrameObject *)
            The frame of the event (legacy tracing), else NULL

    Returns:
        Whether the location is profiled by any of the ``instances``
    """
    cdef Block *block = get_block(code)
    cdef ProfileEntry *entry
    cdef LastLine *last
    cdef LineData *line
    cdef PY_LONG_LONG time = 0
    cdef bint has_time = False
    cdef unsigned long ident = 0
    cdef const void *frame_key = NULL
    cdef size_t i, j, ninstances
    cdef int index = -1  # (Only used for line events)

    if block == NULL:
        return False
    ninstances = deref(instances).size()
    for i in range(block.entries.size()):
        entry = block.entries[i]
        # Only the active profilers record anything
        for j in range(ninstances):
            if deref(instances)[j] == entry.profiler:
                break
        else:
            continue
        if is_line_event:
            index = entry.line_index(lineno)
            if index < 0:
                continue
        if not has_time:
            time = hpTimer()
            ident = PyThread_get_thread_ident()
            has_time = True
            # frame_key identifies whose last-line record to use: the
            # executing frame, so that the records of recursive calls to
            # a function don't overwrite those of the calls further up
            # the stack
            # Note: Cython functions don't get frames of their own under
            # sys.monitoring, so the key is the frame of the Python code
            # calling them (and the times of their direct recursive calls
            # are still lost)
            if py_frame != NULL:
                frame_key = <const void *>py_frame
            else:
                frame_key = get_current_frame_key()
        if is_line_event:
            last = entry.get_last_line(ident, frame_key)
        else:
            last = entry.find_last_line(ident, frame_key)
            if last == NULL:
                # There is no last_time record to delete; it may have
                # already been deleted if we are profiling a generator
                # that is being pumped past its end.
                continue
        if last.line_index >= 0:
            line = &entry.lines[last.line_index]
            line.nhits += 1
            line.total_time += time - last.time
        if is_line_event:
            last.line_index = index
            # Get the time again. This way, we don't record much time
            # wasted in this function.
            last.time = hpTimer()
        else:
            # We are returning from a function, not executing a line.
            # Delete the last_time record.
            entry.remove_last_line(last)
    # (We only get the time if some instance is profiling the location)
    return has_time


cdef extern int legacy_trace_callback(
        object manager, PyFrameObject *py_frame, int what, PyObject *arg):
    """
    The :c:func:`PyEval_SetTrace` callback.

    References:
       https://github.com/python/cpython/blob/de2a4036/Include/cpython/\
pystate.h#L16
    """
    cdef _LineProfilerManager manager_ = <_LineProfilerManager>manager
    cdef int result
    cdef int recursion_guard = manager_.recursion_guard
    cdef PyObject *code

    if what == PyTrace_CALL:
        # Any code using the `sys.gettrace()`-`sys.settrace()` paradigm
        # (e.g. to temporarily suspend or alter tracing) will cause line
        # events to not be passed to the global trace callback (i.e.
        # `manager`) for the rest of the frame, e.g.
        #     >>> callback = sys.gettrace()
        #     >>> sys.settrace(None)
        #     >>> try:  # Tracing suspended here
        #     ...     ...
        #     ... finally:
        #     ...     # Tracing object restored here, but line event
        #     ...     # tracing is disabled before the next function
        #     ...     # call because that's what the default trace
        #     ...     # trampoline works
        #     ...     sys.settrace(callback)
        # To circumvent this, set the local `.f_trace` upon entering a
        # frame (if not already set), so that tracing can restart upon
        # the restoration with `sys.settrace()`
        if manager_._set_frame_local_trace:
            set_local_trace(<PyObject *>manager_, py_frame)
        # (Profiled code may not have local line events yet, see
        # update_legacy_lines())
        if _legacy_lines_localized:
            code = <PyObject *>PyFrame_GetCode(py_frame)
            localize_lines(<object>code)
            Py_XDECREF(code)
    elif what == PyTrace_LINE or what == PyTrace_RETURN:
        code = <PyObject *>PyFrame_GetCode(py_frame)
        # Note: the line number isn't needed for return events
        inner_trace_callback((what == PyTrace_LINE),
                             &manager_._active,
                             <object>code,
                             PyFrame_GetLineNumber(py_frame)
                             if what == PyTrace_LINE else -1,
                             py_frame)
        Py_XDECREF(code)

    # Call the trace callback that we're wrapping around where
    # appropriate
    if manager_._wrap_trace:
        # Due to how the frame-local callback could be set to the active
        # `_LineProfilerManager` or a wrapper object (see
        # `set_local_trace()`), wrap the callback call to make sure that
        # we don't recurse back here
        # Note: `call_callback()` reports errors through its return value
        # (it doesn't raise), so there's no need for a try-finally
        manager_.recursion_guard = 1
        result = call_callback(
            <PyObject *>_disable_line_events, manager_.legacy_callback,
            py_frame, what, arg)
        manager_.recursion_guard = recursion_guard
    else:
        result = 0

    # Prevent other trace functions from overwritting `manager`;
    # if there is a frame-local trace function, create a wrapper calling
    # both it and `manager`
    if manager_._set_frame_local_trace:
        set_local_trace(<PyObject *>manager_, py_frame)
    return result
