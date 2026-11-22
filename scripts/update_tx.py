#!/usr/bin/env python3
"""Fetch and update TAIFEX TX near-month continuous full-session (night + day) data.

Outputs (pure JS files assigning window globals so index.html works via file://):
  - data/daily.js         : 6+ years of daily full-session OHLCV + contract
  - data/m1/YYYY-MM.js    : append-only per-month 1-minute full-session OHLCV
  - data/manifest.js      : metadata and list of available m1 months/days

Usage:
  python3 scripts/update_tx.py --backfill-years 6 --backfill-ticks
  python3 scripts/update_tx.py            # fast daily incremental update
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import time
import urllib.parse
import urllib.request
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
M1_DIR = DATA_DIR / "m1"
CACHE_TX = ROOT / "cache" / "tx"
CACHE_TICKS = ROOT / "cache" / "ticks"

TAIPEI = ZoneInfo("Asia/Taipei")
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
_WARMED = False
_LAST_REQ = 0.0


def log(msg: str) -> None:
    now = datetime.now(TAIPEI).strftime("%H:%M:%S")
    print(f"[{now}] {msg}", flush=True)


def _gate(min_interval: float = 0.8) -> None:
    global _LAST_REQ
    now = time.time()
    wait = min_interval - (now - _LAST_REQ)
    if _LAST_REQ > 0 and wait > 0:
        time.sleep(wait)
    _LAST_REQ = time.time()


def warmup() -> None:
    global _WARMED
    if _WARMED:
        return
    try:
        _gate(0.2)
        req = urllib.request.Request(
            "https://www.taifex.com.tw/cht/3/futDailyMarketView",
            headers={"User-Agent": UA},
        )
        with _OPENER.open(req, timeout=20) as r:
            r.read(1024)
    except Exception as e:
        log(f"warmup warning: {e}")
    _WARMED = True


def http_get(url: str, tries: int = 4, timeout: int = 60) -> bytes:
    warmup()
    last_err = None
    for i in range(tries):
        _gate(0.8)
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": UA,
                    "Accept": "*/*",
                    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
                    "Referer": "https://www.taifex.com.tw/cht/3/futPrevious30DaysSalesData",
                },
            )
            with _OPENER.open(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last_err = e
            log(f"  retry {i+1}/{tries} GET {url}: {e}")
            time.sleep(2.0 * (i + 1))
    raise RuntimeError(f"GET failed after {tries} tries: {url} ({last_err})")


def http_post(url: str, form: dict, tries: int = 4, timeout: int = 45) -> bytes:
    warmup()
    body = urllib.parse.urlencode(form).encode()
    last_err = None
    for i in range(tries):
        _gate(0.8)
        try:
            req = urllib.request.Request(
                url,
                data=body,
                headers={
                    "User-Agent": UA,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "text/csv,application/octet-stream,*/*",
                    "Referer": "https://www.taifex.com.tw/cht/3/futDailyMarketView",
                },
            )
            with _OPENER.open(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last_err = e
            log(f"  retry {i+1}/{tries} POST {url}: {e}")
            time.sleep(2.0 * (i + 1))
    raise RuntimeError(f"POST failed after {tries} tries: {url} ({last_err})")


def fnum(x) -> float | None:
    if x is None:
        return None
    s = str(x).strip().replace(",", "").replace("+", "").replace("−", "-")
    if s in {"", "-", "－", "X", "x", "nan", "N/A", "n/a"}:
        return None
    try:
        v = float(s)
        return int(v) if v.is_integer() else v
    except ValueError:
        return None


def third_wednesday(y: int, m: int) -> date:
    d = date(y, m, 1)
    d += timedelta(days=(2 - d.weekday()) % 7)
    return d + timedelta(days=14)


def tx_near_contract(asof: date) -> str:
    """Nearest monthly TX contract that has not settled on/before asof.
    On settlement day (3rd Wednesday, or next trading day if shifted),
    roll to the next month for the full session so day & night stay continuous."""
    y, m = asof.year, asof.month
    if third_wednesday(y, m) <= asof:
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return f"{y:04d}{m:02d}"


def decode_taifex_csv(raw: bytes) -> str | None:
    for enc in ("utf-8-sig", "cp950", "big5"):
        try:
            t = raw.decode(enc)
            if "交易日期" in t or "契約" in t:
                return t
        except Exception:
            pass
    return None


def parse_fut_month_csv(raw: bytes) -> dict[date, dict[str, dict[str, dict]]]:
    """Return {date: {contract: {'一般': {...}, '盤後': {...}}}}."""
    text = decode_taifex_csv(raw)
    if not text:
        return {}
    by_day: dict[date, dict[str, dict[str, dict]]] = {}
    for row in csv.DictReader(io.StringIO(text)):
        c = (row.get("到期月份(週別)") or "").strip()
        if not re.fullmatch(r"\d{6}", c):
            continue
        sess = (row.get("交易時段") or "").strip() or "一般"
        if sess not in ("一般", "盤後"):
            continue
        ds = (row.get("交易日期") or "").strip().replace("/", "-")
        try:
            d = datetime.strptime(ds, "%Y-%m-%d").date()
        except Exception:
            continue
        o = fnum(row.get("開盤價"))
        h = fnum(row.get("最高價"))
        l = fnum(row.get("最低價"))
        cl = fnum(row.get("收盤價") or row.get("最後成交價"))
        v = fnum(row.get("成交量")) or 0
        if h is None or l is None or cl is None:
            continue
        if o is None:
            o = cl
        by_day.setdefault(d, {}).setdefault(c, {})[sess] = {
            "o": o, "h": h, "l": l, "c": cl, "v": v
        }
    return by_day


def fetch_fut_month(y: int, m: int, use_cache: bool = True) -> dict[date, dict[str, dict[str, dict]]]:
    CACHE_TX.mkdir(parents=True, exist_ok=True)
    key = f"{y:04d}-{m:02d}"
    cache_path = CACHE_TX / f"{key}.csv"
    now_taipei = datetime.now(TAIPEI).date()
    is_past_month = (y, m) < (now_taipei.year, now_taipei.month)

    if use_cache and is_past_month and cache_path.exists() and cache_path.stat().st_size > 200:
        parsed = parse_fut_month_csv(cache_path.read_bytes())
        if parsed:
            return parsed

    last_day = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    if m == 2 and y % 4 == 0 and (y % 100 != 0 or y % 400 == 0):
        last_day = 29

    for attempt in range(4):
        raw = http_post(
            "https://www.taifex.com.tw/cht/3/futDataDown",
            {
                "down_type": "1",
                "commodity_id": "TX",
                "commodity_id2": "",
                "queryStartDate": f"{y}/{m:02d}/01",
                "queryEndDate": f"{y}/{m:02d}/{last_day:02d}",
            },
        )
        parsed = parse_fut_month_csv(raw)
        if parsed:
            if use_cache:
                cache_path.write_bytes(raw)
            return parsed
        # Current month early on 1st day before any data might be empty; still retry once/twice
        log(f"  {key} futDataDown returned non-csv ({len(raw)}B) attempt {attempt+1}/4")
        time.sleep(2.0 * (attempt + 1))
    return {}


def build_daily_bars_from_months(months_data: list[dict]) -> list[list]:
    """Merge 一般 + 盤後 for near-month contract per complete trading day."""
    merged_days: dict[date, dict[str, dict[str, dict]]] = {}
    for md in months_data:
        for d, cmap in md.items():
            target = merged_days.setdefault(d, {})
            for c, smap in cmap.items():
                target.setdefault(c, {}).update(smap)

    bars: list[list] = []
    for d in sorted(merged_days):
        cmap = merged_days[d]
        day_contracts = [c for c, s in cmap.items() if "一般" in s]
        if not day_contracts:
            # Skip future/incomplete trading days that only have 盤後 so far
            continue
        target_c = tx_near_contract(d)
        if target_c not in day_contracts:
            # Fallback if target contract wasn't listed (e.g. holiday shift edge case):
            # pick smallest contract >= target_c that has 一般, else smallest active
            candidates = sorted(c for c in day_contracts if c >= target_c)
            target_c = candidates[0] if candidates else sorted(day_contracts)[0]

        smap = cmap[target_c]
        day_r = smap["一般"]
        night_r = smap.get("盤後")

        if night_r:
            o = night_r["o"]
            h = max(night_r["h"], day_r["h"])
            l = min(night_r["l"], day_r["l"])
            c = day_r["c"]
            v = night_r["v"] + day_r["v"]
        else:
            o, h, l, c, v = day_r["o"], day_r["h"], day_r["l"], day_r["c"], day_r["v"]

        bars.append([d.isoformat(), o, h, l, c, int(round(v)), target_c])
    return bars


def load_js_array(path: Path, var_token: str) -> list:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    idx = text.find(var_token)
    if idx < 0:
        return []
    start = text.find("[", idx + len(var_token))
    end = text.rfind("]")
    if start < 0 or end < start:
        return []
    return json.loads(text[start : end + 1])


def load_manifest(path: Path) -> dict:
    if not path.exists():
        return {"months": [], "days": []}
    text = path.read_text(encoding="utf-8")
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < start:
        return {"months": [], "days": []}
    return json.loads(text[start : end + 1])


def write_if_changed(path: Path, content: str) -> bool:
    if path.exists() and path.read_text(encoding="utf-8") == content:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True


def list_available_tick_dates() -> list[date]:
    html = http_get("https://www.taifex.com.tw/cht/3/futPrevious30DaysSalesData").decode("utf-8", "ignore")
    names = sorted(set(re.findall(r"Daily_(\d{4})_(\d{2})_(\d{2})\.zip", html)))
    out = []
    for y, m, d in names:
        out.append(date(int(y), int(m), int(d)))
    return out


def fetch_tick_zip(d: date, use_cache: bool = True) -> bytes | None:
    CACHE_TICKS.mkdir(parents=True, exist_ok=True)
    name = f"Daily_{d.year:04d}_{d.month:02d}_{d.day:02d}.zip"
    cache_path = CACHE_TICKS / name
    if use_cache and cache_path.exists() and cache_path.stat().st_size > 1000:
        raw = cache_path.read_bytes()
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                if zf.namelist():
                    return raw
        except Exception:
            pass

    url = f"https://www.taifex.com.tw/file/taifex/Dailydownload/DailydownloadCSV/{name}"
    for attempt in range(4):
        try:
            raw = http_get(url, tries=2, timeout=90)
            if len(raw) < 500:
                log(f"  {name} too small ({len(raw)}B)")
                return None
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                if not zf.namelist():
                    raise zipfile.BadZipFile("empty zip")
            if use_cache:
                cache_path.write_bytes(raw)
            return raw
        except Exception as e:
            log(f"  retry {attempt+1}/4 {name}: {e}")
            time.sleep(2.0 * (attempt + 1))
    return None


def parse_1m_bars_from_tick_zip(d: date, raw_zip: bytes) -> list[list] | None:
    """Build 1-minute full-session bars [ts_epoch_sec, o, h, l, c, vol] for trading day d.
    Returns None if day session (08:45-13:45) has not been published yet."""
    contract = tx_near_contract(d)
    ymd = d.strftime("%Y%m%d")
    ticks: list[tuple[str, str, float, int]] = []
    day_seen = False

    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        for nm in zf.namelist():
            with zf.open(nm) as fh:
                for bline in fh:
                    if not bline.startswith(b"2"):
                        continue
                    head = bline[:24]
                    if b",TX" not in head:
                        continue
                    parts = bline.decode("ascii", "ignore").split(",")
                    if len(parts) < 6:
                        continue
                    if parts[1].strip() != "TX" or parts[2].strip() != contract:
                        continue
                    dd = parts[0].strip()
                    t = parts[3].strip().zfill(6)
                    try:
                        px_f = float(parts[4].strip())
                        px = int(px_f) if px_f.is_integer() else px_f
                        bs = int(float(parts[5].strip()))
                    except Exception:
                        continue
                    if dd == ymd and "084500" <= t <= "134559":
                        day_seen = True
                    ticks.append((dd, t, px, bs))

    if not ticks or not day_seen:
        return None

    # Sort chronologically while preserving file order within identical second
    ticks.sort(key=lambda x: (x[0], x[1]))

    # Aggregate to 1-min bars in Asia/Taipei
    # Note: opening auction at 08:45:00 or 15:00:00 has second 00..59 -> bucket HH:MM:00.
    # Final ticks right at 13:45:00 (closing print, if any) fold into 13:44:00?
    # Wait: regular minute bars are 08:45..13:44 (300 bars) and 15:00..04:59 (840 bars).
    # Let's check if any tick occurs at 13:45:xx or 05:00:xx; fold exact :00 boundary prints (e.g. 13:45:00 -> 13:44:00, 05:00:00 -> 04:59:00) so there is no 1-tick stub bar.
    bars_map: dict[int, list] = {}
    dt_cache: dict[tuple[str, str], int] = {}

    for dd, t, px, bs in ticks:
        hhmm = t[:4]
        if dd == ymd and hhmm == "1345":
            hhmm = "1344"
        elif hhmm == "0500":
            hhmm = "0459"
        key = (dd, hhmm)
        ts = dt_cache.get(key)
        if ts is None:
            dt_obj = datetime(
                int(dd[:4]), int(dd[4:6]), int(dd[6:8]),
                int(hhmm[:2]), int(hhmm[2:4]), 0,
                tzinfo=TAIPEI,
            )
            ts = int(dt_obj.timestamp())
            dt_cache[key] = ts
        bar = bars_map.get(ts)
        if bar is None:
            bars_map[ts] = [ts, px, px, px, px, bs]
        else:
            if px > bar[2]:
                bar[2] = px
            if px < bar[3]:
                bar[3] = px
            bar[4] = px
            bar[5] += bs

    # Convert B+S volume to single-counted volume (round to nearest int)
    out = []
    for ts in sorted(bars_map):
        b = bars_map[ts]
        b[5] = b[5] // 2
        out.append(b)
    return out


def format_daily_js(bars: list[list], updated_at: str) -> str:
    meta = {
        "updated_at": updated_at,
        "start": bars[0][0] if bars else None,
        "end": bars[-1][0] if bars else None,
        "count": len(bars),
        "session": "全日盤（盤後＋一般，夜盤歸屬次一交易日）",
        "rollover": "每月第三個星期三結算日換月（當日切換至次近月）",
    }
    lines = [
        "// Auto-generated by scripts/update_tx.py. Do not edit manually.",
        f"window.TX_DAILY_META = {json.dumps(meta, ensure_ascii=False)};",
        "window.TX_DAILY = [",
    ]
    lines.extend("  " + json.dumps(b, ensure_ascii=False) + ("," if i < len(bars) - 1 else "") for i, b in enumerate(bars))
    lines.append("];")
    lines.append("")
    return "\n".join(lines)


def format_m1_month_js(ym: str, bars: list[list]) -> str:
    lines = [
        "// Auto-generated by scripts/update_tx.py. Append-only 1m full-session bars.",
        "window.TX_M1 = window.TX_M1 || {};",
        f'window.TX_M1["{ym}"] = [',
    ]
    lines.extend("  " + json.dumps(b, separators=(",", ":")) + ("," if i < len(bars) - 1 else "") for i, b in enumerate(bars))
    lines.append("];")
    lines.append("")
    return "\n".join(lines)


def format_manifest_js(manifest: dict) -> str:
    return (
        "// Auto-generated by scripts/update_tx.py.\n"
        f"window.TX_M1_MANIFEST = {json.dumps(manifest, ensure_ascii=False, indent=2)};\n"
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill-years", type=int, default=0, help="Fetch N years of monthly daily data (default 0 = recent 2 months incremental)")
    ap.add_argument("--backfill-ticks", action="store_true", help="Fetch all missing days in TAIFEX 30-day tick window")
    ap.add_argument("--no-cache", action="store_true", help="Do not use local cache")
    args = ap.parse_args()

    use_cache = not args.no_cache
    now_taipei = datetime.now(TAIPEI)
    today = now_taipei.date()
    updated_at = now_taipei.isoformat(timespec="seconds")

    # 1. Daily bars (6y backfill or incremental last 2 months)
    existing_daily = load_js_array(DATA_DIR / "daily.js", "window.TX_DAILY =")
    if args.backfill_years > 0 or not existing_daily:
        years = max(args.backfill_years, 6)
        start_y = today.year - years
        start_m = today.month
        y, m = start_y, start_m
        months_to_fetch = []
        while (y, m) <= (today.year, today.month):
            months_to_fetch.append((y, m))
            m += 1
            if m == 13:
                y, m = y + 1, 1
        log(f"Backfilling {len(months_to_fetch)} months of daily data ({start_y}-{start_m:02d}..{today.year}-{today.month:02d})...")
        months_data = [fetch_fut_month(yy, mm, use_cache=use_cache) for yy, mm in months_to_fetch]
        daily_bars = build_daily_bars_from_months(months_data)
    else:
        # Incremental: fetch previous month (if day <= 7 or last bar is in prev month) and current month
        months_to_fetch = []
        py, pm = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
        last_bar_date = existing_daily[-1][0] if existing_daily else ""
        if today.day <= 7 or last_bar_date < f"{today.year:04d}-{today.month:02d}-01":
            months_to_fetch.append((py, pm))
        months_to_fetch.append((today.year, today.month))
        log(f"Incremental daily fetch for {months_to_fetch}...")
        months_data = [fetch_fut_month(yy, mm, use_cache=use_cache) for yy, mm in months_to_fetch]
        new_bars = build_daily_bars_from_months(months_data)
        by_date = {b[0]: b for b in existing_daily}
        for b in new_bars:
            by_date[b[0]] = b
        daily_bars = [by_date[k] for k in sorted(by_date)]

    if daily_bars != existing_daily or not (DATA_DIR / "daily.js").exists():
        daily_changed = write_if_changed(DATA_DIR / "daily.js", format_daily_js(daily_bars, updated_at))
    else:
        daily_changed = False
    log(f"Daily bars: {len(daily_bars)} ({daily_bars[0][0]} .. {daily_bars[-1][0]}), changed={daily_changed}")

    # 2. Intraday 1-min bars from TAIFEX 30-day tick window (append-only per YYYY-MM)
    manifest = load_manifest(DATA_DIR / "manifest.js")
    done_days = set(manifest.get("days") or [])
    avail_dates = list_available_tick_dates()
    missing_dates = [d for d in avail_dates if d.isoformat() not in done_days]
    log(f"TAIFEX 30-day tick list: {len(avail_dates)} dates; missing/unchecked: {len(missing_dates)}")

    touched_months: dict[str, dict[int, list]] = {}
    new_days_added = []

    for d in missing_dates:
        ym = d.strftime("%Y-%m")
        raw_zip = fetch_tick_zip(d, use_cache=use_cache)
        if not raw_zip:
            log(f"  skip {d}: failed to download zip")
            continue
        bars_1m = parse_1m_bars_from_tick_zip(d, raw_zip)
        if bars_1m is None:
            log(f"  skip {d}: incomplete (day session not published yet)")
            continue
        if ym not in touched_months:
            existing_m = load_js_array(M1_DIR / f"{ym}.js", f'window.TX_M1["{ym}"] =')
            touched_months[ym] = {b[0]: b for b in existing_m}
        for b in bars_1m:
            touched_months[ym][b[0]] = b
        done_days.add(d.isoformat())
        new_days_added.append((d.isoformat(), len(bars_1m)))
        log(f"  added {d}: {len(bars_1m)} 1m bars (contract {tx_near_contract(d)})")

    m1_changed = False
    for ym, bmap in sorted(touched_months.items()):
        sorted_bars = [bmap[ts] for ts in sorted(bmap)]
        if write_if_changed(M1_DIR / f"{ym}.js", format_m1_month_js(ym, sorted_bars)):
            m1_changed = True

    all_months = sorted(p.stem for p in M1_DIR.glob("*.js")) if M1_DIR.exists() else []
    sorted_days = sorted(done_days)
    total_1m = 0
    for ym in all_months:
        total_1m += len(load_js_array(M1_DIR / f"{ym}.js", f'window.TX_M1["{ym}"] ='))

    new_manifest = {
        "updated_at": updated_at,
        "months": all_months,
        "days": sorted_days,
        "start_date": sorted_days[0] if sorted_days else None,
        "end_date": sorted_days[-1] if sorted_days else None,
        "trading_days": len(sorted_days),
        "bars_1m": total_1m,
    }
    manifest_same = (
        (DATA_DIR / "manifest.js").exists()
        and manifest.get("months") == new_manifest["months"]
        and manifest.get("days") == new_manifest["days"]
        and manifest.get("bars_1m") == new_manifest["bars_1m"]
    )
    manifest_changed = False if manifest_same else write_if_changed(DATA_DIR / "manifest.js", format_manifest_js(new_manifest))
    log(f"1m archive: {len(sorted_days)} days ({new_manifest['start_date']} .. {new_manifest['end_date']}), {total_1m} bars, m1_changed={m1_changed}, manifest_changed={manifest_changed}")


if __name__ == "__main__":
    main()
