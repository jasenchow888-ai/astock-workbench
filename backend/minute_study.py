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
MINUTES_BY_SESSION = (MINUTES[:120], MINUTES[120:])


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
                       features(seen), {f: rolling_models.MODELS[f](seen,horizon) for f in FAMILIES if f not in ("ridge","persistence")})


def fit_ridge(rows, penalty=10.0):
    """Standardization and fixed ridge penalty fitted only on training dates."""
    n=len(rows)
    if n < 30:
        return None
    x=[r[5] for r in rows]
    means=[fmean(v[j] for v in x) for j in range(len(x[0]))]
    scales=[max(1e-8,math.sqrt(fmean((v[j]-means[j])**2 for v in x))) for j in range(len(means))]
    ys=[math.log(r[4]/r[3]) for r in rows]
    ymean=fmean(ys)
    z=[[(v[j]-means[j])/scales[j] for j in range(len(means))] for v in x]
    k=len(means)
    a=[[sum(v[i]*v[j] for v in z)+(penalty if i==j else 0) for j in range(k)] +
       [sum(v[i]*(y-ymean) for v,y in zip(z,ys))] for i in range(k)]
    for i in range(k):
        pivot=max(range(i,k),key=lambda j:abs(a[j][i]))
        a[i],a[pivot]=a[pivot],a[i]
        scale=a[i][i]
        if abs(scale)<1e-12:
            return None
        a[i]=[v/scale for v in a[i]]
        for j in range(k):
            if j!=i:
                factor=a[j][i]
                a[j]=[v-factor*w for v,w in zip(a[j],a[i])]
    return means,scales,ymean,[row[-1] for row in a]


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


def stream_partitioned_study(conn, start, end, codes, *, batch_size=25, train_end=None, cal_end=None, include_60m=False):
    """P1-A #2: Streaming/partitioned reproducible study for large multi-stock / multi-year archives.

    Reads fixed code-batches cleanly without hitting the 1200 stock-day single-batch memory cap,
    enforces identical date splits across all batches, and combines date-grouped forecasts on the exact
    shared test dates (never averaging mismatched sample sets).
    """
    codes_clean = sorted(set(str(c).zfill(6) for c in codes if str(c).strip()))
    if not codes_clean:
        raise ValueError("必须提供至少 1 只股票代码")
    batch_size = max(1, min(25, int(batch_size)))
    horizons = HORIZONS + (60,) if include_60m else HORIZONS

    # Pass 1: discover valid dates across all batches (streaming one code-batch at a time)
    all_dates: set[str] = set()
    total_accepted = 0
    total_rejected = 0
    accepted_codes: set[str] = set()
    digest = hashlib.sha256()

    def _iter_batches():
        for i in range(0, len(codes_clean), batch_size):
            yield codes_clean[i : i + batch_size]

    def _read_batch_unlimited(batch_codes):
        sql = """SELECT code,trade_date,minute_time,open,high,low,close,complete,source,bar_kind
                 FROM minute_bars WHERE bar_kind='minute_ohlc' AND trade_date BETWEEN ? AND ?
                 AND code IN (""" + ",".join("?" for _ in batch_codes) + ") ORDER BY trade_date,code,minute_time"
        cur = conn.execute(sql, [start, end, *batch_codes])
        val, rej = {}, []
        for key, records in groupby(cur, key=lambda r: (r["trade_date"], r["code"])):
            reg = [dict(r) for r in records if r["minute_time"] in MINUTE_SET]
            acc = validate_day(reg, key[0])
            if acc is None:
                rej.append(key)
            else:
                val[key] = acc
        return val, rej

    for b_codes in _iter_batches():
        val, rej = _read_batch_unlimited(b_codes)
        total_accepted += len(val)
        total_rejected += len(rej)
        for (d, c), rows in sorted(val.items()):
            all_dates.add(d)
            accepted_codes.add(c)
            digest.update(json.dumps([d, c, [(r["time"], r["open"], r["high"], r["low"], r["close"]) for r in rows]], separators=(",", ":")).encode())

    dates = sorted(all_dates)
    out = {
        "protocol": PROTOCOL,
        "streaming_partitioned": True,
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
        "archive_sha256": digest.hexdigest(),
        "note": "流式分批复核（同日期分割、同样本基准对齐），仅作研究对照，非自动实盘准入。",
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

    # Pass 2: stream feature rows per horizon (only compact tuples retained, raw 240-bar sessions freed per batch!)
    out["status"] = "retrospective_holdout"
    for h in horizons:
        train_rows, cal_rows, test_rows = [], [], []
        for b_codes in _iter_batches():
            val, _ = _read_batch_unlimited(b_codes)
            for r in sample_rows(val, h):
                if not all(v is not None for v in r[6].values()):
                    continue
                if r[0] <= train_end:
                    train_rows.append(r)
                elif r[0] <= cal_end:
                    cal_rows.append(r)
                else:
                    test_rows.append(r)
        if any(len({r[0] for r in rs}) < m for rs, m in ((train_rows, MIN_TRAIN), (cal_rows, MIN_CAL), (test_rows, MIN_TEST))):
            out["horizons"][str(h)] = {"status": "data_insufficient", "results": []}
            continue
        model = fit_ridge(train_rows)
        metrics = []
        for f in FAMILIES:
            for cov in (0.8, 0.9):
                band = calibrate(cal_rows, f, model, cov)
                sc = evaluate(test_rows, f, model, band, cov)
                if sc is not None:
                    metrics.append(sc)
        out["horizons"][str(h)] = {
            "status": "research",
            "results": metrics,
            "train_samples": len(train_rows),
            "calibration_samples": len(cal_rows),
            "test_samples": len(test_rows),
        }
    return out


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database",required=True,type=Path,help="本机量化分钟库或经授权的只读账本备份")
    parser.add_argument("--output",required=True,type=Path,help="新 JSON 文件，拒绝覆盖")
    parser.add_argument("--start",required=True)
    parser.add_argument("--end",required=True)
    parser.add_argument("--train-end")
    parser.add_argument("--cal-end")
    parser.add_argument("--codes",required=True,help="预先固定股票代码，逗号分隔（单批最多25只，加 --streaming 支持分批大样本）")
    parser.add_argument("--streaming",action="store_true",help="启用流式分批评估以突破 1200 股票日内存上限")
    parser.add_argument("--batch-size",type=int,default=25,help="流式分批每批股票数(1-25)")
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
                                            train_end=args.train_end,cal_end=args.cal_end,include_60m=args.include_60m)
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
