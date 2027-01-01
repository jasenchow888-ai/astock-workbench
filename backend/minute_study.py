"""Read-only causal minute research on complete, raw local archive sessions.

This module never imports the workbench database or opens a write connection.
Its CLI records retrospective holdout results, not live forecasts or signals.
"""
import argparse
from collections import defaultdict
import datetime as dt
import hashlib
from itertools import groupby
import json
import math
from pathlib import Path
import sqlite3
from statistics import fmean

from . import rolling_models

PROTOCOL = "minute-date-holdout-v1"
HORIZONS = (1, 3, 5, 15, 30)
MIN_TRAIN, MIN_CAL, MIN_TEST = 30, 10, 10
SOURCE = "tencent_m1"
THRESHOLDS = (0.01, 0.03, 0.05, 0.10)
MINUTES = tuple(f"{m//60:02d}:{m%60:02d}" for a,b in ((571,690),(781,900)) for m in range(a,b+1))
MINUTE_SET = set(MINUTES)
FAMILIES = ("persistence", "momentum_reversion", "kalman_local_trend", "ridge")
EXTENDED_FAMILIES = ("persistence", "ewma_drift", "momentum_reversion", "kalman_local_trend", "ridge")
MINUTES_BY_SESSION = (MINUTES[:120], MINUTES[120:])


def ewma_drift(closes, horizon, alpha=0.25):
    """Causal exponentially-weighted log-return drift projection (strictly past prefix only)."""
    if len(closes) < 16:
        return None
    recent = closes[-16:]
    rets = [math.log(b / a) for a, b in zip(recent, recent[1:])]
    val = rets[0]
    for r in rets[1:]:
        val = alpha * r + (1.0 - alpha) * val
    damped = sum(0.85 ** i for i in range(horizon)) * val
    return max(-0.10, min(0.10, damped))


def _builtin_family_est(family, seen, horizon):
    if family == "ewma_drift":
        return ewma_drift(seen, horizon)
    return rolling_models.MODELS[family](seen, horizon)


def validate_day(rows, day):
    """Reject partial, mixed-source, duplicate, nonfinite or malformed full sessions."""
    try:
        if dt.date.fromisoformat(day).weekday() >= 5:
            return None
    except (ValueError,TypeError):
        return None
    if len(rows) != 240:
        return None
    by_minute = {}
    for raw in rows:
        row = dict(raw)
        t = row.get("time", row.get("minute_time"))
        if (t not in MINUTE_SET or t in by_minute or row.get("complete") != 1
            or row.get("source") != SOURCE or row.get("bar_kind", "minute_ohlc") != "minute_ohlc"
            or row.get("is_demo") or row.get("suspended")
            or row.get("trade_date", day) != day):
            return None
        try:
            op,hi,lo,cl = (float(row[k]) for k in ("open","high","low","close"))
        except (ValueError,TypeError,KeyError):
            return None
        if not all(math.isfinite(x) and x >= .01 for x in (op,hi,lo,cl)) or not lo <= min(op,cl) <= max(op,cl) <= hi:
            return None
        by_minute[t] = dict(open=op,high=hi,low=lo,close=cl,time=t)
    return [by_minute[t] for t in MINUTES]


def read_sessions(c, start, end, codes=None):
    """Read only one documented unadjusted provider; all dates are grouped."""
    sql = """SELECT code,trade_date,minute_time,open,high,low,close,complete,source,bar_kind
             FROM minute_bars WHERE bar_kind='minute_ohlc' AND trade_date BETWEEN ? AND ?"""
    params = [start,end]
    if codes:
        sql += " AND code IN (" + ",".join("?" for _ in codes) + ")"
        params.extend(codes)
    sql += " ORDER BY trade_date,code,minute_time"
    cursor = c.execute(sql,params)
    valid = {}
    rejected = []
    for key, records in groupby(cursor, key=lambda r:(r["trade_date"],r["code"])):
        regular = [dict(r) for r in records if r["minute_time"] in MINUTE_SET]
        accepted = validate_day(regular,key[0])
        if accepted is None:
            rejected.append(key)
        else:
            valid[key] = accepted
            if len(valid)>1200:
                raise ValueError("单次研究最多1200个完整股票交易日；请预先划分股票组或日期窗口，避免耗尽内存。")
    return valid,rejected


def features(closes):
    """All values use the prefix ending at the observed minute."""
    p=closes[-1]
    recent=closes[-16:]
    returns=[math.log(b/a) for a,b in zip(recent,recent[1:])]
    return [math.log(p/closes[-1-k]) for k in (1,3,5,15)] + [
        math.log(p/fmean(closes[-15:])), math.sqrt(fmean(x*x for x in returns))
    ]


def sample_rows(sessions,horizon):
    """Non-overlapping future windows, no overnight/lunch crossing."""
    for (day,code), bars in sorted(sessions.items()):
        for start in (0,120):
            closes=[b["close"] for b in bars[start:start+120]]
            for i in range(15,120-horizon,horizon):
                seen=closes[:i+1]
                yield (day,code,bars[start+i]["time"],seen[-1],closes[i+horizon],
                       features(seen), {f: _builtin_family_est(f, seen, horizon) for f in EXTENDED_FAMILIES if f not in ("ridge","persistence")})


def _solve_gauss_jordan(a, k):
    for i in range(k):
        pivot = max(range(i, k), key=lambda j: abs(a[j][i]))
        a[i], a[pivot] = a[pivot], a[i]
        scale = a[i][i]
        if abs(scale) < 1e-12:
            return None
        a[i] = [v / scale for v in a[i]]
        for j in range(k):
            if j != i:
                factor = a[j][i]
                a[j] = [v - factor * w for v, w in zip(a[j], a[i])]
    return [row[-1] for row in a]


class StreamingRidgeAccumulator:
    """Exact O(K^2) constant-memory online ridge sufficient statistics accumulator."""

    def __init__(self, k=6):
        self.k = k
        self.n = 0
        self.dates = set()
        self.x_sum = [0.0] * k
        self.x_sq = [0.0] * k
        self.y_sum = 0.0
        self.xtx = [[0.0] * k for _ in range(k)]
        self.xty = [0.0] * k

    def add(self, day, x_vec, ref_px, target_px):
        y = math.log(target_px / ref_px)
        self.n += 1
        self.dates.add(day)
        self.y_sum += y
        k = self.k
        for i in range(k):
            xi = x_vec[i]
            self.x_sum[i] += xi
            self.x_sq[i] += xi * xi
            self.xty[i] += xi * y
            row_i = self.xtx[i]
            for j in range(i, k):
                row_i[j] += xi * x_vec[j]

    def solve(self, penalty=10.0):
        if self.n < 30:
            return None
        k = self.k
        n = float(self.n)
        means = [self.x_sum[j] / n for j in range(k)]
        scales = [max(1e-8, math.sqrt(max(0.0, self.x_sq[j] / n - means[j] * means[j]))) for j in range(k)]
        ymean = self.y_sum / n
        a = [[0.0] * (k + 1) for _ in range(k)]
        for i in range(k):
            for j in range(k):
                raw_ij = self.xtx[i][j] if j >= i else self.xtx[j][i]
                cov_ij = (raw_ij - n * means[i] * means[j]) / (scales[i] * scales[j])
                a[i][j] = cov_ij + (penalty if i == j else 0.0)
            a[i][k] = (self.xty[i] - n * means[i] * ymean) / scales[i]
        weights = _solve_gauss_jordan(a, k)
        if weights is None:
            return None
        return (means, scales, ymean, weights)


class BoundedQuantileReservoir:
    """Exact quantile up to max_items; deterministic Vitter reservoir above cap for strict O(M) RAM."""

    def __init__(self, max_items=50000, seed=20261231):
        self.max_items = max(100, int(max_items))
        self.total = 0
        self.items = []
        self._state = int(seed) & 0xFFFFFFFF

    def _next_u32(self):
        # Deterministic xorshift32 PRNG (no global random state side effects)
        x = self._state or 1
        x ^= (x << 13) & 0xFFFFFFFF
        x ^= (x >> 17) & 0xFFFFFFFF
        x ^= (x << 5) & 0xFFFFFFFF
        self._state = x & 0xFFFFFFFF
        return self._state

    def add(self, value):
        self.total += 1
        if len(self.items) < self.max_items:
            self.items.append(float(value))
        else:
            idx = self._next_u32() % self.total
            if idx < self.max_items:
                self.items[idx] = float(value)

    @property
    def is_exact(self):
        return self.total <= self.max_items

    def conformal_band(self, coverage):
        if not self.items:
            return None
        arr = sorted(self.items)
        rank = math.ceil((len(arr) + 1) * coverage)
        return arr[rank - 1] if rank <= len(arr) else None

    def quantile(self, q):
        if not self.items:
            return None
        arr = sorted(self.items)
        idx = min(len(arr) - 1, max(0, math.ceil(len(arr) * q) - 1))
        return round(arr[idx], 6)


def fit_ridge(rows, penalty=10.0):
    """Standardization and fixed ridge penalty fitted only on training dates."""
    if len(rows) < 30:
        return None
    acc = StreamingRidgeAccumulator(k=len(rows[0][5]))
    for r in rows:
        acc.add(r[0], r[5], r[3], r[4])
    return acc.solve(penalty=penalty)


def predict(row,family,model):
    if family=="persistence":
        est=0.0
    elif family=="ridge":
        if model is None:
            return None
        means,scales,intercept,weights=model
        est=intercept+sum((x-m)/s*w for x,m,s,w in zip(row[5],means,scales,weights))
        est=max(-.10,min(.10,est))
    else:
        est=row[6][family]
        if est is None:
            return None
    return max(.01,round(row[3]*math.exp(est),2))


def calibrate(rows,family,model,coverage):
    """Empirical residual quantile, calibrated on dates disjoint from test."""
    residuals=sorted(abs(math.log(row[4]/p)) for row in rows if (p:=predict(row,family,model)) is not None)
    if not residuals:
        return None
    # Finite-sample corrected upper empirical order statistic.
    rank=math.ceil((len(residuals)+1)*coverage)
    return residuals[rank-1] if rank<=len(residuals) else None


def day_mean(items, metric):
    groups=defaultdict(list)
    for day,p,actual,ref,low,high in items:
        groups[day].append(metric(p,actual,ref,low,high))
    return fmean(fmean(v) for v in groups.values()) if groups else None


def evaluate(rows,family,model,band,coverage):
    if band is None:
        return None
    forecasts=[]
    for row in rows:
        pred=predict(row,family,model)
        if pred is None:
            continue
        lo=max(.01,math.floor(pred*math.exp(-band)*100+1e-9)/100)
        hi=math.ceil(pred*math.exp(band)*100-1e-9)/100
        forecasts.append((row[0],pred,row[4],row[3],lo,hi))
    # Do not reward a model for skipping hard cases: caller enforces same rows.
    if len(forecasts)!=len(rows) or not forecasts:
        return None
    mae=day_mean(forecasts,lambda p,y,r,l,h:abs(p-y))
    base=day_mean(forecasts,lambda p,y,r,l,h:abs(r-y))
    alpha=1-coverage
    abs_errs=sorted(abs(p-y) for _,p,y,_,_,_ in forecasts)
    def _q(arr, q):
        if not arr:
            return None
        idx=min(len(arr)-1, max(0, math.ceil(len(arr)*q)-1))
        return round(arr[idx], 6)
    def direction(price,ref):
        return 1 if round(price-ref,2)>.0 else -1 if round(price-ref,2)<.0 else 0
    return dict(model=family,lifecycle_status="baseline" if family=="persistence" else "candidate",
                samples=len(forecasts),days=len({r[0] for r in forecasts}),
                mae=mae,baseline_mae=base,skill=None if base<=1e-12 else 1-mae/base,
                rmse=math.sqrt(day_mean(forecasts,lambda p,y,r,l,h:(p-y)**2)),
                rel_mae_pct=day_mean(forecasts,lambda p,y,r,l,h:100.0*abs(p-y)/max(0.01,r)),
                p50_abs_err=_q(abs_errs, 0.50),
                p90_abs_err=_q(abs_errs, 0.90),
                p95_abs_err=_q(abs_errs, 0.95),
                hit_yuan={str(t):day_mean(forecasts,lambda p,y,r,l,h:float(abs(p-y)<=t+1e-9)) for t in THRESHOLDS},
                hit_rel_05pct=day_mean(forecasts,lambda p,y,r,l,h:float(abs(p-y)/max(0.01,r)<=0.005+1e-12)),
                direction_accuracy=day_mean(forecasts,lambda p,y,r,l,h:float(direction(p,r)==direction(y,r))),
                coverage=day_mean(forecasts,lambda p,y,r,l,h:float(l<=y<=h)),
                width=day_mean(forecasts,lambda p,y,r,l,h:h-l),
                interval_score=day_mean(forecasts,lambda p,y,r,l,h:h-l+2/alpha*max(0,l-y)+2/alpha*max(0,y-h)),
                target_coverage=coverage,residual_quantile=band)


def evaluate_barrier_path(bars, upper_level, lower_level):
    """P1-A #5: Causal first-hit barrier order on completed 1m bars.
    If upper and lower are both touched in the same 1m bar, NEVER guess order -> `both_same_bar_unknown`.
    """
    if not bars or upper_level is None or lower_level is None or upper_level <= lower_level:
        return {"outcome": "invalid_or_missing", "touch_time": None}
    for b in bars:
        hit_u = float(b["high"]) >= float(upper_level) - 1e-9
        hit_l = float(b["low"]) <= float(lower_level) + 1e-9
        if hit_u and hit_l:
            return {"outcome": "both_same_bar_unknown", "touch_time": b.get("time")}
        if hit_u:
            return {"outcome": "hit_upper_first", "touch_time": b.get("time")}
        if hit_l:
            return {"outcome": "hit_lower_first", "touch_time": b.get("time")}
    return {"outcome": "neither", "touch_time": None}


def study(sessions,rejected=(),*,train_end=None,cal_end=None,include_60m=False):
    dates=sorted({d for d,c in sessions})
    horizons=HORIZONS+(60,) if include_60m else HORIZONS
    result={"protocol":PROTOCOL,"research_only":True,"status":"data_insufficient",
            "source":SOURCE,"dates":len(dates),"symbols":len({c for d,c in sessions}),
            "accepted_stock_days":len(sessions),"rejected_stock_days":len(rejected),
            "date_range":[dates[0],dates[-1]] if dates else [],"horizons":{},
            "requirements":{"train_days":MIN_TRAIN,"calibration_days":MIN_CAL,"test_days":MIN_TEST},
            "note":"完整分钟样本的历史前推留出对照；非封存的首次独立终测，不代表未来准确率或可成交收益。"}
    if (train_end is None)!=(cal_end is None):
        raise ValueError("训练与校准截止日期必须同时指定")
    if len(dates)<MIN_TRAIN+MIN_CAL+MIN_TEST:
        return result
    if train_end is None:
        # Fixed split from dates only, never from test returns.
        ntrain=max(MIN_TRAIN,int(.6*len(dates)))
        ncal=max(MIN_CAL,int(.2*len(dates)))
        ntrain=min(ntrain,len(dates)-ncal-MIN_TEST)
        train_end,cal_end=dates[ntrain-1],dates[ntrain+ncal-1]
    train=[d for d in dates if d<=train_end]
    cal=[d for d in dates if train_end<d<=cal_end]
    test=[d for d in dates if d>cal_end]
    result["split"]={k:[v[0],v[-1],len(v)] if v else [] for k,v in (("train",train),("calibration",cal),("test",test))}
    if len(train)<MIN_TRAIN or len(cal)<MIN_CAL or len(test)<MIN_TEST:
        return result
    result["status"]="retrospective_holdout"
    for h in horizons:
        rows=list(sample_rows(sessions,h))
        # Fixed shared cases, all three rules must be defined before label use.
        rows=[r for r in rows if all(v is not None for v in r[6].values())]
        train_rows=[r for r in rows if r[0]<=train_end]
        cal_rows=[r for r in rows if train_end<r[0]<=cal_end]
        test_rows=[r for r in rows if r[0]>cal_end]
        if any(len({r[0] for r in rows})<m for rows,m in ((train_rows,MIN_TRAIN),(cal_rows,MIN_CAL),(test_rows,MIN_TEST))):
            result["horizons"][str(h)]={"status":"data_insufficient","results":[]}
            continue
        model=fit_ridge(train_rows)
        metrics=[]
        for f in FAMILIES:
            for coverage in (.8,.9):
                band=calibrate(cal_rows,f,model,coverage)
                score=evaluate(test_rows,f,model,band,coverage)
                if score is not None:
                    metrics.append(score)
        result["horizons"][str(h)]={"status":"research","results":metrics,
            "train_samples":len(train_rows),"calibration_samples":len(cal_rows),"test_samples":len(test_rows)}
    return result


class _StreamingEvalAccumulator:
    """Bounded-memory per-day scalar evaluator + bounded quantile reservoir (never retains test rows)."""

    def __init__(self, family, coverage, band, max_quantile_samples=50000):
        self.family = family
        self.coverage = coverage
        self.alpha = 1.0 - coverage
        self.band = band
        self.samples = 0
        self.expected = 0
        # per-day scalar sums: [count, mae, base, sq_err, rel_mae, hit01, hit03, hit05, hit10, hit05p, dir_ok, cov_ok, width, iscore]
        self.by_day = {}
        self.abs_errs = BoundedQuantileReservoir(max_items=max_quantile_samples)

    def add(self, day, pred, actual, ref):
        self.expected += 1
        if pred is None or self.band is None:
            return
        self.samples += 1
        lo = max(0.01, math.floor(pred * math.exp(-self.band) * 100 + 1e-9) / 100)
        hi = math.ceil(pred * math.exp(self.band) * 100 - 1e-9) / 100
        ae = abs(pred - actual)
        be = abs(ref - actual)
        self.abs_errs.add(ae)
        d_pred = 1 if round(pred - ref, 2) > 0.0 else (-1 if round(pred - ref, 2) < 0.0 else 0)
        d_act = 1 if round(actual - ref, 2) > 0.0 else (-1 if round(actual - ref, 2) < 0.0 else 0)
        cov_hit = 1.0 if (lo <= actual <= hi) else 0.0
        w = hi - lo
        iscore = w + (2.0 / self.alpha) * max(0.0, lo - actual) + (2.0 / self.alpha) * max(0.0, actual - hi)
        rec = self.by_day.get(day)
        if rec is None:
            rec = [0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
            self.by_day[day] = rec
        rec[0] += 1
        rec[1] += ae
        rec[2] += be
        rec[3] += (pred - actual) ** 2
        rec[4] += 100.0 * ae / max(0.01, ref)
        rec[5] += 1.0 if ae <= THRESHOLDS[0] + 1e-9 else 0.0
        rec[6] += 1.0 if ae <= THRESHOLDS[1] + 1e-9 else 0.0
        rec[7] += 1.0 if ae <= THRESHOLDS[2] + 1e-9 else 0.0
        rec[8] += 1.0 if ae <= THRESHOLDS[3] + 1e-9 else 0.0
        rec[9] += 1.0 if ae / max(0.01, ref) <= 0.005 + 1e-12 else 0.0
        rec[10] += 1.0 if d_pred == d_act else 0.0
        rec[11] += cov_hit
        rec[12] += w
        rec[13] += iscore

    def finalize(self):
        if self.band is None or self.samples == 0 or self.samples != self.expected or not self.by_day:
            return None
        days_vals = list(self.by_day.values())
        def _dm(idx):
            return fmean(v[idx] / v[0] for v in days_vals)
        mae = _dm(1)
        base = _dm(2)
        return dict(
            model=self.family,
            lifecycle_status="baseline" if self.family == "persistence" else "candidate",
            samples=self.samples,
            days=len(self.by_day),
            mae=mae,
            baseline_mae=base,
            skill=None if base <= 1e-12 else 1.0 - mae / base,
            rmse=math.sqrt(_dm(3)),
            rel_mae_pct=_dm(4),
            p50_abs_err=self.abs_errs.quantile(0.50),
            p90_abs_err=self.abs_errs.quantile(0.90),
            p95_abs_err=self.abs_errs.quantile(0.95),
            quantile_exact=self.abs_errs.is_exact,
            hit_yuan={
                str(THRESHOLDS[0]): _dm(5),
                str(THRESHOLDS[1]): _dm(6),
                str(THRESHOLDS[2]): _dm(7),
                str(THRESHOLDS[3]): _dm(8),
            },
            hit_rel_05pct=_dm(9),
            direction_accuracy=_dm(10),
            coverage=_dm(11),
            width=_dm(12),
            interval_score=_dm(13),
            target_coverage=self.coverage,
            residual_quantile=self.band,
        )


def _load_ckpt(path):
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_ckpt(path, data):
    if not path:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


FEATURE_VERSION = "m1-6f-v1104"


def _code_config_fingerprint() -> str:
    h = hashlib.sha256()
    h.update(f"{PROTOCOL}|{FEATURE_VERSION}|{','.join(EXTENDED_FAMILIES)}".encode())
    for fname in ("rolling_models.py", "model_config.py"):
        fp = Path(__file__).with_name(fname)
        if fp.is_file():
            h.update(fp.read_bytes())
    return h.hexdigest()


def stream_partitioned_study(
    conn,
    start,
    end,
    codes,
    *,
    batch_size=25,
    date_chunk_days=30,
    train_end=None,
    cal_end=None,
    include_60m=False,
    max_quantile_samples=50000,
    checkpoint_path=None,
):
    """P1-11 & v1.10.4 Item #18: Truly bounded-memory DUAL-CHUNKED (stock-batch × date-window) streaming study.

    - NEVER loads all years for a stock batch at once! Splits EVERY pass into `(code_batch × date_chunk_days)`
      so peak RAM stays O(batch_size * date_chunk_days + max_quantile_samples + days) regardless of archive years!
    - Checkpoint resume strictly validates `archive_sha256` + `feature_version` + `config_fingerprint` + request params
      so stale checkpoints can NEVER mix with modified source data or model configs!
    """
    codes_clean = sorted(set(str(c).zfill(6) for c in codes if str(c).strip()))
    if not codes_clean:
        raise ValueError("必须提供至少 1 只股票代码")
    batch_size = max(1, min(25, int(batch_size)))
    date_chunk_days = max(5, min(90, int(date_chunk_days)))
    max_quantile_samples = max(200, int(max_quantile_samples))
    horizons = HORIZONS + (60,) if include_60m else HORIZONS
    cfg_fp = _code_config_fingerprint()
    req_sig = hashlib.sha256(
        json.dumps([start, end, codes_clean, batch_size, date_chunk_days, train_end, cal_end, list(horizons), max_quantile_samples, FEATURE_VERSION, cfg_fp]).encode()
    ).hexdigest()

    def _iter_batches():
        for i in range(0, len(codes_clean), batch_size):
            yield codes_clean[i : i + batch_size]

    def _iter_date_chunks(d_start, d_end):
        cur_d = dt.date.fromisoformat(d_start)
        end_d = dt.date.fromisoformat(d_end)
        step = dt.timedelta(days=date_chunk_days - 1)
        while cur_d <= end_d:
            nxt = min(end_d, cur_d + step)
            yield cur_d.isoformat(), nxt.isoformat()
            cur_d = nxt + dt.timedelta(days=1)

    def _read_chunk(batch_codes, d_start, d_end):
        sql = (
            """SELECT code,trade_date,minute_time,open,high,low,close,complete,source,bar_kind
                 FROM minute_bars WHERE bar_kind='minute_ohlc' AND trade_date BETWEEN ? AND ?
                 AND code IN ("""
            + ",".join("?" for _ in batch_codes)
            + ") ORDER BY trade_date,code,minute_time"
        )
        cur = conn.execute(sql, [d_start, d_end, *batch_codes])
        val, rej = {}, []
        for key, records in groupby(cur, key=lambda r: (r["trade_date"], r["code"])):
            reg = [dict(r) for r in records if r["minute_time"] in MINUTE_SET]
            acc = validate_day(reg, key[0])
            if acc is None:
                rej.append(key)
            else:
                val[key] = acc
        return val, rej

    # Pass 0 ALWAYS computes fresh live archive_sha256 in dual-chunked bounded memory so checkpoint
    # resume can NEVER reuse stale phase1/phase2 caches if the underlying SQLite archive changed!
    all_dates: set[str] = set()
    total_accepted = 0
    total_rejected = 0
    accepted_codes: set[str] = set()
    digest = hashlib.sha256()
    chunk_reads = 0
    for d0, d1 in _iter_date_chunks(start, end):
        for b_codes in _iter_batches():
            chunk_reads += 1
            val, rej = _read_chunk(b_codes, d0, d1)
            total_accepted += len(val)
            total_rejected += len(rej)
            for (d, c), rows in sorted(val.items()):
                all_dates.add(d)
                accepted_codes.add(c)
                digest.update(json.dumps([d, c, [(r["time"], r["open"], r["high"], r["low"], r["close"]) for r in rows]], separators=(",", ":")).encode())
    dates = sorted(all_dates)
    archive_sha = digest.hexdigest()

    ckpt = _load_ckpt(checkpoint_path)
    resumed_from = None
    ckpt_invalidated_reason = None
    if ckpt:
        if ckpt.get("req_sig") != req_sig:
            ckpt_invalidated_reason = "request_or_config_changed"
            ckpt = {}
        elif ckpt.get("archive_sha256") != archive_sha:
            ckpt_invalidated_reason = "archive_fingerprint_changed"
            ckpt = {}
        elif ckpt.get("feature_version") != FEATURE_VERSION or ckpt.get("config_fingerprint") != cfg_fp:
            ckpt_invalidated_reason = "feature_or_model_config_changed"
            ckpt = {}
        else:
            if "phase2_bands" in ckpt:
                resumed_from = "phase2_bands"
            elif "phase1_models" in ckpt:
                resumed_from = "phase1_models"
    if not ckpt:
        ckpt = {
            "req_sig": req_sig,
            "archive_sha256": archive_sha,
            "feature_version": FEATURE_VERSION,
            "config_fingerprint": cfg_fp,
        }

    out = {
        "protocol": PROTOCOL,
        "streaming_partitioned": True,
        "bounded_memory": True,
        "dual_chunked": True,
        "date_chunk_days": date_chunk_days,
        "pass0_chunk_reads": chunk_reads,
        "feature_version": FEATURE_VERSION,
        "config_fingerprint": cfg_fp,
        "max_quantile_samples": max_quantile_samples,
        "checkpoint_enabled": bool(checkpoint_path),
        "resumed_from_phase": resumed_from,
        "checkpoint_invalidated_reason": ckpt_invalidated_reason,
        "batch_size": batch_size,
        "batches": math.ceil(len(codes_clean) / batch_size),
        "research_only": True,
        "status": "data_insufficient",
        "source": SOURCE,
        "dates": len(dates),
        "symbols": len(accepted_codes),
        "accepted_stock_days": total_accepted,
        "rejected_stock_days": total_rejected,
        "date_range": [dates[0], dates[-1]] if dates else [],
        "horizons": {},
        "requirements": {"train_days": MIN_TRAIN, "calibration_days": MIN_CAL, "test_days": MIN_TEST},
        "archive_sha256": archive_sha,
        "note": "股票×日期双重分块有界内存流式复核（在线充分统计量+有界分位数水库+源数据/特征/配置指纹校验断点续传），仅作研究对照。",
    }
    if (train_end is None) != (cal_end is None):
        raise ValueError("训练与校准截止日期必须同时指定")
    if len(dates) < MIN_TRAIN + MIN_CAL + MIN_TEST:
        return out
    if train_end is None:
        ntrain = max(MIN_TRAIN, int(0.6 * len(dates)))
        ncal = max(MIN_CAL, int(0.2 * len(dates)))
        ntrain = min(ntrain, len(dates) - ncal - MIN_TEST)
        train_end, cal_end = dates[ntrain - 1], dates[ntrain + ncal - 1]
    train_d = [d for d in dates if d <= train_end]
    cal_d = [d for d in dates if train_end < d <= cal_end]
    test_d = [d for d in dates if d > cal_end]
    out["split"] = {k: [v[0], v[-1], len(v)] if v else [] for k, v in (("train", train_d), ("calibration", cal_d), ("test", test_d))}
    if len(train_d) < MIN_TRAIN or len(cal_d) < MIN_CAL or len(test_d) < MIN_TEST:
        return out

    # Pass 1: Dual-chunked online streaming Ridge fit across all horizons simultaneously (O(H*K^2) RAM)
    if "phase1_models" in ckpt:
        p1 = ckpt["phase1_models"]
        models = {int(k): (tuple(v) if v is not None else None) for k, v in p1["models"].items()}
        train_counts = {int(k): int(v) for k, v in p1["train_counts"].items()}
        train_day_counts = {int(k): int(v) for k, v in p1["train_day_counts"].items()}
    else:
        accs = {h: StreamingRidgeAccumulator(k=6) for h in horizons}
        for d0, d1 in _iter_date_chunks(train_d[0], train_d[-1]):
            for b_codes in _iter_batches():
                val, _ = _read_chunk(b_codes, d0, d1)
                for h in horizons:
                    acc = accs[h]
                    for r in sample_rows(val, h):
                        if all(v is not None for v in r[6].values()):
                            acc.add(r[0], r[5], r[3], r[4])
        models = {h: accs[h].solve() for h in horizons}
        train_counts = {h: accs[h].n for h in horizons}
        train_day_counts = {h: len(accs[h].dates) for h in horizons}
        ckpt["phase1_models"] = {
            "models": {str(h): (list(m) if m is not None else None) for h, m in models.items()},
            "train_counts": {str(h): c for h, c in train_counts.items()},
            "train_day_counts": {str(h): c for h, c in train_day_counts.items()},
        }
        _save_ckpt(checkpoint_path, ckpt)

    # Pass 2: Dual-chunked bounded-memory streaming calibration across all horizons & families
    if "phase2_bands" in ckpt:
        p2 = ckpt["phase2_bands"]
        bands = {(int(k.split("|")[0]), k.split("|")[1], float(k.split("|")[2])): v for k, v in p2["bands"].items()}
        cal_counts = {int(k): int(v) for k, v in p2["cal_counts"].items()}
        cal_day_counts = {int(k): int(v) for k, v in p2["cal_day_counts"].items()}
    else:
        cal_res = {(h, f): BoundedQuantileReservoir(max_items=max_quantile_samples) for h in horizons for f in EXTENDED_FAMILIES}
        cal_counts = {h: 0 for h in horizons}
        cal_days = {h: set() for h in horizons}
        for d0, d1 in _iter_date_chunks(cal_d[0], cal_d[-1]):
            for b_codes in _iter_batches():
                val, _ = _read_chunk(b_codes, d0, d1)
                for h in horizons:
                    m = models[h]
                    for r in sample_rows(val, h):
                        if not all(v is not None for v in r[6].values()):
                            continue
                        cal_counts[h] += 1
                        cal_days[h].add(r[0])
                        for f in EXTENDED_FAMILIES:
                            p = predict(r, f, m)
                            if p is not None:
                                cal_res[(h, f)].add(abs(math.log(r[4] / p)))
        bands = {}
        for h in horizons:
            for f in EXTENDED_FAMILIES:
                for cov in (0.8, 0.9):
                    bands[(h, f, cov)] = cal_res[(h, f)].conformal_band(cov)
        cal_day_counts = {h: len(cal_days[h]) for h in horizons}
        ckpt["phase2_bands"] = {
            "bands": {f"{h}|{f}|{cov}": v for (h, f, cov), v in bands.items()},
            "cal_counts": {str(h): c for h, c in cal_counts.items()},
            "cal_day_counts": {str(h): c for h, c in cal_day_counts.items()},
        }
        _save_ckpt(checkpoint_path, ckpt)

    # Pass 3: Dual-chunked bounded-memory streaming test evaluation (per-day scalar accumulators only)
    eval_accs = {
        (h, f, cov): _StreamingEvalAccumulator(f, cov, bands.get((h, f, cov)), max_quantile_samples=max_quantile_samples)
        for h in horizons
        for f in EXTENDED_FAMILIES
        for cov in (0.8, 0.9)
    }
    test_counts = {h: 0 for h in horizons}
    test_days = {h: set() for h in horizons}
    for d0, d1 in _iter_date_chunks(test_d[0], test_d[-1]):
        for b_codes in _iter_batches():
            val, _ = _read_chunk(b_codes, d0, d1)
            for h in horizons:
                m = models[h]
                for r in sample_rows(val, h):
                    if not all(v is not None for v in r[6].values()):
                        continue
                    test_counts[h] += 1
                    test_days[h].add(r[0])
                    for f in EXTENDED_FAMILIES:
                        p = predict(r, f, m)
                        for cov in (0.8, 0.9):
                            eval_accs[(h, f, cov)].add(r[0], p, r[4], r[3])

    out["status"] = "retrospective_holdout"
    for h in horizons:
        if train_day_counts[h] < MIN_TRAIN or cal_day_counts[h] < MIN_CAL or len(test_days[h]) < MIN_TEST:
            out["horizons"][str(h)] = {"status": "data_insufficient", "results": []}
            continue
        metrics = []
        for f in EXTENDED_FAMILIES:
            for cov in (0.8, 0.9):
                sc = eval_accs[(h, f, cov)].finalize()
                if sc is not None:
                    metrics.append(sc)
        out["horizons"][str(h)] = {
            "status": "research",
            "results": metrics,
            "train_samples": train_counts[h],
            "calibration_samples": cal_counts[h],
            "test_samples": test_counts[h],
        }
    return out


PERSONAL_PLAYBOOK_HYPOTHESES_PROTOCOL = {
    "protocol_version": "minute-playbook-hypotheses-v1.10.4.2",
    "min_complete_trading_days_required": MIN_TRAIN + MIN_CAL + MIN_TEST,
    "min_exploratory_days_required": 30,
    "evidence_separation_rules": {
        "real_trade_sample": "仅来自用户实盘账本或经脱敏核验的真实交割单，独立统计真实费后净收益。",
        "strategy_backtest": "严格因果执行规则仿真（含 T+1、跌停不可成交、滑点与精确税费），严禁事后最高价成交。",
        "historical_price_touch_stats": "纯历史价格触达频次统计（未含成交冲击），不可直接等同于可实现盈利。",
    },
    "hypotheses": [
        {
            "id": "H1_near_l5_real_stabilization",
            "name": "接近前五日低点后的真实企稳",
            "causal_definition": "价格位于前5个完整交易日最低价 L5 附近且连续 ≥3 根已完成 1m K 线抬高并收稳。",
            "primary_metrics": ["t1_t3_net_return", "breakeven_touch_rate", "hit_stop_first_rate"],
        },
        {
            "id": "H2_daily_ma20_rising",
            "name": "日线 MA20 向上过滤",
            "causal_definition": "截至信号前一日收盘 MA20(t-1) > MA20(t-6) 且斜率为正。",
            "primary_metrics": ["same_day_paired_diff", "max_drawdown"],
        },
        {
            "id": "H3_intraday_vwap_rising",
            "name": "分时 VWAP 向上与站稳",
            "causal_definition": "单位校验通过后的真实累计成交额/成交股数 VWAP 向上，且最新已完成 1m 收盘站上 VWAP。",
            "primary_metrics": ["post_signal_mfe", "post_signal_mae", "net_payoff_ratio"],
        },
        {
            "id": "H4_shrink_pullback_expand_rebound",
            "name": "缩量回踩与放量反弹",
            "causal_definition": "回踩段相对同时间段均量萎缩，企稳阳线放量恢复。",
            "primary_metrics": ["same_day_paired_diff_95ci", "win_rate"],
        },
        {
            "id": "H5_high_open_first_wave_causal_peak",
            "name": "高开首波因果局部高峰",
            "causal_definition": "09:31–10:30 区间内 bar[i] 高点高于前后两根且 bar[i+1] 收盘回落，严格在 bar[i+1] 收盘后确认。",
            "primary_metrics": ["causal_exit_vs_t1_close_net", "post_peak_drawdown"],
        },
        {
            "id": "H6_low_open_ten_oclock_stabilization",
            "name": "低开 10 点前后企稳反弹",
            "causal_definition": "低开（开盘<昨收-0.5%）后在 09:50–10:30 区间形成抬高低点并重新站上 VWAP。",
            "primary_metrics": ["rebound_to_breakeven_rate", "stop_hit_rate"],
        },
        {
            "id": "H7_breakeven_vs_stop_first_hit_order",
            "name": "回本与硬止损首次触达顺序",
            "causal_definition": "按 1m 顺序逐根扫描先触保本还是先触硬止损；同根同时触及强制标为 same_bar_unknown，绝不择优。",
            "primary_metrics": ["hit_breakeven_first_pct", "hit_stop_first_pct", "same_bar_unknown_pct"],
        },
        {
            "id": "H8_post_breakeven_hold_and_profit_protection",
            "name": "盘中首次回本后的继续持有与利润保护",
            "causal_definition": "首次触及扣费保本后，比较立即保本离场、移动利润保护回撤退出与持有至收盘的费后净收益。",
            "primary_metrics": ["net_return_diff", "p10_tail_loss", "fee_drag_pct"],
        },
    ],
}


def get_minute_playbook_protocol(db_path=None):
    """P2-13: Return pre-registered minute playbook verification protocol and honest data readiness status."""
    distinct_days = 0
    complete_stock_days = 0
    distinct_codes = 0
    date_range = [None, None]
    db_checked = False
    if db_path is not None and Path(db_path).is_file():
        db_checked = True
        try:
            with sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only=ON")
                has_tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='minute_bars'"
                ).fetchone()
                if has_tbl:
                    rows = conn.execute(
                        """SELECT trade_date, code, COUNT(*) AS n
                           FROM minute_bars
                           WHERE bar_kind='minute_ohlc' AND source=? AND complete=1
                           GROUP BY trade_date, code
                           HAVING COUNT(*) >= 240""",
                        (SOURCE,),
                    ).fetchall()
                    days_set = sorted({str(r["trade_date"]) for r in rows})
                    codes_set = {str(r["code"]) for r in rows}
                    distinct_days = len(days_set)
                    complete_stock_days = len(rows)
                    distinct_codes = len(codes_set)
                    if days_set:
                        date_range = [days_set[0], days_set[-1]]
        except Exception:
            pass

    min_req = PERSONAL_PLAYBOOK_HYPOTHESES_PROTOCOL["min_complete_trading_days_required"]
    min_exp = PERSONAL_PLAYBOOK_HYPOTHESES_PROTOCOL["min_exploratory_days_required"]
    if distinct_days >= min_req:
        readiness = "ready_for_holdout_study"
        readiness_label = f"已满足正式分钟留出研究门槛（{distinct_days} >= {min_req} 个完整交易日）"
    elif distinct_days >= min_exp:
        readiness = "exploratory_only"
        readiness_label = f"仅满足探索性统计（{distinct_days}/{min_req} 个完整交易日），尚未达正式训练+校准+测试门槛"
    else:
        readiness = "pending_real_minute_data"
        readiness_label = f"待真实分钟数据积累（当前 {distinct_days} 个完整交易日，探索至少需 {min_exp} 天，正式留出需 {min_req} 天；绝不伪造分钟研究通过结果）"

    return {
        **PERSONAL_PLAYBOOK_HYPOTHESES_PROTOCOL,
        "readiness_status": readiness,
        "readiness_label": readiness_label,
        "db_checked": db_checked,
        "observed_archive": {
            "distinct_complete_trading_days": distinct_days,
            "complete_stock_days": complete_stock_days,
            "distinct_codes": distinct_codes,
            "date_range": date_range,
        },
        "note": "所有 8 项分钟级打法假说已预先固化检验口径；区分实盘成交样本、因果策略回测与纯历史触达统计，缺真实分钟数据时如实标注待积累。",
    }


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database",required=True,type=Path,help="本机量化分钟库或经授权的只读账本备份")
    parser.add_argument("--output",required=True,type=Path,help="新 JSON 文件，拒绝覆盖")
    parser.add_argument("--start",required=True)
    parser.add_argument("--end",required=True)
    parser.add_argument("--train-end")
    parser.add_argument("--cal-end")
    parser.add_argument("--codes",required=True,help="预先固定股票代码，逗号分隔（单批最多25只，加 --streaming 支持分批大样本）")
    parser.add_argument("--streaming",action="store_true",help="启用真正有界内存流式分批评估")
    parser.add_argument("--batch-size",type=int,default=25,help="流式分批每批股票数(1-25)")
    parser.add_argument("--max-quantile-samples",type=int,default=50000,help="分位数水库上限（控制峰值内存）")
    parser.add_argument("--checkpoint",type=Path,help="可选断点续传 JSON 路径")
    parser.add_argument("--include-60m",action="store_true",help="包含可选 60 分钟研究周期")
    args=parser.parse_args()
    codes=sorted(set(c.strip() for c in args.codes.split(",") if c.strip()))
    if not codes or (not args.streaming and len(codes)>25) or any(len(c)!=6 or not c.isdigit() for c in codes):
        parser.error("必须指定有效六位股票代码（非流式单批最多 25 只，更多股票请加 --streaming）")
    for d in (args.start,args.end,args.train_end,args.cal_end):
        if d is not None:
            dt.date.fromisoformat(d)
    if args.start>args.end or args.end>=dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date().isoformat():
        parser.error("仅研究已结束的历史交易日期")
    if args.output.exists() or not args.database.is_file():
        parser.error("输出文件已存在或数据库不存在")
    with sqlite3.connect(args.database.resolve().as_uri()+"?mode=ro",uri=True) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        if args.streaming:
            result=stream_partitioned_study(conn,args.start,args.end,codes,batch_size=args.batch_size,
                                            train_end=args.train_end,cal_end=args.cal_end,include_60m=args.include_60m,
                                            max_quantile_samples=args.max_quantile_samples,checkpoint_path=args.checkpoint)
            rejected=[]
        else:
            sessions,rejected=read_sessions(conn,args.start,args.end,codes)
            result=study(sessions,rejected,train_end=args.train_end,cal_end=args.cal_end,include_60m=args.include_60m)
            digest=hashlib.sha256()
            for (day,code),rows in sorted(sessions.items()):
                digest.update(json.dumps([day,code,[(r["time"],r["open"],r["high"],r["low"],r["close"]) for r in rows]],separators=(",",":")).encode())
            result["archive_sha256"]=digest.hexdigest()
    result["code_sha256"]=hashlib.sha256(b"".join(Path(__file__).with_name(p).read_bytes() for p in ("minute_study.py","rolling_models.py","model_config.py"))).hexdigest()
    result["requested_codes"]=codes
    result["requested_dates"]=[args.start,args.end]
    result["rejected_examples"]=[list(x) for x in rejected[:30]]
    with args.output.open("x",encoding="utf-8") as f:
        json.dump(result,f,ensure_ascii=False,indent=2,allow_nan=False)
    print(f"{result['status']}: {result['dates']} trading dates, {result['accepted_stock_days']} stock-days; {args.output}")


if __name__=="__main__":
    main()
