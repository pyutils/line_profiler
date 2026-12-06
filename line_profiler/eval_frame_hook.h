/*
 * With the legacy trace system on Python 3.10 and 3.11: a frame evaluation
 * function (see PEP 523) running the frames of code which no profiler
 * active on their thread profiles untraced (i.e. at full speed, without
 * any events), while line_profiler's trace callback is the thread's only
 * trace function.
 *
 * Each evaluation loop copies whether to trace (the `.use_tracing` of its
 * `CFrame`) from its caller's when it starts, and back into it when it
 * returns; so the hook sets it in the caller's before evaluating a frame,
 * and back to the caller's own afterwards (deciding it anew if what is
 * profiled may have changed in the meantime, see `lp_hook_changed()`).
 * On 3.11, setting a frame evaluation function also stops Python calls
 * from being inlined, so that each frame gets an evaluation loop.
 *
 * The frames called by an untraced frame only get traced if they are
 * evaluated by the hook, so if it stops evaluating frames while profiling
 * (see `lp_hook_bypass()`), all the frames are traced from then on (as
 * they would have been without the hook):
 * - If the default frame evaluation function is set again (e.g. by a
 *   debugger), which is noticed when a frame evaluated by the hook
 *   returns.  (Until then, the frames called by the frame which set it are
 *   only traced if their callers are.)
 * - On 3.11, if the frames get too deep (see `LP_MAX_HOOKED_DEPTH`).
 */
#ifndef LINE_PROFILER_EVAL_FRAME_HOOK_H
#define LINE_PROFILER_EVAL_FRAME_HOOK_H

#include "Python_wrapper.h"

/* Whether to trace the frames of `code` on the thread whose trace
 * function's object is `traceobj` (line_profiler's trace callback's) */
typedef int (*lp_tracing_decision)(PyObject *traceobj, PyObject *code);

#if (PY_VERSION_HEX >= 0x030a0000 && PY_VERSION_HEX < 0x030c0000 \
     && !defined(PYPY_VERSION))
#   define LP_HAVE_EVAL_FRAME_HOOK 1
#   if PY_VERSION_HEX >= 0x030b0000  // 3.11
typedef struct _PyInterpreterFrame lp_frame_t;
typedef _PyCFrame lp_cframe_t;
#       define LP_TRACING 255  // (Or'ed into the opcodes)
/* The deepest (in Python frames) that frames are evaluated with the hook
 * set: since then Python calls aren't inlined, each frame takes up C stack
 * (as on 3.10), so where the recursion limit was raised past the default
 * (this), deeper frames would overflow the C stack where 3.11 wouldn't */
#       define LP_MAX_HOOKED_DEPTH 1000
#   else
typedef PyFrameObject lp_frame_t;
typedef CFrame lp_cframe_t;
#       define LP_TRACING 1
#   endif

static _PyFrameEvalFunction lp_prev_eval_frame = NULL;
static Py_tracefunc lp_tracefunc = NULL;
static lp_tracing_decision lp_decision = NULL;
static int lp_hook_users = 0;
/* Whether `lp_eval_frame()` is set, or called by another frame
 * evaluation function set since (which it then can't be removed from,
 * and mustn't call, see `lp_eval_frame_hook_acquire()`) */
static int lp_hook_in_chain = 0;
/* Whether it stopped deciding what is traced, until it is next acquired */
static int lp_hook_bypassed = 0;
static unsigned long lp_hook_epoch = 0;

/* Whether the hook decides what the thread traces */
static inline int
lp_hook_applies(PyThreadState *tstate)
{
    return (!lp_hook_bypassed && tstate->c_tracefunc == lp_tracefunc
            && !tstate->c_profilefunc && !tstate->tracing);
}

/* Whether the thread traces (as without the hook) */
static inline int
lp_canonical_tracing(PyThreadState *tstate)
{
    return ((tstate->c_tracefunc || tstate->c_profilefunc)
            && !tstate->tracing) ? LP_TRACING : 0;
}

/* The code of the frame run by the thread's innermost evaluation loop,
 * NULL if none (or, on 3.11, if it runs more than that frame, from before
 * the hook was set) */
static inline PyObject *
lp_running_code(PyThreadState *tstate)
{
#   if PY_VERSION_HEX >= 0x030b0000
    struct _PyInterpreterFrame *frame = tstate->cframe->current_frame;
    return (frame && frame->is_entry) ? (PyObject *)frame->f_code : NULL;
#   else
    return tstate->frame ? (PyObject *)tstate->frame->f_code : NULL;
#   endif
}

static inline int
lp_tracing(PyThreadState *tstate, PyObject *code)
{
    return (code == NULL || lp_decision(tstate->c_traceobj, code))
           ? LP_TRACING : 0;
}

static PyObject *lp_eval_frame(PyThreadState *, lp_frame_t *, int);

/* Stop deciding what is traced (until next acquired), tracing all the
 * frames it ran untraced (and those calling them), and remove the hook
 * (so that, on 3.11, Python calls are inlined again) unless another frame
 * evaluation function was set since */
static void
lp_hook_bypass(void)
{
    PyInterpreterState *interp = PyInterpreterState_Get();
    PyThreadState *tstate;
    lp_cframe_t *cframe;
    lp_hook_bypassed = 1;
    if (_PyInterpreterState_GetEvalFrameFunc(interp) == lp_eval_frame) {
        _PyInterpreterState_SetEvalFrameFunc(
            interp, lp_prev_eval_frame ? lp_prev_eval_frame
                                       : _PyEval_EvalFrameDefault);
        lp_hook_in_chain = 0;
    }
    for (tstate = PyInterpreterState_ThreadHead(interp); tstate != NULL;
            tstate = PyThreadState_Next(tstate)) {
        if (tstate->c_tracefunc != lp_tracefunc || tstate->c_profilefunc) {
            continue;  // (Not ones the hook decided for)
        }
        cframe = tstate->cframe;
        /* (During a trace call, CPython restores the innermost one
         * afterwards) */
        if (tstate->tracing && cframe != &tstate->root_cframe) {
            cframe = cframe->previous;
        }
        for (; cframe != NULL; cframe = cframe->previous) {
            cframe->use_tracing = LP_TRACING;
            /* (Up to the thread's root one, whose `.previous` CPython 3.10
             * leaves uninitialized) */
            if (cframe == &tstate->root_cframe) break;
        }
    }
}

/* Whether the hook stopped deciding what is traced (bypassing it if the
 * default frame evaluation function was set since) */
static inline int
lp_hook_stopped(PyThreadState *tstate)
{
    if (!lp_hook_bypassed && _PyInterpreterState_GetEvalFrameFunc(
            tstate->interp) == _PyEval_EvalFrameDefault) {
        lp_hook_in_chain = 0;
        lp_hook_bypass();
    }
    return lp_hook_bypassed;
}

static PyObject *
lp_eval_frame(PyThreadState *tstate, lp_frame_t *frame, int throwflag)
{
    if (lp_hook_users == 0) {
        _PyFrameEvalFunction prev = lp_prev_eval_frame
            ? lp_prev_eval_frame
            : _PyEval_EvalFrameDefault;

        if (_PyInterpreterState_GetEvalFrameFunc(tstate->interp)
                == lp_eval_frame) {
            _PyInterpreterState_SetEvalFrameFunc(tstate->interp, prev);
            lp_hook_in_chain = 0;
        }

        return prev(tstate, frame, throwflag);
    }

    lp_cframe_t *cframe = tstate->cframe;
    unsigned long epoch = lp_hook_epoch;
    int applies = lp_hook_applies(tstate), caller_tracing = 0;
    PyObject *result;
#   ifdef LP_MAX_HOOKED_DEPTH
    if (!lp_hook_bypassed
            && (tstate->recursion_limit - tstate->recursion_remaining
                > LP_MAX_HOOKED_DEPTH)) {
        lp_hook_bypass();
        applies = 0;
    }
#   endif
    if (applies) {
        caller_tracing = cframe->use_tracing;
        cframe->use_tracing = lp_tracing(tstate, (PyObject *)frame->f_code);
    }
    result = (lp_prev_eval_frame ? lp_prev_eval_frame
                                 : _PyEval_EvalFrameDefault)(
        tstate, frame, throwflag);
    if (applies) {
        /* (The frame copied its `.use_tracing` back into `cframe`) */
        if (!lp_hook_applies(tstate) || lp_hook_stopped(tstate)) {
            caller_tracing = lp_canonical_tracing(tstate);
        }
        else if (epoch != lp_hook_epoch && !caller_tracing) {
            /* Only ever start tracing the caller here: a caller which
             * wasn't evaluated by the hook copies its `.use_tracing` into
             * its own caller (which may be profiled) when it returns */
            caller_tracing = lp_tracing(tstate, lp_running_code(tstate));
        }
        cframe->use_tracing = caller_tracing;
    }
    return result;
}

/* To be called when what is profiled may have changed: the callers of the
 * running frames decide anew when these return, and the frame running on
 * each thread is traced if it now should be */
static void
lp_hook_changed(void)
{
    PyThreadState *tstate;
    int gc_was_enabled;
    lp_hook_epoch++;
    if (!lp_hook_users || lp_hook_stopped(PyThreadState_Get())) return;
    /* Nothing in the loop may run Python code (which may e.g. end other
     * threads, freeing their states): the decisions don't, unless the
     * garbage collector runs finalizers */
    gc_was_enabled = PyGC_Disable();
    for (tstate = PyInterpreterState_ThreadHead(PyInterpreterState_Get());
            tstate != NULL; tstate = PyThreadState_Next(tstate)) {
        if (lp_hook_applies(tstate)
                && lp_tracing(tstate, lp_running_code(tstate))) {
            tstate->cframe->use_tracing = LP_TRACING;
        }
    }
    if (gc_was_enabled) PyGC_Enable();
}

static void
lp_eval_frame_hook_acquire(Py_tracefunc tracefunc,
                           lp_tracing_decision decision)
{
    PyInterpreterState *interp = PyInterpreterState_Get();
    _PyFrameEvalFunction current = _PyInterpreterState_GetEvalFrameFunc(interp);
    lp_tracefunc = tracefunc;
    lp_decision = decision;
    if (!lp_hook_users++) {
        lp_hook_bypassed = 0;
        if (current == _PyEval_EvalFrameDefault) lp_hook_in_chain = 0;
        /* If another function was set since it was last released, and
         * calls it, it is still in the chain (and calling that one would
         * make them call each other endlessly); otherwise, chain any other
         * one (e.g. a debugger's) */
        if (!lp_hook_in_chain) {
            lp_prev_eval_frame = (
                current == _PyEval_EvalFrameDefault ? NULL : current);
            _PyInterpreterState_SetEvalFrameFunc(interp, lp_eval_frame);
            lp_hook_in_chain = 1;
        }
    }
    lp_hook_changed();
}

static void
lp_eval_frame_hook_release(void)
{
    PyInterpreterState *interp = PyInterpreterState_Get();
    /* (Unless another one was set since, which may call this one) */
    if (lp_hook_users > 0 && !--lp_hook_users
            && _PyInterpreterState_GetEvalFrameFunc(interp) == lp_eval_frame) {
        _PyInterpreterState_SetEvalFrameFunc(
            interp, lp_prev_eval_frame ? lp_prev_eval_frame
                                       : _PyEval_EvalFrameDefault);
        lp_hook_in_chain = 0;
    }
}

#else
#   define LP_HAVE_EVAL_FRAME_HOOK 0
static inline void lp_hook_changed(void) {}
static inline void
lp_eval_frame_hook_acquire(Py_tracefunc tracefunc,
                           lp_tracing_decision decision)
{ (void)tracefunc; (void)decision; }
static inline void lp_eval_frame_hook_release(void) {}
#endif

#endif  // LINE_PROFILER_EVAL_FRAME_HOOK_H
