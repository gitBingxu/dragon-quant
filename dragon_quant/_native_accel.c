/*
 * Native (C/CPython extension) fast paths for review-account replay data prep
 * and read-only Context freezing.
 *
 * Design constraints:
 * - Standard public C API only (Python 3.10+); no private CPython symbols.
 * - Exact compatibility fast path only: inputs outside the verified value
 *   domains return the fallback sentinel (or None) so the Python implementation
 *   keeps the original semantics. Exceptions/memory errors always propagate.
 * - Float arithmetic keeps the historical order and IEEE double semantics
 *   (no fast-math); float sums replicate CPython 3.12+ compensated sum()
 *   exactly (Neumaier/Kahan-Babuska cs_add/cs_to_double).
 */
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <math.h>
#include <stdint.h>
#include <string.h>
#include <stdio.h>
#include <stdlib.h>

/* ── stats (informational; GIL-protected) ──────────────────────────────── */
static unsigned long long st_enrich_calls = 0;
static unsigned long long st_enrich_rows = 0;
static unsigned long long st_enrich_fallbacks = 0;
static unsigned long long st_copy_rows_calls = 0;
static unsigned long long st_copy_rows_total = 0;
static unsigned long long st_rows_equal_calls = 0;
static unsigned long long st_copy_rows_flat_calls = 0;
static unsigned long long st_rows_equal_flat_calls = 0;
static unsigned long long st_bar_snapshot_calls = 0;
static unsigned long long st_bar_prefix_calls = 0;
static unsigned long long st_freeze_calls = 0;
static unsigned long long st_freeze_nodes = 0;

/* ── module globals ────────────────────────────────────────────────────── */
static PyObject *g_mappingproxy = NULL;
static PyObject *g_fallback = NULL;
static PyObject *g_kbar_type = NULL;

static PyObject *g_key_date = NULL;
static PyObject *g_key_open = NULL;
static PyObject *g_key_high = NULL;
static PyObject *g_key_low = NULL;
static PyObject *g_key_close = NULL;
static PyObject *g_key_pct = NULL;
static PyObject *g_key_volume = NULL;
static PyObject *g_key_turnover = NULL;
static PyObject *g_key_amount = NULL;
static PyObject *g_key_ma5 = NULL;
static PyObject *g_key_ma10 = NULL;
static PyObject *g_key_ma20 = NULL;
static PyObject *g_key_volume_ma5 = NULL;
static PyObject *g_key_amount_ma5 = NULL;
static PyObject *g_key_turnover_ma5 = NULL;
static PyObject *g_key_prev_close = NULL;
static PyObject *g_key_prev_volume = NULL;
static PyObject *g_key_prev_high = NULL;
static PyObject *g_key_prev_low = NULL;
static PyObject *g_key_open_gap_pct = NULL;
static PyObject *g_key_close_to_ma5_pct = NULL;
static PyObject *g_key_low_touch_ma5 = NULL;
static PyObject *g_key_is_one_word_board = NULL;
static PyObject *g_key_is_limit_up_close = NULL;
static PyObject *g_key_return_3d = NULL;
static PyObject *g_key_return_5d = NULL;
static PyObject *g_key_max_drawdown_5d = NULL;
static PyObject *g_key_avg_amplitude_5 = NULL;

static PyObject *g_attr_timestamp = NULL;
static PyObject *g_attr_open = NULL;
static PyObject *g_attr_high = NULL;
static PyObject *g_attr_low = NULL;
static PyObject *g_attr_close = NULL;
static PyObject *g_attr_pct = NULL;
static PyObject *g_attr_volume = NULL;
static PyObject *g_attr_turnover = NULL;
static PyObject *g_attr_amount = NULL;

/* KBar dataclass field order (matches dataclasses.asdict output order). */
#define BAR_FIELD_COUNT 11
static PyObject *g_bar_attr_names[BAR_FIELD_COUNT];

/* ── version-accurate built-in sum() for exact float/small-int sequences ── */
/*
 * DQ_SUM_PY_VERSION_HEX exists so tests can compile the 3.10/3.11 and
 * 3.12/3.13 branches against a CPython source-derived Python oracle on a
 * single installed Python (3.14). Production builds use PY_VERSION_HEX.
 */
#ifndef DQ_SUM_PY_VERSION_HEX
#define DQ_SUM_PY_VERSION_HEX PY_VERSION_HEX
#endif

#if DQ_SUM_PY_VERSION_HEX >= 0x030E0000
typedef struct {
    double hi;
    double lo;
} CompensatedSum;

static inline CompensatedSum
cs_add(CompensatedSum total, double x)
{
    double t = total.hi + x;
    if (fabs(total.hi) >= fabs(x)) {
        total.lo += (total.hi - t) + x;
    }
    else {
        total.lo += (x - t) + total.hi;
    }
    total.hi = t;
    return total;
}

static inline double
cs_to_double(CompensatedSum total)
{
    if (total.lo && isfinite(total.lo)) {
        return total.hi + total.lo;
    }
    return total.hi;
}
#endif

/*
 * Sum a window exactly like built-in sum() on the compiling CPython version.
 * int_flags[i] != 0 means values[i] came from an exact small int (|v| <= 1e9,
 * as enforced by read_float_attr); NULL means every item is a float.
 *
 * CPython 3.10/3.11: exact int fast path until the first float, then naive
 * left-to-right double additions (PyNumber_Add(int_sum, first_float), then
 * f_result += value for floats/ints).
 * CPython 3.12/3.13: same leading-int/first-float join; floats afterwards use
 * Neumaier cs_add, while ints are added naively to f_result without touching
 * the compensation term; cs_to_double flushes the compensation at the end.
 * CPython 3.14+(tested through 3.14): leading ints join the first float once,
 * then every float/int item uses cs_add/cs_to_double.
 * A window holds at most 20 values, so a small-int total (<= 2e10) is exactly
 * representable as a double and sequential leading-int double addition also
 * matches CPython's grouped integer fast path.
 */
static double
py_sum_numeric(const double *values, const unsigned char *int_flags,
               Py_ssize_t count)
{
    Py_ssize_t i = 0;
    long long int_sum = 0;
    while (i < count && int_flags != NULL && int_flags[i]) {
        int_sum += (long long)values[i];
        i++;
    }
    if (i == count) {
        return (double)int_sum;
    }
    /* CPython int fast path joins the first float via PyNumber_Add(int, float). */
    double total = (double)int_sum + values[i];
    i++;
#if DQ_SUM_PY_VERSION_HEX < 0x030C0000
    for (; i < count; i++) {
        total += values[i];
    }
    return total;
#elif DQ_SUM_PY_VERSION_HEX < 0x030E0000
    double comp = 0.0;
    for (; i < count; i++) {
        double x = values[i];
        if (int_flags != NULL && int_flags[i]) {
            /* CPython 3.12/3.13: f_result += (double)value (comp unchanged). */
            total += x;
        }
        else {
            double t = total + x;
            if (fabs(total) >= fabs(x)) {
                comp += (total - t) + x;
            }
            else {
                comp += (x - t) + total;
            }
            total = t;
        }
    }
    if (comp && isfinite(comp)) {
        total += comp;
    }
    return total;
#else
    CompensatedSum cs = {total, 0.0};
    for (; i < count; i++) {
        cs = cs_add(cs, values[i]);
    }
    return cs_to_double(cs);
#endif
}

/* ── Shanghai date for modern timestamps (fixed UTC+8 after 1991) ──────── */
#define SH_OFFSET_MS 28800000LL
#define MODERN_MIN_MS 694224000000LL /* 1992-01-01T00:00:00Z */
#define MODERN_MAX_MS 253402300799000LL /* 9999-12-31T23:59:59Z */
#define DAY_MS 86400000LL

static int
shanghai_date_string(int64_t ts_ms, char out[11])
{
    if (ts_ms < MODERN_MIN_MS || ts_ms > MODERN_MAX_MS) {
        return 0;
    }
    int64_t local = ts_ms + SH_OFFSET_MS;
    int64_t days = local / DAY_MS;
    /* civil_from_days (Howard Hinnant); days since 1970-01-01 */
    int64_t z = days + 719468;
    int64_t era = (z >= 0 ? z : z - 146096) / 146097;
    unsigned doe = (unsigned)(z - era * 146097);
    unsigned yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    int64_t y = (int64_t)yoe + era * 400;
    unsigned doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    unsigned mp = (5 * doy + 2) / 153;
    unsigned d = doy - (153 * mp + 2) / 5 + 1;
    unsigned m = (mp < 10) ? mp + 3 : mp - 9;
    y += (m <= 2);
    if (y < 1992 || y > 9999) {
        return 0;
    }
    int n = snprintf(out, 11, "%04d-%02d-%02d", (int)y, (int)m, (int)d);
    return n == 10;
}

/* ── enrich_daily_klines ───────────────────────────────────────────────── */
typedef struct {
    char date[11];
    Py_ssize_t idx;
    unsigned char int_flags;
    double open, high, low, close, pct, volume, turnover, amount;
    PyObject *open_o, *high_o, *low_o, *close_o, *pct_o,
             *volume_o, *turnover_o, *amount_o;
} BarIn;


static void
barin_clear(BarIn *b)
{
    Py_CLEAR(b->open_o);
    Py_CLEAR(b->high_o);
    Py_CLEAR(b->low_o);
    Py_CLEAR(b->close_o);
    Py_CLEAR(b->pct_o);
    Py_CLEAR(b->volume_o);
    Py_CLEAR(b->turnover_o);
    Py_CLEAR(b->amount_o);
}

/* 1 ok, 0 unsupported numeric type (fallback), -1 Python error.
 * Exact float is the normal domain. Exact small ints (|v| <= 1e9) are also
 * accepted: every lookback sum stays far below 2^53 so Python's int/float sum
 * and the C double Neumaier sum are bit-identical, and the original int object
 * is preserved in the row dict. */
static int
read_float_attr(PyObject *obj, PyObject *attr, double *out, PyObject **keep)
{
    PyObject *v = PyObject_GetAttr(obj, attr);
    if (v == NULL) {
        return -1;
    }
    if (PyFloat_CheckExact(v)) {
        *out = PyFloat_AS_DOUBLE(v);
        *keep = v;
        return 1;
    }
    if (PyLong_CheckExact(v)) {
        int overflow = 0;
        long long iv = PyLong_AsLongLongAndOverflow(v, &overflow);
        if (overflow || (iv == -1 && PyErr_Occurred())) {
            if (PyErr_Occurred()) {
                PyErr_Clear();
            }
            Py_DECREF(v);
            return 0;
        }
        if (iv < -1000000000LL || iv > 1000000000LL) {
            Py_DECREF(v);
            return 0;
        }
        *out = (double)iv;
        *keep = v;
        return 1;
    }
    Py_DECREF(v);
    return 0;
}

static int
read_timestamp(PyObject *obj, int64_t *out)
{
    PyObject *v = PyObject_GetAttr(obj, g_attr_timestamp);
    if (v == NULL) {
        return -1;
    }
    if (!PyLong_CheckExact(v)) {
        Py_DECREF(v);
        return 0;
    }
    int overflow = 0;
    long long ts = PyLong_AsLongLongAndOverflow(v, &overflow);
    Py_DECREF(v);
    if (overflow || (ts == -1 && PyErr_Occurred())) {
        if (PyErr_Occurred()) {
            PyErr_Clear();
        }
        return 0;
    }
    *out = (int64_t)ts;
    return 1;
}

static int
barin_less(const BarIn *a, const BarIn *b)
{
    int c = memcmp(a->date, b->date, 10);
    if (c != 0) {
        return c < 0;
    }
    return a->idx < b->idx;
}

static void
barin_sort(BarIn *arr, BarIn *tmp, Py_ssize_t n)
{
    for (Py_ssize_t width = 1; width < n; width *= 2) {
        for (Py_ssize_t left = 0; left < n; left += 2 * width) {
            Py_ssize_t mid = left + width;
            Py_ssize_t right = left + 2 * width;
            if (mid > n) mid = n;
            if (right > n) right = n;
            Py_ssize_t i = left, j = mid, k = left;
            while (i < mid && j < right) {
                if (barin_less(&arr[j], &arr[i])) {
                    tmp[k++] = arr[j++];
                }
                else {
                    tmp[k++] = arr[i++];
                }
            }
            while (i < mid) tmp[k++] = arr[i++];
            while (j < right) tmp[k++] = arr[j++];
        }
        memcpy(arr, tmp, (size_t)n * sizeof(BarIn));
    }
}

static int
dict_set_new(PyObject *dict, PyObject *key, PyObject *value)
{
    if (value == NULL) {
        return -1;
    }
    int rc = PyDict_SetItem(dict, key, value);
    Py_DECREF(value);
    return rc;
}

static PyObject *
opt_float(int has, double value)
{
    if (!has) {
        Py_RETURN_NONE;
    }
    return PyFloat_FromDouble(value);
}

static int
ma_value(const double *values, const unsigned char *int_flags,
         Py_ssize_t end_inclusive, Py_ssize_t n,
         double *out, int *has)
{
    if (end_inclusive + 1 < n) {
        *has = 0;
        return 0;
    }
    *has = 1;
    Py_ssize_t start = end_inclusive - n + 1;
    *out = py_sum_numeric(values + start,
                          int_flags != NULL ? int_flags + start : NULL,
                          n) / (double)n;
    return 0;
}

/* Returns new dict or NULL with Python error set. */
static PyObject *
build_enriched_row(BarIn *bars, double *closes, double *volumes,
                   double *amounts, double *turnovers,
                   const unsigned char *close_flags,
                   const unsigned char *volume_flags,
                   const unsigned char *amount_flags,
                   const unsigned char *turnover_flags, Py_ssize_t i)
{
    BarIn *b = &bars[i];
    PyObject *row = PyDict_New();
    if (row == NULL) {
        return NULL;
    }

#define PUT(key, expr) do { \
        PyObject *_v = (expr); \
        if (dict_set_new(row, (key), _v) < 0) { Py_DECREF(row); return NULL; } \
    } while (0)

    PUT(g_key_date, PyUnicode_FromStringAndSize(b->date, 10));
    PUT(g_key_open, Py_NewRef(b->open_o));
    PUT(g_key_high, Py_NewRef(b->high_o));
    PUT(g_key_low, Py_NewRef(b->low_o));
    PUT(g_key_close, Py_NewRef(b->close_o));
    PUT(g_key_pct, Py_NewRef(b->pct_o));
    PUT(g_key_volume, Py_NewRef(b->volume_o));
    PUT(g_key_turnover, Py_NewRef(b->turnover_o));
    PUT(g_key_amount, Py_NewRef(b->amount_o));

    double ma5 = 0.0, ma10 = 0.0, ma20 = 0.0;
    double vma5 = 0.0, ama5 = 0.0, tma5 = 0.0;
    int has_ma5 = 0, has_ma10 = 0, has_ma20 = 0;
    int has_vma5 = 0, has_ama5 = 0, has_tma5 = 0;
    ma_value(closes, close_flags, i, 5, &ma5, &has_ma5);
    ma_value(closes, close_flags, i, 10, &ma10, &has_ma10);
    ma_value(closes, close_flags, i, 20, &ma20, &has_ma20);
    ma_value(volumes, volume_flags, i, 5, &vma5, &has_vma5);
    ma_value(amounts, amount_flags, i, 5, &ama5, &has_ama5);
    ma_value(turnovers, turnover_flags, i, 5, &tma5, &has_tma5);

    PUT(g_key_ma5, opt_float(has_ma5, ma5));
    PUT(g_key_ma10, opt_float(has_ma10, ma10));
    PUT(g_key_ma20, opt_float(has_ma20, ma20));
    PUT(g_key_volume_ma5, opt_float(has_vma5, vma5));
    PUT(g_key_amount_ma5, opt_float(has_ama5, ama5));
    PUT(g_key_turnover_ma5, opt_float(has_tma5, tma5));

    int has_prev = (i > 0);
    double prev_close_d = has_prev ? closes[i - 1] : 0.0;
    PUT(g_key_prev_close, has_prev ? Py_NewRef(bars[i - 1].close_o) : Py_NewRef(Py_None));
    PUT(g_key_prev_volume, has_prev ? Py_NewRef(bars[i - 1].volume_o) : Py_NewRef(Py_None));
    PUT(g_key_prev_high, has_prev ? Py_NewRef(bars[i - 1].high_o) : Py_NewRef(Py_None));
    PUT(g_key_prev_low, has_prev ? Py_NewRef(bars[i - 1].low_o) : Py_NewRef(Py_None));

    /* open_gap_pct */
    if (has_prev && prev_close_d != 0.0 && prev_close_d > 0.0) {
        PUT(g_key_open_gap_pct,
            PyFloat_FromDouble((b->open / prev_close_d - 1.0) * 100.0));
    }
    else {
        PUT(g_key_open_gap_pct, Py_NewRef(Py_None));
    }
    /* close_to_ma5_pct */
    if (has_ma5 && ma5 != 0.0 && ma5 > 0.0) {
        PUT(g_key_close_to_ma5_pct,
            PyFloat_FromDouble((b->close / ma5 - 1.0) * 100.0));
    }
    else {
        PUT(g_key_close_to_ma5_pct, Py_NewRef(Py_None));
    }
    /* low_touch_ma5 */
    {
        int touch = (has_ma5 && ma5 != 0.0 && b->low <= ma5 * 1.01);
        PUT(g_key_low_touch_ma5, PyBool_FromLong(touch));
    }
    PUT(g_key_is_one_word_board, PyBool_FromLong(b->high == b->low));
    PUT(g_key_is_limit_up_close,
        PyBool_FromLong(b->pct >= 9.9 && b->close == b->high));

    /* return_3d / return_5d */
    if (i + 1 <= 3) {
        PUT(g_key_return_3d, Py_NewRef(Py_None));
    }
    else {
        double base = closes[i - 3];
        if (base <= 0.0) {
            PUT(g_key_return_3d, Py_NewRef(Py_None));
        }
        else {
            PUT(g_key_return_3d,
                PyFloat_FromDouble((closes[i] / base - 1.0) * 100.0));
        }
    }
    if (i + 1 <= 5) {
        PUT(g_key_return_5d, Py_NewRef(Py_None));
    }
    else {
        double base = closes[i - 5];
        if (base <= 0.0) {
            PUT(g_key_return_5d, Py_NewRef(Py_None));
        }
        else {
            PUT(g_key_return_5d,
                PyFloat_FromDouble((closes[i] / base - 1.0) * 100.0));
        }
    }

    /* max_drawdown_5d */
    {
        Py_ssize_t lo = (i >= 4) ? i - 4 : 0;
        double peak = bars[lo].high;
        double max_dd = 0.0;
        for (Py_ssize_t k = lo; k <= i; k++) {
            double high = bars[k].high;
            if (high > peak) {
                peak = high;
            }
            if (peak > 0.0) {
                double val = (bars[k].low / peak - 1.0) * 100.0;
                if (val < max_dd) {
                    max_dd = val;
                }
            }
        }
        PUT(g_key_max_drawdown_5d, PyFloat_FromDouble(max_dd));
    }

    /* avg_amplitude_5 */
    {
        Py_ssize_t lo = (i >= 4) ? i - 4 : 0;
        double vals[5];
        Py_ssize_t count = 0;
        for (Py_ssize_t k = lo; k <= i; k++) {
            double base;
            if (k > 0 && closes[k - 1] != 0.0) {
                base = closes[k - 1];
            }
            else {
                base = closes[k];
            }
            if (base != 0.0 && base > 0.0) {
                vals[count++] = (bars[k].high - bars[k].low) / base * 100.0;
            }
        }
        if (count == 0) {
            PUT(g_key_avg_amplitude_5, Py_NewRef(Py_None));
        }
        else {
            /* avg_amplitude values are always floats (`/` in Python). */
            PUT(g_key_avg_amplitude_5,
                PyFloat_FromDouble(py_sum_numeric(vals, NULL, count) / (double)count));
        }
    }
#undef PUT
    return row;
}

static PyObject *
native_enrich_klines(PyObject *self, PyObject *klines)
{
    (void)self;
    st_enrich_calls++;
    /* Only exact list/tuple are accepted. In particular, never call
     * PySequence_Fast here: it would consume a one-shot generator before a
     * later fallback, and it can borrow items from a mutable list. */
    int is_list = PyList_CheckExact(klines);
    int is_tuple = PyTuple_CheckExact(klines);
    if (!is_list && !is_tuple) {
        st_enrich_fallbacks++;
        Py_RETURN_NONE;
    }
    Py_ssize_t n = is_list ? PyList_GET_SIZE(klines)
                           : PyTuple_GET_SIZE(klines);
    if (n == 0) {
        return PyList_New(0);
    }
    if (g_kbar_type == NULL) {
        st_enrich_fallbacks++;
        Py_RETURN_NONE;
    }
    if ((size_t)n > SIZE_MAX / sizeof(PyObject *)) {
        PyErr_NoMemory();
        return NULL;
    }
    PyObject **items = malloc((size_t)n * sizeof(PyObject *));
    if (items == NULL) {
        PyErr_NoMemory();
        return NULL;
    }
    /* Strong-reference snapshot of the exact sequence, validated against the
     * exact KBar type before any attribute getter can run. Any custom
     * sequence object / KBar subclass falls back to the Python oracle. */
    Py_ssize_t snapped = 0;
    int status = 1; /* 1 ok, 0 fallback, -1 error */
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject *item = is_list ? PyList_GET_ITEM(klines, i)
                                 : PyTuple_GET_ITEM(klines, i);
        if (Py_TYPE(item) != (PyTypeObject *)g_kbar_type) {
            status = 0;
            break;
        }
        Py_INCREF(item);
        items[snapped++] = item;
    }
    if (status != 1) {
        for (Py_ssize_t i = 0; i < snapped; i++) {
            Py_DECREF(items[i]);
        }
        free(items);
        st_enrich_fallbacks++;
        Py_RETURN_NONE;
    }
    if ((size_t)n > SIZE_MAX / sizeof(BarIn)) {
        for (Py_ssize_t i = 0; i < n; i++) Py_DECREF(items[i]);
        free(items);
        PyErr_NoMemory();
        return NULL;
    }
    BarIn *bars = calloc((size_t)n, sizeof(BarIn));
    BarIn *tmp = calloc((size_t)n, sizeof(BarIn));
    if (bars == NULL || tmp == NULL) {
        free(bars);
        free(tmp);
        for (Py_ssize_t i = 0; i < n; i++) Py_DECREF(items[i]);
        free(items);
        PyErr_NoMemory();
        return NULL;
    }
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject *item = items[i]; /* owned snapshot reference */
        BarIn *b = &bars[i];
        b->idx = i;
        int64_t ts = 0;
        int rc = read_timestamp(item, &ts);
        if (rc < 0) { status = -1; break; }
        if (rc == 0) { status = 0; break; }
        if (!shanghai_date_string(ts, b->date)) { status = 0; break; }
        rc = read_float_attr(item, g_attr_open, &b->open, &b->open_o);
        if (rc < 0) { status = -1; break; }
        if (rc == 0) { status = 0; break; }
        rc = read_float_attr(item, g_attr_high, &b->high, &b->high_o);
        if (rc < 0) { status = -1; break; }
        if (rc == 0) { status = 0; break; }
        rc = read_float_attr(item, g_attr_low, &b->low, &b->low_o);
        if (rc < 0) { status = -1; break; }
        if (rc == 0) { status = 0; break; }
        rc = read_float_attr(item, g_attr_close, &b->close, &b->close_o);
        if (rc < 0) { status = -1; break; }
        if (rc == 0) { status = 0; break; }
        rc = read_float_attr(item, g_attr_pct, &b->pct, &b->pct_o);
        if (rc < 0) { status = -1; break; }
        if (rc == 0) { status = 0; break; }
        rc = read_float_attr(item, g_attr_volume, &b->volume, &b->volume_o);
        if (rc < 0) { status = -1; break; }
        if (rc == 0) { status = 0; break; }
        rc = read_float_attr(item, g_attr_turnover, &b->turnover, &b->turnover_o);
        if (rc < 0) { status = -1; break; }
        if (rc == 0) { status = 0; break; }
        rc = read_float_attr(item, g_attr_amount, &b->amount, &b->amount_o);
        if (rc < 0) { status = -1; break; }
        if (rc == 0) { status = 0; break; }
        b->int_flags = 0;
        if (PyLong_CheckExact(b->open_o)) b->int_flags |= 1u << 0;
        if (PyLong_CheckExact(b->high_o)) b->int_flags |= 1u << 1;
        if (PyLong_CheckExact(b->low_o)) b->int_flags |= 1u << 2;
        if (PyLong_CheckExact(b->close_o)) b->int_flags |= 1u << 3;
        if (PyLong_CheckExact(b->pct_o)) b->int_flags |= 1u << 4;
        if (PyLong_CheckExact(b->volume_o)) b->int_flags |= 1u << 5;
        if (PyLong_CheckExact(b->turnover_o)) b->int_flags |= 1u << 6;
        if (PyLong_CheckExact(b->amount_o)) b->int_flags |= 1u << 7;
    }
    for (Py_ssize_t i = 0; i < n; i++) {
        Py_DECREF(items[i]);
    }
    free(items);
    if (status != 1) {
        for (Py_ssize_t i = 0; i < n; i++) {
            barin_clear(&bars[i]);
        }
        free(bars);
        free(tmp);
        if (status < 0) {
            return NULL;
        }
        st_enrich_fallbacks++;
        Py_RETURN_NONE; /* unsupported domain -> Python fallback */
    }
    barin_sort(bars, tmp, n);
    free(tmp);

    if ((size_t)n > SIZE_MAX / sizeof(double)) {
        for (Py_ssize_t i = 0; i < n; i++) barin_clear(&bars[i]);
        free(bars);
        PyErr_NoMemory();
        return NULL;
    }
    double *closes = malloc((size_t)n * sizeof(double));
    double *volumes = malloc((size_t)n * sizeof(double));
    double *amounts = malloc((size_t)n * sizeof(double));
    double *turnovers = malloc((size_t)n * sizeof(double));
    unsigned char *flags = malloc((size_t)n * 4);
    if (closes == NULL || volumes == NULL || amounts == NULL ||
        turnovers == NULL || flags == NULL) {
        free(closes); free(volumes); free(amounts); free(turnovers); free(flags);
        for (Py_ssize_t i = 0; i < n; i++) barin_clear(&bars[i]);
        free(bars);
        PyErr_NoMemory();
        return NULL;
    }
    unsigned char *close_flags = flags;
    unsigned char *volume_flags = flags + n;
    unsigned char *amount_flags = flags + 2 * n;
    unsigned char *turnover_flags = flags + 3 * n;
    for (Py_ssize_t i = 0; i < n; i++) {
        unsigned char f = bars[i].int_flags;
        closes[i] = bars[i].close;
        volumes[i] = bars[i].volume;
        amounts[i] = bars[i].amount;
        turnovers[i] = bars[i].turnover;
        close_flags[i] = (unsigned char)((f >> 3) & 1u);
        volume_flags[i] = (unsigned char)((f >> 5) & 1u);
        turnover_flags[i] = (unsigned char)((f >> 6) & 1u);
        amount_flags[i] = (unsigned char)((f >> 7) & 1u);
    }

    PyObject *result = PyList_New(n);
    if (result == NULL) {
        goto done_error;
    }
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject *row = build_enriched_row(
            bars, closes, volumes, amounts, turnovers,
            close_flags, volume_flags, amount_flags, turnover_flags, i);
        if (row == NULL) {
            Py_DECREF(result);
            result = NULL;
            goto done_error;
        }
        PyList_SET_ITEM(result, i, row); /* steals row */
    }
    st_enrich_rows += (unsigned long long)n;

done_error:
    free(flags);
    free(closes); free(volumes); free(amounts); free(turnovers);
    for (Py_ssize_t i = 0; i < n; i++) barin_clear(&bars[i]);
    free(bars);
    return result;
}

/* ── copy_rows (fresh per-event mutable row dicts) ─────────────────────── */
static PyObject *
native_copy_rows(PyObject *self, PyObject *rows)
{
    (void)self;
    st_copy_rows_calls++;
    if (!PyList_CheckExact(rows) && !PyTuple_CheckExact(rows)) {
        Py_RETURN_NONE;
    }
    Py_ssize_t n = PyList_CheckExact(rows) ? PyList_GET_SIZE(rows)
                                           : PyTuple_GET_SIZE(rows);
    PyObject *out = PyList_New(n);
    if (out == NULL) {
        return NULL;
    }
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject *item = PyList_CheckExact(rows) ? PyList_GET_ITEM(rows, i)
                                                 : PyTuple_GET_ITEM(rows, i);
        if (!PyDict_CheckExact(item)) {
            Py_DECREF(out);
            Py_RETURN_NONE;
        }
        PyObject *copy = PyDict_Copy(item);
        if (copy == NULL) {
            Py_DECREF(out);
            return NULL;
        }
        PyList_SET_ITEM(out, i, copy);
    }
    st_copy_rows_total += (unsigned long long)n;
    return out;
}

/* ── rows_equal (exact element equality; C loop over rows) ─────────────── */
static PyObject *
native_rows_equal(PyObject *self, PyObject *args)
{
    (void)self;
    PyObject *a;
    PyObject *b;
    if (!PyArg_ParseTuple(args, "OO", &a, &b)) {
        return NULL;
    }
    st_rows_equal_calls++;
    int a_list = PyList_CheckExact(a);
    int b_list = PyList_CheckExact(b);
    int a_tuple = PyTuple_CheckExact(a);
    int b_tuple = PyTuple_CheckExact(b);
    if (!((a_list && b_list) || (a_tuple && b_tuple))) {
        Py_RETURN_NONE;
    }
    Py_ssize_t na = a_list ? PyList_GET_SIZE(a) : PyTuple_GET_SIZE(a);
    Py_ssize_t nb = b_list ? PyList_GET_SIZE(b) : PyTuple_GET_SIZE(b);
    if (na != nb) {
        Py_RETURN_FALSE;
    }
    for (Py_ssize_t i = 0; i < na; i++) {
        PyObject *ia = a_list ? PyList_GET_ITEM(a, i) : PyTuple_GET_ITEM(a, i);
        PyObject *ib = b_list ? PyList_GET_ITEM(b, i) : PyTuple_GET_ITEM(b, i);
        int eq = PyObject_RichCompareBool(ia, ib, Py_EQ);
        if (eq < 0) {
            return NULL;
        }
        if (!eq) {
            Py_RETURN_FALSE;
        }
    }
    Py_RETURN_TRUE;
}

/* ── strict flat scalar snapshots (history rows) ───────────────────────── */
/* Exact scalar types with finite floats only. -0.0 is accepted and compared
 * bitwise so sign changes are observed; non-finite floats and every custom /
 * nested type decline the fast path (caller falls back to legacy v1). */
static int
scalar_ok(PyObject *v)
{
    if (v == Py_None || PyBool_Check(v) || PyLong_CheckExact(v) ||
        PyUnicode_CheckExact(v)) {
        return 1;
    }
    if (PyFloat_CheckExact(v)) {
        return isfinite(PyFloat_AS_DOUBLE(v));
    }
    return 0;
}

/* 1 equal, 0 different, -1 error. Strict about Python type and float bits. */
static int
scalar_equal(PyObject *a, PyObject *b)
{
    if (Py_TYPE(a) != Py_TYPE(b)) {
        return 0;
    }
    if (a == b) {
        return 1;
    }
    if (PyFloat_CheckExact(a)) {
        double da = PyFloat_AS_DOUBLE(a);
        double db = PyFloat_AS_DOUBLE(b);
        return memcmp(&da, &db, sizeof(double)) == 0;
    }
    if (PyUnicode_CheckExact(a) || PyLong_CheckExact(a)) {
        return PyObject_RichCompareBool(a, b, Py_EQ);
    }
    /* bool / None with same type and different identity (cannot happen for
     * singletons, kept explicit). */
    return 0;
}

static PyObject *
copy_flat_row(PyObject *row, int *ok)
{
    *ok = 1;
    if (!PyDict_CheckExact(row)) {
        *ok = 0;
        return NULL;
    }
    PyObject *copy = PyDict_New();
    if (copy == NULL) {
        return NULL;
    }
    Py_ssize_t pos = 0;
    PyObject *key, *value;
    while (PyDict_Next(row, &pos, &key, &value)) {
        if (!PyUnicode_CheckExact(key) || !scalar_ok(value)) {
            Py_DECREF(copy);
            *ok = 0;
            return NULL;
        }
        if (PyDict_SetItem(copy, key, value) < 0) {
            Py_DECREF(copy);
            return NULL;
        }
    }
    return copy;
}

static PyObject *
native_copy_rows_flat(PyObject *self, PyObject *rows)
{
    (void)self;
    st_copy_rows_flat_calls++;
    if (!PyList_CheckExact(rows) && !PyTuple_CheckExact(rows)) {
        Py_RETURN_NONE;
    }
    int is_list = PyList_CheckExact(rows);
    Py_ssize_t n = is_list ? PyList_GET_SIZE(rows) : PyTuple_GET_SIZE(rows);
    PyObject *out = PyList_New(n);
    if (out == NULL) {
        return NULL;
    }
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject *item = is_list ? PyList_GET_ITEM(rows, i)
                                 : PyTuple_GET_ITEM(rows, i);
        int ok = 0;
        PyObject *copy = copy_flat_row(item, &ok);
        if (copy == NULL) {
            Py_DECREF(out);
            if (!ok) {
                Py_RETURN_NONE;
            }
            return NULL;
        }
        PyList_SET_ITEM(out, i, copy);
    }
    return out;
}

static PyObject *
native_rows_equal_flat(PyObject *self, PyObject *args)
{
    (void)self;
    PyObject *a;
    PyObject *b;
    if (!PyArg_ParseTuple(args, "OO", &a, &b)) {
        return NULL;
    }
    st_rows_equal_flat_calls++;
    int a_list = PyList_CheckExact(a);
    int b_list = PyList_CheckExact(b);
    int a_tuple = PyTuple_CheckExact(a);
    int b_tuple = PyTuple_CheckExact(b);
    if (!((a_list && b_list) || (a_tuple && b_tuple))) {
        Py_RETURN_NONE;
    }
    Py_ssize_t na = a_list ? PyList_GET_SIZE(a) : PyTuple_GET_SIZE(a);
    Py_ssize_t nb = b_list ? PyList_GET_SIZE(b) : PyTuple_GET_SIZE(b);
    if (na != nb) {
        Py_RETURN_FALSE;
    }
    for (Py_ssize_t i = 0; i < na; i++) {
        PyObject *ra = a_list ? PyList_GET_ITEM(a, i) : PyTuple_GET_ITEM(a, i);
        PyObject *rb = b_list ? PyList_GET_ITEM(b, i) : PyTuple_GET_ITEM(b, i);
        if (!PyDict_CheckExact(ra) || !PyDict_CheckExact(rb)) {
            Py_RETURN_NONE;
        }
        Py_ssize_t pa = 0;
        Py_ssize_t pb = 0;
        for (;;) {
            PyObject *ka, *va, *kb, *vb;
            int ha = PyDict_Next(ra, &pa, &ka, &va);
            int hb = PyDict_Next(rb, &pb, &kb, &vb);
            if (ha != hb) {
                Py_RETURN_FALSE;
            }
            if (!ha) {
                break;
            }
            if (!PyUnicode_CheckExact(ka) || !scalar_ok(va) ||
                !PyUnicode_CheckExact(kb) || !scalar_ok(vb)) {
                Py_RETURN_NONE;
            }
            int keq = PyObject_RichCompareBool(ka, kb, Py_EQ);
            if (keq < 0) {
                return NULL;
            }
            if (!keq) {
                Py_RETURN_FALSE;
            }
            int veq = scalar_equal(va, vb);
            if (veq < 0) {
                return NULL;
            }
            if (!veq) {
                Py_RETURN_FALSE;
            }
        }
    }
    Py_RETURN_TRUE;
}

/* ── strict immutable KBar field snapshots (intraday prefix) ───────────── */
static PyObject *
bar_snapshot_tuple(PyObject *bar, PyObject *kbar_type, int *supported)
{
    *supported = 1;
    if (!PyType_Check(kbar_type) ||
        Py_TYPE(bar) != (PyTypeObject *)kbar_type) {
        *supported = 0;
        return NULL;
    }
    PyObject *tup = PyTuple_New(BAR_FIELD_COUNT);
    if (tup == NULL) {
        return NULL;
    }
    for (Py_ssize_t i = 0; i < BAR_FIELD_COUNT; i++) {
        PyObject *v = PyObject_GetAttr(bar, g_bar_attr_names[i]);
        if (v == NULL) {
            Py_DECREF(tup);
            return NULL;
        }
        if (!scalar_ok(v)) {
            Py_DECREF(v);
            Py_DECREF(tup);
            *supported = 0;
            return NULL;
        }
        PyTuple_SET_ITEM(tup, i, v);
    }
    return tup;
}

static PyObject *
native_bar_snapshots(PyObject *self, PyObject *args)
{
    (void)self;
    PyObject *bars;
    PyObject *kbar_type;
    if (!PyArg_ParseTuple(args, "OO", &bars, &kbar_type)) {
        return NULL;
    }
    st_bar_snapshot_calls++;
    if (!PyType_Check(kbar_type) ||
        (!PyList_CheckExact(bars) && !PyTuple_CheckExact(bars))) {
        Py_RETURN_NONE;
    }
    int is_list = PyList_CheckExact(bars);
    Py_ssize_t n = is_list ? PyList_GET_SIZE(bars) : PyTuple_GET_SIZE(bars);
    PyObject *out = PyList_New(n);
    if (out == NULL) {
        return NULL;
    }
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject *bar = is_list ? PyList_GET_ITEM(bars, i)
                                : PyTuple_GET_ITEM(bars, i);
        int supported = 0;
        PyObject *snap = bar_snapshot_tuple(bar, kbar_type, &supported);
        if (snap == NULL) {
            Py_DECREF(out);
            if (!supported) {
                Py_RETURN_NONE;
            }
            return NULL;
        }
        PyList_SET_ITEM(out, i, snap);
    }
    return out;
}

static PyObject *
native_bar_prefix_match(PyObject *self, PyObject *args)
{
    (void)self;
    PyObject *bars;
    PyObject *snapshots;
    PyObject *kbar_type;
    if (!PyArg_ParseTuple(args, "OOO", &bars, &snapshots, &kbar_type)) {
        return NULL;
    }
    st_bar_prefix_calls++;
    if (!PyType_Check(kbar_type) ||
        (!PyList_CheckExact(bars) && !PyTuple_CheckExact(bars)) ||
        (!PyList_CheckExact(snapshots) && !PyTuple_CheckExact(snapshots))) {
        Py_RETURN_NONE;
    }
    int bars_list = PyList_CheckExact(bars);
    int snaps_list = PyList_CheckExact(snapshots);
    Py_ssize_t n_bars = bars_list ? PyList_GET_SIZE(bars) : PyTuple_GET_SIZE(bars);
    Py_ssize_t n_snaps = snaps_list ? PyList_GET_SIZE(snapshots)
                                    : PyTuple_GET_SIZE(snapshots);
    if (n_snaps > n_bars) {
        Py_RETURN_FALSE;
    }
    for (Py_ssize_t i = 0; i < n_snaps; i++) {
        PyObject *snap = snaps_list ? PyList_GET_ITEM(snapshots, i)
                                    : PyTuple_GET_ITEM(snapshots, i);
        if (!PyTuple_CheckExact(snap) ||
            PyTuple_GET_SIZE(snap) != BAR_FIELD_COUNT) {
            Py_RETURN_NONE;
        }
        PyObject *bar = bars_list ? PyList_GET_ITEM(bars, i)
                                  : PyTuple_GET_ITEM(bars, i);
        if (Py_TYPE(bar) != (PyTypeObject *)kbar_type) {
            Py_RETURN_NONE;
        }
        for (Py_ssize_t j = 0; j < BAR_FIELD_COUNT; j++) {
            PyObject *v = PyObject_GetAttr(bar, g_bar_attr_names[j]);
            if (v == NULL) {
                return NULL;
            }
            if (!scalar_ok(v)) {
                Py_DECREF(v);
                Py_RETURN_NONE;
            }
            PyObject *expected = PyTuple_GET_ITEM(snap, j);
            int eq = scalar_equal(v, expected);
            Py_DECREF(v);
            if (eq < 0) {
                return NULL;
            }
            if (!eq) {
                Py_RETURN_FALSE;
            }
        }
    }
    Py_RETURN_TRUE;
}

/* ── freeze_plain (JSON-like exact builtins -> immutable structures) ───── */
#define FREEZE_MAX_DEPTH 400

/*
 * True when str(key) cannot execute Python code (no custom __str__/__repr__
 * callbacks on the key or its tuple contents). Anything else is declined to
 * the SDK freeze fallback before any callback can mutate the source dict.
 */
static int
freeze_key_is_callback_free(PyObject *key, int depth)
{
    if (depth > 32) {
        return 0;
    }
    if (PyUnicode_CheckExact(key) || PyLong_CheckExact(key) ||
        PyBool_Check(key) || PyFloat_CheckExact(key) || key == Py_None) {
        return 1;
    }
    if (PyTuple_CheckExact(key)) {
        Py_ssize_t n = PyTuple_GET_SIZE(key);
        for (Py_ssize_t i = 0; i < n; i++) {
            if (!freeze_key_is_callback_free(PyTuple_GET_ITEM(key, i), depth + 1)) {
                return 0;
            }
        }
        return 1;
    }
    return 0;
}

/* returns 1 ok, 0 unsupported (fallback), -1 error */
static int
freeze_inner(PyObject *value, PyObject **out,
             unsigned long long *nodes, int depth)
{
    if (depth > FREEZE_MAX_DEPTH) {
        return 0;
    }
    if (value == Py_None || PyBool_Check(value) ||
        PyLong_CheckExact(value) || PyFloat_CheckExact(value) ||
        PyUnicode_CheckExact(value)) {
        Py_INCREF(value);
        *out = value;
        (*nodes)++;
        return 1;
    }
    if (PyDict_CheckExact(value)) {
        /* Reject callback-capable keys and snapshot entries before any
         * allocation/string conversion can run GC finalizers or Python code. */
        Py_ssize_t count = PyDict_Size(value);
        if (count < 0) {
            return -1;
        }
        Py_ssize_t pos = 0;
        PyObject *key, *val;
        while (PyDict_Next(value, &pos, &key, &val)) {
            if (!freeze_key_is_callback_free(key, 0)) {
                return 0;
            }
        }
        if (count < 0 ||
            ((size_t)count > SIZE_MAX / sizeof(PyObject *) && count != 0)) {
            PyErr_NoMemory();
            return -1;
        }
        PyObject **keys = NULL;
        PyObject **vals = NULL;
        if (count > 0) {
            keys = malloc((size_t)count * sizeof(PyObject *));
            vals = malloc((size_t)count * sizeof(PyObject *));
            if (keys == NULL || vals == NULL) {
                free(keys);
                free(vals);
                PyErr_NoMemory();
                return -1;
            }
            pos = 0;
            Py_ssize_t idx = 0;
            while (PyDict_Next(value, &pos, &key, &val)) {
                if (idx >= count) {
                    break; /* defensive; dict cannot change without callbacks */
                }
                Py_INCREF(key);
                Py_INCREF(val);
                keys[idx] = key;
                vals[idx] = val;
                idx++;
            }
            count = idx;
        }
        PyObject *mapping = PyDict_New();
        int status = 1;
        if (mapping == NULL) {
            status = -1;
            goto dict_done;
        }
        for (Py_ssize_t i = 0; i < count; i++) {
            PyObject *key_obj = NULL;
            if (PyUnicode_CheckExact(keys[i])) {
                key_obj = Py_NewRef(keys[i]);
            }
            else {
                key_obj = PyObject_Str(keys[i]);
                if (key_obj == NULL) {
                    status = -1;
                    goto dict_done;
                }
            }
            PyObject *frozen_val = NULL;
            status = freeze_inner(vals[i], &frozen_val, nodes, depth + 1);
            if (status != 1) {
                Py_DECREF(key_obj);
                goto dict_done;
            }
            int rc = PyDict_SetItem(mapping, key_obj, frozen_val);
            Py_DECREF(key_obj);
            Py_DECREF(frozen_val);
            if (rc < 0) {
                status = -1;
                goto dict_done;
            }
        }
        PyObject *proxy = PyObject_CallOneArg(g_mappingproxy, mapping);
        if (proxy == NULL) {
            status = -1;
            goto dict_done;
        }
        *out = proxy;
        (*nodes)++;
        status = 1;
    dict_done:
        Py_XDECREF(mapping);
        for (Py_ssize_t i = 0; i < count; i++) {
            Py_DECREF(keys[i]);
            Py_DECREF(vals[i]);
        }
        free(keys);
        free(vals);
        return status;
    }
    if (PyList_CheckExact(value) || PyTuple_CheckExact(value)) {
        Py_ssize_t n = PyList_CheckExact(value) ? PyList_GET_SIZE(value)
                                                : PyTuple_GET_SIZE(value);
        PyObject *tup = PyTuple_New(n);
        if (tup == NULL) {
            return -1;
        }
        for (Py_ssize_t i = 0; i < n; i++) {
            PyObject *item = PyList_CheckExact(value) ? PyList_GET_ITEM(value, i)
                                                      : PyTuple_GET_ITEM(value, i);
            PyObject *frozen = NULL;
            int status = freeze_inner(item, &frozen, nodes, depth + 1);
            if (status != 1) {
                Py_DECREF(tup);
                return status;
            }
            PyTuple_SET_ITEM(tup, i, frozen); /* steals */
        }
        *out = tup;
        (*nodes)++;
        return 1;
    }
    return 0; /* MappingProxyType, dataclass, set, custom: Python fallback */
}

static PyObject *
native_freeze_plain(PyObject *self, PyObject *value)
{
    (void)self;
    st_freeze_calls++;
    PyObject *out = NULL;
    unsigned long long local_nodes = 0;
    int status = freeze_inner(value, &out, &local_nodes, 0);
    if (status < 0) {
        return NULL;
    }
    if (status == 0) {
        Py_INCREF(g_fallback);
        return g_fallback;
    }
    st_freeze_nodes += local_nodes;
    return out;
}

/* ── stats ─────────────────────────────────────────────────────────────── */
static int
stats_add(PyObject *dict, const char *name, unsigned long long value)
{
    PyObject *num = PyLong_FromUnsignedLongLong(value);
    if (num == NULL) {
        return -1;
    }
    int rc = PyDict_SetItemString(dict, name, num);
    Py_DECREF(num);
    return rc;
}

static PyObject *
native_stats(PyObject *self, PyObject *Py_UNUSED(ignored))
{
    (void)self;
    PyObject *dict = PyDict_New();
    if (dict == NULL) {
        return NULL;
    }
    if (stats_add(dict, "enrich_calls", st_enrich_calls) < 0 ||
        stats_add(dict, "enrich_rows", st_enrich_rows) < 0 ||
        stats_add(dict, "enrich_fallbacks", st_enrich_fallbacks) < 0 ||
        stats_add(dict, "copy_rows_calls", st_copy_rows_calls) < 0 ||
        stats_add(dict, "copy_rows_total", st_copy_rows_total) < 0 ||
        stats_add(dict, "rows_equal_calls", st_rows_equal_calls) < 0 ||
        stats_add(dict, "copy_rows_flat_calls", st_copy_rows_flat_calls) < 0 ||
        stats_add(dict, "rows_equal_flat_calls", st_rows_equal_flat_calls) < 0 ||
        stats_add(dict, "bar_snapshot_calls", st_bar_snapshot_calls) < 0 ||
        stats_add(dict, "bar_prefix_calls", st_bar_prefix_calls) < 0 ||
        stats_add(dict, "freeze_calls", st_freeze_calls) < 0 ||
        stats_add(dict, "freeze_nodes", st_freeze_nodes) < 0) {
        Py_DECREF(dict);
        return NULL;
    }
    return dict;
}

/* ── module definition (top-level dragon_quant._native_accel) ─────────────────────────────────────────────────── */
static PyMethodDef native_methods[] = {
    {"enrich_daily_klines", native_enrich_klines, METH_O,
     "Enrich exact-float klines to indicator rows; None means Python fallback."},
    {"copy_rows", native_copy_rows, METH_O,
     "Shallow-copy a list of exact dict rows; None means Python fallback."},
    {"rows_equal", native_rows_equal, METH_VARARGS,
     "Fast exact equality for exact list/tuple rows; None means fallback."},
    {"copy_rows_flat", native_copy_rows_flat, METH_O,
     "Validate + snapshot exact flat scalar row dicts; None means fallback."},
    {"rows_equal_flat", native_rows_equal_flat, METH_VARARGS,
     "Type/sign/order-strict compare of flat scalar rows; None means fallback."},
    {"bar_snapshots", native_bar_snapshots, METH_VARARGS,
     "Immutable KBar field snapshots; None means fallback."},
    {"bar_prefix_match", native_bar_prefix_match, METH_VARARGS,
     "Strict cached-prefix KBar field check; None means fallback."},
    {"freeze_plain", native_freeze_plain, METH_O,
     "Freeze exact JSON-like builtins; FALLBACK means Python fallback."},
    {"stats", native_stats, METH_NOARGS, "Native fast-path call counters."},
    {NULL, NULL, 0, NULL},
};

static void
native_module_free(void *module)
{
    (void)module;
    Py_CLEAR(g_mappingproxy);
    Py_CLEAR(g_fallback);
    Py_CLEAR(g_kbar_type);
    Py_CLEAR(g_key_date);
    Py_CLEAR(g_key_open);
    Py_CLEAR(g_key_high);
    Py_CLEAR(g_key_low);
    Py_CLEAR(g_key_close);
    Py_CLEAR(g_key_pct);
    Py_CLEAR(g_key_volume);
    Py_CLEAR(g_key_turnover);
    Py_CLEAR(g_key_amount);
    Py_CLEAR(g_key_ma5);
    Py_CLEAR(g_key_ma10);
    Py_CLEAR(g_key_ma20);
    Py_CLEAR(g_key_volume_ma5);
    Py_CLEAR(g_key_amount_ma5);
    Py_CLEAR(g_key_turnover_ma5);
    Py_CLEAR(g_key_prev_close);
    Py_CLEAR(g_key_prev_volume);
    Py_CLEAR(g_key_prev_high);
    Py_CLEAR(g_key_prev_low);
    Py_CLEAR(g_key_open_gap_pct);
    Py_CLEAR(g_key_close_to_ma5_pct);
    Py_CLEAR(g_key_low_touch_ma5);
    Py_CLEAR(g_key_is_one_word_board);
    Py_CLEAR(g_key_is_limit_up_close);
    Py_CLEAR(g_key_return_3d);
    Py_CLEAR(g_key_return_5d);
    Py_CLEAR(g_key_max_drawdown_5d);
    Py_CLEAR(g_key_avg_amplitude_5);
    Py_CLEAR(g_attr_timestamp);
    Py_CLEAR(g_attr_open);
    Py_CLEAR(g_attr_high);
    Py_CLEAR(g_attr_low);
    Py_CLEAR(g_attr_close);
    Py_CLEAR(g_attr_pct);
    Py_CLEAR(g_attr_volume);
    Py_CLEAR(g_attr_turnover);
    Py_CLEAR(g_attr_amount);
    for (int i = 0; i < BAR_FIELD_COUNT; i++) {
        Py_CLEAR(g_bar_attr_names[i]);
    }
}

static struct PyModuleDef native_module_def = {
    PyModuleDef_HEAD_INIT,
    "_native_accel",
    "Native C fast paths for review-account replay.",
    -1,
    native_methods,
    NULL,
    NULL,
    NULL,
    native_module_free,
};

static int
init_globals(void)
{
    PyObject *types = PyImport_ImportModule("types");
    if (types == NULL) {
        return -1;
    }
    g_mappingproxy = PyObject_GetAttrString(types, "MappingProxyType");
    Py_DECREF(types);
    if (g_mappingproxy == NULL) {
        return -1;
    }
    g_fallback = PyObject_CallNoArgs((PyObject *)&PyBaseObject_Type);
    if (g_fallback == NULL) {
        return -1;
    }
    /* Exact KBar class gates the C replay fast path. If the package model
     * cannot be imported (e.g. bare extension load), enrich falls back to the
     * Python implementation instead of failing extension import. */
    PyObject *models = PyImport_ImportModule("dragon_quant.infra.models");
    if (models != NULL) {
        PyObject *kbar = PyObject_GetAttrString(models, "KBar");
        Py_DECREF(models);
        if (kbar != NULL && PyType_Check(kbar)) {
            g_kbar_type = kbar;
        }
        else {
            Py_XDECREF(kbar);
            if (PyErr_Occurred()) {
                PyErr_Clear();
            }
        }
    }
    else {
        PyErr_Clear();
    }
#define INTERN(var, name) do { \
        var = PyUnicode_InternFromString(name); \
        if (var == NULL) return -1; \
    } while (0)
    INTERN(g_key_date, "date");
    INTERN(g_key_open, "open");
    INTERN(g_key_high, "high");
    INTERN(g_key_low, "low");
    INTERN(g_key_close, "close");
    INTERN(g_key_pct, "pct");
    INTERN(g_key_volume, "volume");
    INTERN(g_key_turnover, "turnover");
    INTERN(g_key_amount, "amount");
    INTERN(g_key_ma5, "ma5");
    INTERN(g_key_ma10, "ma10");
    INTERN(g_key_ma20, "ma20");
    INTERN(g_key_volume_ma5, "volume_ma5");
    INTERN(g_key_amount_ma5, "amount_ma5");
    INTERN(g_key_turnover_ma5, "turnover_ma5");
    INTERN(g_key_prev_close, "prev_close");
    INTERN(g_key_prev_volume, "prev_volume");
    INTERN(g_key_prev_high, "prev_high");
    INTERN(g_key_prev_low, "prev_low");
    INTERN(g_key_open_gap_pct, "open_gap_pct");
    INTERN(g_key_close_to_ma5_pct, "close_to_ma5_pct");
    INTERN(g_key_low_touch_ma5, "low_touch_ma5");
    INTERN(g_key_is_one_word_board, "is_one_word_board");
    INTERN(g_key_is_limit_up_close, "is_limit_up_close");
    INTERN(g_key_return_3d, "return_3d");
    INTERN(g_key_return_5d, "return_5d");
    INTERN(g_key_max_drawdown_5d, "max_drawdown_5d");
    INTERN(g_key_avg_amplitude_5, "avg_amplitude_5");
    INTERN(g_attr_timestamp, "timestamp");
    INTERN(g_attr_open, "open");
    INTERN(g_attr_high, "high");
    INTERN(g_attr_low, "low");
    INTERN(g_attr_close, "close");
    INTERN(g_attr_pct, "pct");
    INTERN(g_attr_volume, "volume");
    INTERN(g_attr_turnover, "turnover");
    INTERN(g_attr_amount, "amount");
#undef INTERN
    static const char *bar_attr_names[BAR_FIELD_COUNT] = {
        "timestamp", "volume", "open", "high", "low", "close",
        "chg", "pct", "turnover", "amount", "price_basis",
    };
    for (int i = 0; i < BAR_FIELD_COUNT; i++) {
        g_bar_attr_names[i] = PyUnicode_InternFromString(bar_attr_names[i]);
        if (g_bar_attr_names[i] == NULL) {
            return -1;
        }
    }
    return 0;
}

PyMODINIT_FUNC
PyInit__native_accel(void)
{
    if (init_globals() < 0) {
        native_module_free(NULL);
        return NULL;
    }
    PyObject *module = PyModule_Create(&native_module_def);
    if (module == NULL) {
        native_module_free(NULL);
        return NULL;
    }
    if (PyModule_AddObjectRef(module, "FALLBACK", g_fallback) < 0) {
        Py_DECREF(module);
        return NULL;
    }
    return module;
}
