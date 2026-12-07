#include "Python.h"

/* The following timer code comes from Python 2.5.2's _lsprof.c */

#if !defined(HAVE_LONG_LONG)
#error "This module requires long longs!"
#endif

/*
 * Why the timer is or isn't the CPU's timestamp counter (TSC), as
 * returned by hpTimerInit()
 */
#define LP_TSC_USED 0
/* (LINE_PROFILER_TSC=0) */
#define LP_TSC_DISALLOWED 1
/* (Not x86-64 Linux with GCC or Clang, or the TSC isn't invariant) */
#define LP_TSC_UNSUPPORTED 2
/* (The kernel doesn't use it as its clock source, or that can't be
 * read) */
#define LP_TSC_NOT_CLOCKSOURCE 3
/* (Its frequency couldn't be measured reliably) */
#define LP_TSC_CALIBRATION_FAILED 4

/*** Selection of a high-precision timer ***/

#ifdef MS_WINDOWS

#include <windows.h>

PY_LONG_LONG
hpTimer(void)
{
        LARGE_INTEGER li;
        QueryPerformanceCounter(&li);
        return li.QuadPart;
}

double
hpTimerUnit(void)
{
        LARGE_INTEGER li;
        if (QueryPerformanceFrequency(&li))
                return 1.0 / li.QuadPart;
        else
                return 0.000001;  /* unlikely */
}

#elif (defined(PYOS_OS2) && defined(PYCC_GCC))

#include <sys/time.h>

PY_LONG_LONG
hpTimer(void)
{
        struct timeval tv;
        PY_LONG_LONG ret;
        gettimeofday(&tv, (struct timezone *)NULL);
        ret = tv.tv_sec;
        ret = ret * 1000000 + tv.tv_usec;
        return ret;
}

double
hpTimerUnit(void)
{
        return 0.000001;
}

#else

#include <sys/resource.h>
#include <sys/times.h>

/*
 * On x86-64 Linux, time with the CPU's timestamp counter (TSC) where it
 * is reliable, which is much cheaper to read than clock_gettime()
 * (~7ns vs. ~17ns, and there are two reads per line event).
 */
#if defined(__linux__) && defined(__x86_64__) \
        && (defined(__GNUC__) || defined(__clang__))
#   define LINE_PROFILER_HAVE_TSC 1
#   include <cpuid.h>
#   include <fcntl.h>
#   include <sched.h>
#   include <string.h>
#   include <unistd.h>
#   include <x86intrin.h>
#endif

#ifdef LINE_PROFILER_HAVE_TSC
static int lp_use_tsc = 0;
#endif
/* Nanoseconds per tick of hpTimer() */
static double lp_ticks_to_ns = 1.0;

static inline PY_LONG_LONG
clock_ns(void)
{
        /* (Zeroed in case of failure, which is practically impossible
         * with CLOCK_MONOTONIC, and too costly to check for here) */
        struct timespec ts = {0, 0};
        clock_gettime(CLOCK_MONOTONIC, &ts);
        return (PY_LONG_LONG)ts.tv_sec * 1000000000 + (PY_LONG_LONG)ts.tv_nsec;
}

static inline PY_LONG_LONG
hpTimer(void)
{
#ifdef LINE_PROFILER_HAVE_TSC
        /* Note: unlike in calibrate_tsc(), the TSC isn't read in program
         * order (see ordered_tsc()), so each read may be off by as much
         * as the CPU executes out of order (tens of ns, and similarly at
         * both ends of a timing).  Ordering the reads would cost ~7ns more
         * per read, making profiled code ~25% slower, and would add to
         * (not subtract from) the profiler's own overhead that ends up in
         * the timings: e.g. on a Zen 4, a line taking ~12ns unprofiled is
         * timed at ~40ns per hit instead of ~30ns (~47ns with
         * clock_gettime()). */
        if (lp_use_tsc)
                return (PY_LONG_LONG)__rdtsc();
#endif
        return clock_ns();
}

double
hpTimerUnit(void)
{
        return 0.000000001;
}

#ifdef LINE_PROFILER_HAVE_TSC
/*
 * The CPUID leaf (the value of EAX passed to the CPUID instruction) for
 * "Advanced Power Management Information", and the bit of EDX that it
 * sets if the TSC is invariant, i.e. ticks at a constant rate regardless
 * of frequency scaling and power states (P-, C- and T-states).
 *
 * Note: the meaning of each bit depends on the leaf, e.g. bit 8 of EDX
 * means something else entirely for leaf 7 (structured extended
 * features).
 *
 * References:
 *     Intel 64 and IA-32 Architectures Software Developer's Manual,
 *     Vol. 2A, CPUID, "Initial EAX Value 80000007H" (and Vol. 3B,
 *     section "Invariant TSC");
 *     AMD64 Architecture Programmer's Manual, Vol. 3, appendix E,
 *     "CPUID Fn8000_0007_EDX", bit 8 "TscInvariant";
 *     Linux's X86_FEATURE_CONSTANT_TSC and X86_FEATURE_NONSTOP_TSC,
 *     which are set from the same bit (arch/x86/kernel/cpu/).
 */
#define CPUID_LEAF_POWER_MANAGEMENT 0x80000007u
#define CPUID_EDX_INVARIANT_TSC (1u << 8)

/*
 * The file giving the kernel's current clock source (which the tests
 * replace with a stand-in, see hpTimerInit())
 */
static char lp_clocksource_file[4096] =
        "/sys/devices/system/clocksource/clocksource0/current_clocksource";

/*
 * Whether the TSC ticks at a constant rate, regardless of frequency
 * scaling and power states
 */
static int
tsc_is_invariant(void)
{
        unsigned int eax, ebx, ecx, edx;
        /* (__get_cpuid() fails if the CPU doesn't have the leaf) */
        return __get_cpuid(CPUID_LEAF_POWER_MANAGEMENT,
                           &eax, &ebx, &ecx, &edx)
                && (edx & CPUID_EDX_INVARIANT_TSC);
}

/*
 * Whether the kernel trusts the TSC as its clock source (which it doesn't
 * when e.g. the TSCs aren't synchronized between CPUs, as on some VMs;
 * and its watchdog may stop trusting it at any time, if it drifts from
 * another clock).
 *
 * Returns: 1 if it does, 0 if it doesn't, -1 if that can't be read (e.g.
 * in a sandbox, or with no file descriptors left)
 */
static int
clocksource_is_tsc(void)
{
        char clocksource[64] = {0};
        ssize_t size;
        /* (Without blocking, in case the file is e.g. a FIFO) */
        int fd = open(lp_clocksource_file, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
        if (fd < 0)
                return -1;
        size = read(fd, clocksource, sizeof(clocksource) - 1);
        close(fd);
        if (size <= 0)
                return -1;
        return strncmp(clocksource, "tsc", 3) == 0
                && (clocksource[3] == '\n' || clocksource[3] == '\0');
}

/*
 * Parameters of the calibration of the TSC (see calibrate_tsc()): the
 * number of measurements, which must all agree; the number of attempts at
 * them; the least and most time spanned by each (see
 * calibration_window()); the maximum uncertainty of each, relative to the
 * time it spans; and the most ticks to wait for a window to end (in case
 * the clock stalls).
 */
#define TSC_CALIBRATION_MEASUREMENTS 5
#define TSC_CALIBRATION_ATTEMPTS 15
#define TSC_CALIBRATION_MIN_WINDOW_NS 200000
#define TSC_CALIBRATION_MAX_WINDOW_NS 2000000
#define TSC_CALIBRATION_MAX_UNCERTAINTY 1e-3
#define TSC_CALIBRATION_MAX_WAIT_TICKS 2000000000ull

/*
 * Read the TSC in program order.  RDTSC isn't serializing: it can be
 * executed before the preceding instructions have completed (e.g. the
 * read of the TSC by a preceding clock_gettime()), or after the following
 * ones have started.  The LFENCE before it makes it wait for the
 * preceding instructions, and the one after it keeps the following ones
 * from starting before it (Intel SDM, Vol. 2B, RDTSC).  LFENCE is
 * dispatch-serializing on Intel CPUs, and on AMD ones which report so
 * (CPUID 8000_0021h:EAX[2], as recent ones do) or have bit 1 of MSR
 * C001_1029 set (AMD's "Software Techniques for Managing Speculation"),
 * which Linux sets at boot on the earlier ones (X86_FEATURE_LFENCE_RDTSC).
 * (RDTSCP;LFENCE, which Linux prefers for its own ordered reads of the
 * TSC, would do as well, but RDTSCP needs checking for (CPUID
 * 8000_0001h:EDX[27]), as some hypervisors hide it.)
 */
static inline unsigned long long
ordered_tsc(void)
{
        unsigned long long ticks;
        _mm_lfence();
        ticks = __rdtsc();
        _mm_lfence();
        return ticks;
}

/*
 * Read the raw monotonic clock, which the TSC is calibrated against:
 * unlike CLOCK_MONOTONIC, it isn't slewed to keep in step with NTP (by
 * up to ~10% for a while, when correcting a large offset), so the TSC
 * ticks at a constant rate relative to it.
 *
 * Returns: whether it could be read
 */
static inline int
raw_clock_ns(PY_LONG_LONG *ns)
{
        struct timespec ts;
        if (clock_gettime(CLOCK_MONOTONIC_RAW, &ts) != 0)
                return 0;
        *ns = (PY_LONG_LONG)ts.tv_sec * 1000000000 + (PY_LONG_LONG)ts.tv_nsec;
        return 1;
}

/*
 * A reading of the raw monotonic clock, and the TSC (with its uncertainty,
 * in ticks) at the time of the reading; `ok` is false if the clock
 * couldn't be read, or the TSC seemed to go backwards (if the thread moved
 * to a CPU whose TSC is behind, which the kernel wouldn't use as its clock
 * source)
 */
typedef struct {
        unsigned long long ticks;
        PY_LONG_LONG ns;
        unsigned long long uncertainty;
        int ok;
} ClockSample;

/*
 * Read the clock between two reads of the TSC, so that the TSC at the
 * time of the reading is known to within the time between them (which is
 * long if e.g. the thread is descheduled in between).
 */
static ClockSample
sample_clock(void)
{
        ClockSample sample;
        unsigned long long before, after;
        before = ordered_tsc();
        sample.ok = raw_clock_ns(&sample.ns);
        after = ordered_tsc();
        if (after < before)
                sample.ok = 0;
        sample.uncertainty = after - before;
        sample.ticks = before + sample.uncertainty / 2;
        return sample;
}

/*
 * The (shorter) time for each measurement of calibrate_tsc() to span: long
 * enough for the uncertainty of the samples at its ends (about the time it
 * takes to read the clock) to be well within
 * TSC_CALIBRATION_MAX_UNCERTAINTY of it.  That's the least, TSC_CALIBRATION_MIN_WINDOW_NS, where reading the
 * clock takes ~30ns (as with Linux's vDSO), but more where it's slower
 * (e.g. on a VM, or if it's a system call).
 *
 * Returns: the time in ns, 0 if the clock can't be read, or so slowly that
 * no window up to TSC_CALIBRATION_MAX_WINDOW_NS would do
 */
static PY_LONG_LONG
calibration_window(void)
{
        PY_LONG_LONG first, last, read_ns = -1, needed;
        int batch, i;
        /* (The least of a few batches, in case of interruptions) */
        for (batch = 0; batch < 4; batch++) {
                if (!raw_clock_ns(&first))
                        return 0;
                for (i = 0; i < 8; i++) {
                        if (!raw_clock_ns(&last))
                                return 0;
                }
                if (read_ns < 0 || (last - first) / 8 < read_ns)
                        read_ns = (last - first) / 8;
        }
        /* What's needed for the two samples (each taking a read of the
         * clock and of the TSC, ~10ns), and twice that if possible */
        needed = (PY_LONG_LONG)(2 * (read_ns + 10)
                                / TSC_CALIBRATION_MAX_UNCERTAINTY);
        if (needed > TSC_CALIBRATION_MAX_WINDOW_NS)
                return 0;
        if (2 * needed < TSC_CALIBRATION_MIN_WINDOW_NS)
                return TSC_CALIBRATION_MIN_WINDOW_NS;
        if (2 * needed > TSC_CALIBRATION_MAX_WINDOW_NS)
                return TSC_CALIBRATION_MAX_WINDOW_NS;
        return 2 * needed;
}

/*
 * Measure the nanoseconds per TSC tick, against the raw monotonic clock.
 *
 * Each measurement compares the TSC and the clock at the start and end of
 * a window; the thread being descheduled in the window doesn't matter,
 * but being descheduled while sampling them does (e.g. if it were
 * descheduled for 1ms between reading the clock and the TSC at the start
 * of a 2ms window, the TSC would be measured as ticking half as fast as it
 * does).  Hence measurements with too uncertain samples are rejected, so
 * that each of the rest is within TSC_CALIBRATION_MAX_UNCERTAINTY / 2 of
 * the rate of the TSC relative to the clock (plus ~5e-5, as the TSC may
 * only advance in steps of ~10ns, e.g. on AMD Zen CPUs), and any two
 * within TSC_CALIBRATION_MAX_UNCERTAINTY of each other.  If they aren't,
 * something else is amiss (e.g. a hypervisor interfering with the TSC),
 * and the TSC isn't used.  The windows alternate between two lengths, so
 * that errors which don't scale with them (e.g. if the TSC read at the end
 * of each window were offset, as if on a CPU whose TSC is behind) differ
 * between the measurements, and are caught too.
 *
 * Takes ~1.5ms (5 windows of 0.2ms or 0.4ms) where reading the clock is
 * fast.
 *
 * Returns: the nanoseconds per tick, or 0 if the measurements were too
 * uncertain or don't agree
 */
static double
calibrate_tsc(void)
{
        double factors[TSC_CALIBRATION_MEASUREMENTS], factor;
        ClockSample start, end;
        PY_LONG_LONG window = calibration_window(), length, now;
        unsigned long long elapsed;
        int n = 0, attempt, i;
        if (window <= 0)  /* (Too slow to read, or can't be) */
                return 0.0;
        for (attempt = 0; attempt < TSC_CALIBRATION_ATTEMPTS
                        && n < TSC_CALIBRATION_MEASUREMENTS; attempt++) {
                length = window * (1 + n % 2);
                start = sample_clock();
                if (!start.ok)
                        continue;
                do {
                        if (!raw_clock_ns(&now))
                                return 0.0;
                } while (now - start.ns < length
                         && __rdtsc() - start.ticks
                            < TSC_CALIBRATION_MAX_WAIT_TICKS);
                end = sample_clock();
                if (!end.ok || end.ticks <= start.ticks
                                || end.ns - start.ns < length)
                        continue;
                elapsed = end.ticks - start.ticks;
                if ((double)(start.uncertainty + end.uncertainty)
                                > TSC_CALIBRATION_MAX_UNCERTAINTY
                                  * (double)elapsed)
                        continue;
                factor = (double)(end.ns - start.ns) / (double)elapsed;
                /* (Insertion sort, for the median) */
                for (i = n++; i > 0 && factors[i - 1] > factor; i--)
                        factors[i] = factors[i - 1];
                factors[i] = factor;
        }
        if (n < TSC_CALIBRATION_MEASUREMENTS
                        || factors[n - 1] - factors[0]
                        > TSC_CALIBRATION_MAX_UNCERTAINTY * factors[0])
                return 0.0;
        return factors[n / 2];
}

/*
 * Choose the timer (see hpTimerInit()), with `lp_clocksource_file` set
 *
 * Returns: why the TSC is or isn't used (an LP_TSC_* value)
 */
static int
choose_timer(int allow_tsc)
{
        double ticks_to_ns;
        if (!allow_tsc)
                return LP_TSC_DISALLOWED;
        if (!tsc_is_invariant())
                return LP_TSC_UNSUPPORTED;
        if (clocksource_is_tsc() != 1)
                return LP_TSC_NOT_CLOCKSOURCE;
        ticks_to_ns = calibrate_tsc();
        /* Sanity check: 100MHz to 20GHz (also rejects a failed
         * calibration) */
        if (!(ticks_to_ns > 0.05 && ticks_to_ns < 10.0))
                return LP_TSC_CALIBRATION_FAILED;
        lp_ticks_to_ns = ticks_to_ns;
        lp_use_tsc = 1;
        return LP_TSC_USED;
}

/* Whether the timer is being chosen (1), or has been (2) */
static int lp_timer_state = 0;
/* Why the TSC is or isn't used (once chosen) */
static int lp_tsc_status = LP_TSC_UNSUPPORTED;
#endif

/*
 * Choose the timer, and calibrate the TSC if it is chosen; must be called
 * before hpTimer() is used.  Only the first call does anything (the
 * timings taken with one timer can't be compared with those of another),
 * the later ones just return the choice.  Where the TSC is calibrated,
 * the first call takes ~1.5ms, so it is left until the first profiler is
 * created, rather than done when line_profiler is imported.
 *
 * It's thread-safe: other threads calling it meanwhile wait for the
 * first call to finish (which, with the GIL, can't happen, since the
 * first call doesn't release it), and see its results (so that their
 * profilers' timings are converted consistently).
 *
 * Arguments:
 *     allow_tsc: whether to use the TSC where it's reliable
 *     clocksource_file: a file to read the kernel's clock source from
 *         instead of the usual one (for testing), or NULL
 *
 * Returns: why the timer is or isn't the TSC (an LP_TSC_* value)
 */
int
hpTimerInit(int allow_tsc, const char *clocksource_file)
{
#ifdef LINE_PROFILER_HAVE_TSC
        int idle = 0;
        if (__atomic_load_n(&lp_timer_state, __ATOMIC_ACQUIRE) == 2)
                return lp_tsc_status;
        if (__atomic_compare_exchange_n(&lp_timer_state, &idle, 1, 0,
                                        __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
                if (clocksource_file != NULL) {
                        strncpy(lp_clocksource_file, clocksource_file,
                                sizeof(lp_clocksource_file) - 1);
                }
                lp_tsc_status = choose_timer(allow_tsc);
                __atomic_store_n(&lp_timer_state, 2, __ATOMIC_RELEASE);
        }
        else {
                while (__atomic_load_n(&lp_timer_state, __ATOMIC_ACQUIRE) != 2)
                        sched_yield();
        }
        return lp_tsc_status;
#else
        (void)clocksource_file;
        return allow_tsc ? LP_TSC_UNSUPPORTED : LP_TSC_DISALLOWED;
#endif
}

/*
 * Whether the timer is (still) reliable: the kernel may stop using the
 * TSC as its clock source at any time, if its watchdog finds that it
 * drifts from another clock.  Switching timers then would leave the
 * profilers with timings in different units, so this is only checked
 * when the timings are retrieved (it reads a file in /sys), to warn about
 * them.  (If the file can't be read, e.g. in a sandbox, it can't tell, and
 * assumes so.)
 */
int
hpTimerIsReliable(void)
{
#ifdef LINE_PROFILER_HAVE_TSC
        return !(__atomic_load_n(&lp_timer_state, __ATOMIC_ACQUIRE) == 2
                 && lp_use_tsc)
                || clocksource_is_tsc() != 0;
#else
        return 1;
#endif
}

/* Multiply hpTimer() differences by this to convert them to
 * hpTimerUnit()s */
double
hpTimerTicksToUnits(void)
{
        return lp_ticks_to_ns;
}

#endif

#if defined(MS_WINDOWS) || (defined(PYOS_OS2) && defined(PYCC_GCC))
int
hpTimerInit(int allow_tsc, const char *clocksource_file)
{
        (void)clocksource_file;
        return allow_tsc ? LP_TSC_UNSUPPORTED : LP_TSC_DISALLOWED;
}

int
hpTimerIsReliable(void)
{
        return 1;
}

double
hpTimerTicksToUnits(void)
{
        return 1.0;
}
#endif
