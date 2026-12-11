#!/usr/bin/env python3
"""台股盤後資料（MCP 版）：透過公開的 TW Stock MCP Server 抓官方資料，輸出 data_tw.json。

用法：
    python3 scripts/fetch_tw_mcp.py --out /tmp/data_tw.json
    python3 scripts/fetch_tw_mcp.py --codes 2330 --out ...
    python3 scripts/fetch_tw_mcp.py --date 20261210 --out ...     # 指定交易日（補跑）
    python3 scripts/fetch_tw_mcp.py --wait-minutes 0 --out ...    # 法人資料沒出也不等

輸出結構與 fetch_tw.py 相同（build_dashboard.py 直接吃），另外多了：
  stocks[].valuation / foreign_holding / revenue / events（除權息）/ mops_news（公司重訊）
  context 一定有櫃買指數；market_chips（上市櫃法人金額、台指期法人未平倉、成交值）

設計：
- 每一塊資料都帶自己的 date，報告才能誠實講「這是哪天的數字」
- 交易日以「加權指數最新一筆」判定；今天是交易日但法人資料還沒出 → 每 3 分鐘重抓，最多 --wait-minutes（預設 8，整支跑完 < 10 分鐘）
- 融資融券約晚上 21:00 後才公布當日資料，下午跑拿到的是前一交易日，照實標註、不等
- 技術指標用還原權息價計算（除權息缺口不會被當成下跌），漲跌以除權息參考價為準；
  52 週高低與走勢圖用原始收盤，和看盤軟體對得起來
- 任何一塊失敗只寫進 warnings，其他照出；完全拿不到行情才以非 0 結束，讓排程改走備援
"""
import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import TPE, now_tpe, technicals  # noqa: E402
from mcp_client import MCP_URL, call  # noqa: E402

LOT = 1000  # 1 張 = 1000 股
SRC = "證交所/櫃買官方（經 TW Stock MCP）"


# ───────────────────────────────────────────── 文字解析小工具
def n(s):
    """'1,234.5'、'+1.70'、'-4,966,684'、'X0.00'、'13.01%'、'--' → float 或 None。"""
    if s is None:
        return None
    s = str(s).strip().replace(",", "").replace("+", "").lstrip("X").rstrip("%")
    if s in ("", "-", "--", "—", "N/A"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def iso8(s):
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}"


def roc_slash(s):
    y, m, d = s.split("/")
    return f"{int(y) + 1911:04d}-{int(m):02d}-{int(d):02d}"


def find_date(text):
    """回覆標頭裡的資料日期：實際資料日 > 20261210 > 115年12月10日 > 1151210。"""
    head = text[:240]
    m = re.search(r"實際資料日\s*(\d{8})", head)
    if m:
        return iso8(m.group(1))
    m = re.search(r"(?<!\d)(20\d{6})(?!\d)", head)
    if m:
        return iso8(m.group(1))
    m = re.search(r"(?<!\d)(1\d{2})年(\d{1,2})月(\d{1,2})日", head)
    if m:
        return f"{int(m.group(1)) + 1911:04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.search(r"(?<!\d)(1\d{2})(\d{2})(\d{2})(?!\d)", head)
    if m:
        return f"{int(m.group(1)) + 1911:04d}-{m.group(2)}-{m.group(3)}"
    return None


def row(text, code):
    """找出以股票代號開頭的那一行（容許排行前綴，如 '#90 5425 台半 | ...'）。"""
    pat = re.compile(rf"^\s*(?:#\d+\s+)?{re.escape(code)}(?=[\s|])")
    for ln in text.splitlines():
        if pat.match(ln):
            return ln
    return None


_KV = re.compile(r"([^\s|:：（）()，,]+)[:：]\s*([+\-X]?[\d,]+(?:\.\d+)?%?)")


def kv_list(line):
    return _KV.findall(line or "")


def kv(line):
    out = {}
    for k, v in kv_list(line):
        out.setdefault(k, v)
    return out


def stock_name(line, code):
    head = re.sub(r"^\s*#\d+\s+", "", line.split("|")[0]).strip()
    parts = head.split()
    return parts[1] if len(parts) > 1 and parts[0] == code else ""


def no_data(text):
    return text.strip().startswith("查無") or "查無" in text[:60]


# ───────────────────────────────────────────── 個股各區塊
def get_quote(code, mkt, ymd):
    tool, key = (("get_stock_daily_trading", "stock_no") if mkt == "TWSE"
                 else ("get_otc_daily", "stock_no"))
    txt, _ = call(tool, {key: code, "date": ymd})
    ln = row(txt, code)
    if not ln:
        return None
    d = kv(ln)
    raw_chg = str(d.get("漲跌", ""))
    return {
        "date": find_date(txt), "name": stock_name(ln, code),
        "open": n(d.get("開")), "high": n(d.get("高")), "low": n(d.get("低")),
        "close": n(d.get("收")),
        "change": None if raw_chg.startswith("X") else n(raw_chg),
        "no_compare": raw_chg.startswith("X") or None,
        "volume_shares": n(d.get("量")), "turnover": n(d.get("金額")),
        "transactions": n(d.get("筆數")),
    }


def get_chips(code, mkt, ymd):
    if mkt == "TWSE":
        txt, _ = call("get_twse_institutional_investors_by_stock", {"stock_no": code, "date": ymd})
        if no_data(txt) or "買賣超" not in txt:
            return None
        parts = re.split(r"─+\s*(.+?)\s*─+", txt)
        vals = {}
        for i in range(1, len(parts) - 1, 2):
            body = parts[i + 1]
            m = (re.search(r"合計買賣超[:：]\s*([\-\d,]+)", body)
                 or re.search(r"買賣超[:：]\s*([\-\d,]+)", body))
            if m:
                vals[parts[i]] = n(m.group(1))
        m = re.search(r"三大法人合計買賣超\s*═+\s*([\-\d,]+)", txt)
        fo = [v for k, v in vals.items() if k.startswith("外資")]
        tr = [v for k, v in vals.items() if k.startswith("投信")]
        de = [v for k, v in vals.items() if k.startswith("自營商")]
        if not (fo or tr or de):
            return None
        fo_v, tr_v, de_v = sum(fo) if fo else None, tr[0] if tr else None, de[0] if de else None
        total = n(m.group(1)) if m else sum(x or 0 for x in (fo_v, tr_v, de_v))
    else:
        txt, _ = call("get_otc_institutional", {"stock_no": code, "date": ymd})
        ln = row(txt, code)
        if not ln:
            return None
        d = kv(ln)
        fo_v, tr_v, de_v = n(d.get("外資")), n(d.get("投信")), n(d.get("自營商"))
        total = n(d.get("三大法人合計"))
        if total is None:
            total = sum(x or 0 for x in (fo_v, tr_v, de_v))
    r3 = lambda v: round(v / LOT, 3) if v is not None else None  # noqa: E731
    return {"date": find_date(txt), "foreign_net": r3(fo_v), "trust_net": r3(tr_v),
            "dealer_net": r3(de_v), "total_net": r3(total), "unit": "張"}


def get_margin(code, mkt, ymd):
    if mkt == "TWSE":
        txt, _ = call("get_margin_balance", {"stock_no": code, "date": ymd})
        hdr = next((ln for ln in txt.splitlines() if ln.startswith("欄位")), None)
        ln = row(txt, code)
        if not hdr or not ln:
            return None
        cols = [c.strip() for c in re.split(r"[:：]", hdr, maxsplit=1)[1].split("|")]
        vals = [c.strip() for c in ln.split("|")]
        pi = [i for i, c in enumerate(cols) if c == "前日餘額"]
        ti = [i for i, c in enumerate(cols) if c == "今日餘額"]
        if len(pi) < 2 or len(ti) < 2 or len(vals) <= max(pi + ti):
            return None
        mp, mb, sp, sb = n(vals[pi[0]]), n(vals[ti[0]]), n(vals[pi[1]]), n(vals[ti[1]])
        util = None
    else:
        txt, _ = call("get_otc_margin_balance", {"stock_no": code, "date": ymd})
        ln = row(txt, code)
        if not ln:
            return None
        segs = ln.split("|")
        fin = next((s for s in segs if s.strip().startswith("融資")), "")
        sht = next((s for s in segs if s.strip().startswith("融券")), "")

        def g(seg, lab):
            m = re.search(lab + r"\s*([\d,.]+)", seg)
            return n(m.group(1)) if m else None
        mp, mb, util = g(fin, "前日"), g(fin, "餘額"), g(fin, "使用率")
        sp, sb = g(sht, "前日"), g(sht, "餘額")
    diff = lambda a, b: (a - b) if (a is not None and b is not None) else None  # noqa: E731
    return {"date": find_date(txt), "margin_balance": mb, "margin_change": diff(mb, mp),
            "margin_util": util, "short_balance": sb, "short_change": diff(sb, sp), "unit": "張"}


def get_valuation(code, mkt, ymd):
    tool = "get_stock_valuation_ratios" if mkt == "TWSE" else "get_otc_valuation"
    txt, _ = call(tool, {"stock_no": code, "date": ymd})
    ln = row(txt, code)
    if not ln:
        return None
    d = kv(ln)
    return {"date": find_date(txt), "pe": n(d.get("本益比")), "yield": n(d.get("殖利率")),
            "pb": n(d.get("股價淨值比"))}


def get_foreign(code, mkt, ymd):
    tool = "get_foreign_holdings" if mkt == "TWSE" else "get_otc_foreign_holdings"
    txt, _ = call(tool, {"stock_no": code, "date": ymd})
    ln = row(txt, code)
    if not ln:
        return None
    d = kv(ln)
    return {"date": find_date(txt), "ratio": n(d.get("外資持股比率")),
            "shares": n(d.get("持有股數"))}


def get_revenue(code):
    txt, _ = call("get_company_monthly_revenue", {"code": code})
    rows = []
    for ln in txt.splitlines():
        m = re.match(r"^\s*(20\d{2}-\d{2})\s*\|", ln)
        if not m:
            continue
        pairs = kv_list(ln)
        cur = next((n(v) for k, v in pairs if k == "本月"), None)
        pct = [n(v) for k, v in pairs if k == "增減百分比"]
        mom = next((n(v) for k, v in pairs if k == "月增率"), None)
        rows.append({"month": m.group(1), "revenue_k": cur, "mom_pct": mom,
                     "yoy_pct": pct[0] if pct else None,
                     "ytd_yoy_pct": pct[1] if len(pct) > 1 else None})
    if not rows:
        return None
    rows.sort(key=lambda r: r["month"])
    last = rows[-1]
    if last["mom_pct"] is None and len(rows) > 1 and rows[-2]["revenue_k"]:
        last["mom_pct"] = round((last["revenue_k"] / rows[-2]["revenue_k"] - 1) * 100, 2)
    last["unit"] = "仟元"
    return last


def get_mops_news(code, ymd, after=None):
    txt, _ = call("get_company_major_news", {"code": code, "date": ymd})
    if no_data(txt):
        return []
    items, cur = [], None
    for ln in txt.splitlines():
        m = re.match(r"^(1\d{2}/\d{2}/\d{2})\s+(\d{2}:\d{2}:\d{2})\s*\|\s*(.+)$", ln)
        if m:
            cur = {"date": roc_slash(m.group(1)), "time": m.group(2)[:5], "title": m.group(3).strip(),
                   "detail": ""}
            items.append(cur)
        elif cur is not None and not ln.startswith("..."):
            cur["detail"] += " " + ln.strip()
    for it in items:
        it["detail"] = re.sub(r"\s+", " ", it["detail"]).strip()[:600]
    if after:
        items = [it for it in items if it["time"] >= after]
    return items


def get_history(code, td):
    """還原權息日 K：近 12 個月一次（伺服器上限），再補前 2 個月湊滿 52 週，並對齊還原因子。"""
    def ym(d, k):
        y, m = d.year, d.month + k
        while m <= 0:
            y, m = y - 1, m + 12
        return f"{y:04d}{m:02d}"
    _, a = call("get_adjusted_price_history",
                {"code": code, "start_month": ym(td, -11), "end_month": ym(td, 0)}, timeout=150)
    if not a or not a.get("bars"):
        raise RuntimeError("還原日K無資料")
    bars, adjs, note = list(a["bars"]), list(a.get("adjustments") or []), None
    try:
        _, b = call("get_adjusted_price_history",
                    {"code": code, "start_month": ym(td, -13), "end_month": ym(td, -12)}, timeout=150)
        fac = 1.0
        for e in adjs:
            fac *= e.get("factor") or 1.0
        first = bars[0]["day"]
        older = [dict(x, open=x["open"] * fac, high=x["high"] * fac, low=x["low"] * fac,
                      close=x["close"] * fac) for x in (b or {}).get("bars", []) if x["day"] < first]
        bars = older + bars
    except Exception as e:  # noqa: BLE001
        note = f"補前段歷史失敗（52 週高低可能不足一年）：{e}"
    return bars, adjs, note


# ───────────────────────────────────────────── 大盤
def get_turnover_month(ymd):
    txt, _ = call("get_market_turnover_history", {"date": ymd})
    out = []
    for ln in txt.splitlines():
        m = re.match(r"^(1\d{2}/\d{2}/\d{2})\s*\|\s*加權指數[:：]\s*([\d,.]+)\s*[（(]\s*([\-\d,.]+)\s*[）)]"
                     r".*?成交金額[:：]\s*([\d,]+)", ln)
        if m:
            out.append({"date": roc_slash(m.group(1)), "close": n(m.group(2)), "change": n(m.group(3)),
                        "value": n(m.group(4))})
    return sorted(out, key=lambda r: r["date"])


def get_otc_index(iso):
    txt, _ = call("get_otc_index", {"limit": 60})
    rows = []
    for ln in txt.splitlines():
        m = re.match(r"^\s*(20\d{6})\s*\|", ln)
        if m:
            d = kv(ln)
            rows.append({"date": iso8(m.group(1)), "close": n(d.get("收")), "change": n(d.get("漲跌"))})
    if not rows:
        return None
    rows.sort(key=lambda r: r["date"])
    hit = next((r for r in rows if r["date"] == iso), rows[-1])
    c, ch = hit["close"], hit["change"]
    pct = round(ch / (c - ch) * 100, 2) if (c is not None and ch is not None and c != ch) else None
    return {"symbol": "^TWOII", "name": "櫃買指數", "close": c, "change": ch, "change_pct": pct,
            "date": hit["date"], "source": "櫃買中心（經 TW Stock MCP）", "proxy": None}


def get_market_amounts(tool, ymd):
    txt, _ = call(tool, {"date": ymd})
    if no_data(txt):
        return None
    vals = {}
    for ln in txt.splitlines():
        m = re.match(r"^\s*(.+?)[:：].*?(?:買賣差額|買賣超)\s*[\-\d,.]+\s*億\s*[（(]\s*([\-\d,]+)\s*元", ln)
        if m:
            vals[m.group(1).strip()] = n(m.group(2))
    if not vals:
        return None
    yi = lambda v: round(v / 1e8, 2) if v is not None else None  # noqa: E731
    pick = lambda *keys: next((vals[k] for k in vals if any(k.startswith(x) for x in keys)), None)  # noqa: E731
    if tool == "get_market_institutional_amounts_history":
        fo = sum(v for k, v in vals.items() if k.startswith("外資"))
        de = sum(v for k, v in vals.items() if k.startswith("自營商"))
        tr, tot = pick("投信"), pick("合計")
    else:
        fo, tr, de = pick("外資及陸資合計"), pick("投信"), pick("自營商合計")
        tot = pick("三大法人合計")
    return {"date": find_date(txt), "foreign": yi(fo), "trust": yi(tr), "dealer": yi(de),
            "total": yi(tot), "unit": "億元"}


def get_futures_oi(start, end):
    txt, _ = call("get_institutional_traders_by_futures",
                  {"contract": "TXF", "start_date": start, "end_date": end})
    data, d, role = {}, None, None
    for ln in txt.splitlines():
        m = re.match(r"^▶\s*(\d{4}/\d{2}/\d{2})", ln)
        if m:
            d = m.group(1).replace("/", "-")
            data.setdefault(d, {})
            continue
        s = ln.strip()
        if s in ("自營商", "投信", "外資及陸資"):
            role = s
            continue
        m = re.search(r"未平倉口數.*淨\s*(-?[\d,]+)", ln)
        if m and d and role:
            data[d][role] = n(m.group(1))
    if not data:
        return None
    days = sorted(data)
    last = data[days[-1]]
    prev = data[days[-2]] if len(days) > 1 else {}
    fo, fo_prev = last.get("外資及陸資"), prev.get("外資及陸資")
    return {"date": days[-1], "contract": "臺股期貨（TXF）", "foreign_net_oi": fo,
            "foreign_net_oi_change": (fo - fo_prev) if (fo is not None and fo_prev is not None) else None,
            "trust_net_oi": last.get("投信"), "dealer_net_oi": last.get("自營商"), "unit": "口"}


# ───────────────────────────────────────────── 主流程
def safe(fn, *a, warn=None, label="", **k):
    try:
        return fn(*a, **k)
    except Exception as e:  # noqa: BLE001
        if warn is not None:
            warn.append(f"{label}失敗：{e}")
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--codes", default="")
    ap.add_argument("--date", default="", help="指定交易日 YYYYMMDD（補跑用，不等待）")
    ap.add_argument("--wait-minutes", type=float, default=8,
                    help="今天是交易日但法人資料還沒出時，最多等幾分鐘（預設 8）")
    ap.add_argument("--watchlist", default=os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "watchlist.json"))
    a = ap.parse_args()

    wl = json.load(open(a.watchlist, encoding="utf-8"))
    targets = wl["tw"]
    if a.codes:
        want = [c.strip() for c in a.codes.split(",") if c.strip()]
        targets = [t for t in targets if t["code"] in want]

    warn, t0 = [], time.time()
    now = datetime.now(TPE)
    today = now.strftime("%Y-%m-%d")

    # 1. 交易日：加權指數最新一筆（同時拿到大盤收盤與成交值）
    probe = a.date or now.strftime("%Y%m%d")
    tov = safe(get_turnover_month, probe, warn=warn, label="大盤成交資訊") or []
    if not tov or (a.date and iso8(a.date) < tov[0]["date"]):
        pm = (datetime.strptime(probe, "%Y%m%d").replace(day=1) - timedelta(days=1)).strftime("%Y%m%d")
        tov = (safe(get_turnover_month, pm, warn=warn, label="上月大盤成交資訊") or []) + tov
    if a.date:
        tov = [r for r in tov if r["date"] <= iso8(a.date)]
    if not tov:
        print("✗ 連加權指數都拿不到，MCP 可能無法使用", file=sys.stderr)
        sys.exit(2)
    if len(tov) < 2:
        pm = (datetime.strptime(tov[0]["date"], "%Y-%m-%d").replace(day=1) - timedelta(days=1))
        tov = (safe(get_turnover_month, pm.strftime("%Y%m%d"), warn=warn, label="上月大盤成交資訊") or []) + tov
    tov = sorted({r["date"]: r for r in tov}.values(), key=lambda r: r["date"])
    trading_date = tov[-1]["date"]
    prev_date = tov[-2]["date"] if len(tov) > 1 else None
    ymd, prev_ymd = trading_date.replace("-", ""), (prev_date or trading_date).replace("-", "")
    is_today = (trading_date == today) and not a.date
    if not a.date and trading_date != today:
        warn.append(f"今天（{today}）沒有加權指數資料，可能休市或尚未收盤；以下為 {trading_date} 的資料")

    tx = tov[-1]
    taiex = {"symbol": "^TWII", "name": "加權指數", "close": tx["close"], "change": tx["change"],
             "change_pct": round(tx["change"] / (tx["close"] - tx["change"]) * 100, 2)
             if tx["close"] is not None and tx["change"] is not None else None,
             "date": trading_date, "source": "證交所（經 TW Stock MCP）", "proxy": None}
    turnover = {"date": trading_date, "value": round(tx["value"] / 1e8, 2) if tx["value"] else None,
                "prev_value": round(tov[-2]["value"] / 1e8, 2) if len(tov) > 1 and tov[-2]["value"] else None,
                "unit": "億元"}

    # 2. 平行抓：個股各區塊 + 大盤籌碼
    jobs = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        for t in targets:
            c, mk = t["code"], t.get("market", "TWSE")
            jobs[(c, "quote")] = ex.submit(safe, get_quote, c, mk, ymd, warn=warn, label=f"{c} 收盤行情")
            jobs[(c, "chips")] = ex.submit(safe, get_chips, c, mk, ymd, warn=warn, label=f"{c} 三大法人")
            jobs[(c, "margin")] = ex.submit(safe, get_margin, c, mk, ymd, warn=warn, label=f"{c} 融資融券")
            jobs[(c, "valuation")] = ex.submit(safe, get_valuation, c, mk, ymd, warn=warn, label=f"{c} 本益比")
            jobs[(c, "foreign")] = ex.submit(safe, get_foreign, c, mk, ymd, warn=warn, label=f"{c} 外資持股")
            jobs[(c, "revenue")] = ex.submit(safe, get_revenue, c, warn=warn, label=f"{c} 月營收")
            jobs[(c, "news")] = ex.submit(safe, get_mops_news, c, ymd, warn=warn, label=f"{c} 公司重訊")
            if prev_date:
                jobs[(c, "news_prev")] = ex.submit(safe, get_mops_news, c, prev_ymd, "14:30",
                                                   warn=warn, label=f"{c} 前一日盤後重訊")
            jobs[(c, "hist")] = ex.submit(safe, get_history, c,
                                          datetime.strptime(trading_date, "%Y-%m-%d"),
                                          warn=warn, label=f"{c} 還原日K")
        jobs["otc_index"] = ex.submit(safe, get_otc_index, trading_date, warn=warn, label="櫃買指數")
        jobs["mkt_twse"] = ex.submit(safe, get_market_amounts, "get_market_institutional_amounts_history",
                                     ymd, warn=warn, label="上市法人買賣金額")
        jobs["mkt_tpex"] = ex.submit(safe, get_market_amounts, "get_otc_institutional_summary",
                                     ymd, warn=warn, label="上櫃法人買賣金額")
        jobs["futures"] = ex.submit(safe, get_futures_oi, prev_ymd, ymd, warn=warn, label="台指期法人未平倉")
        res = {k: f.result() for k, f in jobs.items()}

    # 3. 今天是交易日、但行情／法人還沒公布 → 等一下再抓（融資融券晚上才出，不等）
    def missing():
        out = []
        for t in targets:
            c, mk = t["code"], t.get("market", "TWSE")
            for key, fn in (("quote", get_quote), ("chips", get_chips)):
                if not res.get((c, key)) or res[(c, key)].get("date") != trading_date:
                    out.append(((c, key), fn, (c, mk, ymd)))
        for key, tool in (("mkt_twse", "get_market_institutional_amounts_history"),
                          ("mkt_tpex", "get_otc_institutional_summary")):
            if not res.get(key) or res[key].get("date") != trading_date:
                out.append((key, get_market_amounts, (tool, ymd)))
        if not res.get("futures") or res["futures"].get("date") != trading_date:
            out.append(("futures", get_futures_oi, (prev_ymd, ymd)))
        return out

    deadline = t0 + a.wait_minutes * 60
    while is_today and missing() and time.time() + 180 <= deadline:
        names = ", ".join(str(k[0] if isinstance(k, tuple) else k) for k, _, _ in missing())
        print(f"… 尚未公布：{names}，3 分鐘後重抓", flush=True)
        time.sleep(180)
        for key, fn, args in missing():
            got = safe(fn, *args)
            if got:
                res[key] = got

    # 4. 還是沒有當日資料 → 退回最新一筆（不帶日期），照實標日期
    for t in targets:
        c, mk = t["code"], t.get("market", "TWSE")
        for key, fn, lab in (("quote", get_quote, "收盤行情"), ("chips", get_chips, "三大法人"),
                             ("margin", get_margin, "融資融券"), ("valuation", get_valuation, "本益比"),
                             ("foreign", get_foreign, "外資持股")):
            if not res.get((c, key)):
                res[(c, key)] = safe(fn, c, mk, "", warn=warn, label=f"{c} 最新{lab}")
            got = res.get((c, key))
            if got and got.get("date") and got["date"] != trading_date and key in ("quote", "chips"):
                warn.append(f"{c} {lab}只有 {got['date']} 的資料（{trading_date} 尚未公布）")
    for key, tool in (("mkt_twse", "get_market_institutional_amounts_history"),
                      ("mkt_tpex", "get_otc_institutional_summary")):
        if not res.get(key):
            res[key] = safe(get_market_amounts, tool, "", warn=warn, label=f"最新{key}")

    # 5. 組裝
    stocks = []
    for t in targets:
        c, mk = t["code"], t.get("market", "TWSE")
        rec = {"code": c, "name": t["name"], "market": mk, "yahoo": t.get("yahoo")}
        q = res.get((c, "quote"))
        if q:
            rec["quote"] = {k: v for k, v in q.items() if k != "no_compare"}
        for key, out_key in (("chips", "chips"), ("valuation", "valuation"),
                             ("foreign", "foreign_holding"), ("revenue", "revenue")):
            if res.get((c, key)):
                rec[out_key] = res[(c, key)]
        m = res.get((c, "margin"))
        if m:
            if m.get("date") and m["date"] < trading_date:
                m["note"] = "融資融券約晚間 21:00 後才公布當日資料，此為前一交易日餘額"
            rec["margin"] = m
        news = (res.get((c, "news")) or []) + (res.get((c, "news_prev")) or [])
        if news:
            rec["mops_news"] = sorted(news, key=lambda x: (x["date"], x["time"]), reverse=True)[:6]

        hist = res.get((c, "hist"))
        if hist:
            bars, adjs, note = hist
            if note:
                warn.append(f"{c} {note}")
            # 補跑舊日期：截到交易日為止，並撤銷「交易日之後」的除權息還原，價位才對得上當天
            post = 1.0
            for e in adjs:
                if e.get("day", "") > trading_date:
                    post *= e.get("factor") or 1.0
            bars = [b for b in bars if b["day"] <= trading_date]
            if post != 1.0:
                bars = [dict(b, open=b["open"] / post, high=b["high"] / post, low=b["low"] / post,
                             close=b["close"] / post) for b in bars]
            adjs = [e for e in adjs if e.get("day", "") <= trading_date]
        if hist and bars:
            # 歷史還沒收進今天、但官方收盤已出 → 用收盤補上最後一根（最新一天還原價＝原始價）
            if q and q.get("date") and q["date"] > bars[-1]["day"] and q.get("close") is not None:
                bars.append({"day": q["date"], "open": q["open"], "high": q["high"], "low": q["low"],
                             "close": q["close"], "raw_close": q["close"], "volume": q["volume_shares"]})
                if q.get("no_compare"):
                    warn.append(f"{c} 今日除權息但還原日K尚未更新，漲跌暫以前日收盤計算")
            adj_bars = [{"date": b["day"], "open": b["open"], "high": b["high"], "low": b["low"],
                         "close": b["close"], "volume": b["volume"]} for b in bars]
            tech = technicals(adj_bars)
            raws = [b["raw_close"] for b in bars if b.get("raw_close") is not None][-250:]
            if tech and raws:
                tech["close"] = round(raws[-1], 2)
                tech["high52"], tech["low52"] = round(max(raws), 2), round(min(raws), 2)
                tech["pct_from_high52"] = round((raws[-1] - max(raws)) / max(raws) * 100, 2)
                tech["basis"] = "還原權息"
                tech["bars"] = len(bars)
            rec["technical"] = tech
            rec["history"] = [{"d": b["day"], "c": round(b["raw_close"], 2), "v": b["volume"]}
                              for b in bars[-60:]]
            last_day = bars[-1]["day"]
            evs = [e for e in adjs if e.get("day") == last_day]
            if evs:
                kind_map = {"息": "除息", "權": "除權", "權息": "除權息"}
                rec["events"] = [{
                    "date": e["day"], "kind": kind_map.get(e.get("kind"), e.get("kind")),
                    "close_before": e.get("close_before"), "reference": e.get("reference"),
                    "note": (f"今日{kind_map.get(e.get('kind'), e.get('kind'))}：前收 {e['close_before']:,.2f}"
                             f" → 參考價 {e['reference']:,.2f}，漲跌以參考價計算")} for e in evs]
            prev_adj = bars[-2]["close"] if len(bars) > 1 else None
            lb = bars[-1]
            if q and q.get("date") == last_day:
                base = dict(rec["quote"])
            else:
                base = {"date": last_day, "name": t["name"], "open": lb["open"], "high": lb["high"],
                        "low": lb["low"], "close": lb["raw_close"], "volume_shares": lb["volume"]}
                if q:
                    warn.append(f"{c} 官方收盤行情只到 {q.get('date')}，價格改用還原日K {last_day}")
            close = base.get("close")
            if close is not None and prev_adj:
                chg = round(close - prev_adj, 2)
                off = q.get("change") if (q and q.get("date") == last_day) else None
                # 除權息當天證交所的漲跌欄是「X0.00」（不比價），只會顯示 0.00，這時以參考價推算為準；
                # 平常日兩邊應該一致，不一致就以官方為準並記下來
                if off is not None and abs(off - chg) > 0.051 and not evs and off != 0:
                    warn.append(f"{c} 漲跌核對不一致：官方 {off:+.2f}、還原日K推算 {chg:+.2f}，採官方")
                    chg = off
                    prev_adj = close - chg
                base["change"] = chg
                base["change_pct"] = round(chg / prev_adj * 100, 2)
                base["reference_price"] = round(prev_adj, 2)
            base["source"] = SRC
            rec["resolved"] = base
        elif q:
            rec["resolved"] = dict(rec["quote"], source=SRC,
                                   change_pct=None if q.get("change") is None or not q.get("close")
                                   else round(q["change"] / (q["close"] - q["change"]) * 100, 2))
            warn.append(f"{c} 還原日K失敗，技術指標從缺")
        stocks.append(rec)

    ctx = [taiex]
    if res.get("otc_index"):
        ctx.append(res["otc_index"])
        if res["otc_index"]["date"] != trading_date:
            warn.append(f"櫃買指數只到 {res['otc_index']['date']}")
    market = {"date": trading_date, "twse": res.get("mkt_twse"), "tpex": res.get("mkt_tpex"),
              "futures": res.get("futures"), "turnover": turnover}

    ok = any(s.get("resolved") for s in stocks)
    payload = {
        "market": "tw", "generated_at": now_tpe(), "trading_date": trading_date,
        "stocks": stocks, "context": ctx, "market_chips": market, "warnings": warn,
        "data_source": "TW Stock MCP",
        "source_note": ("資料來源：公開的 TW Stock MCP Server（twjackysu/TWSEMCPServer），"
                        "彙整證交所、櫃買中心、期交所、公開資訊觀測站官方資料。"
                        "技術指標以還原權息日K自行計算（MA／RSI 14／KD 9,3,3／MACD 12,26,9），"
                        "52 週高低與走勢圖為原始收盤。"),
        "mcp_url": MCP_URL, "elapsed_sec": round(time.time() - t0, 1),
    }
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print(f"寫出 {a.out}｜交易日 {trading_date}｜標的 {len(stocks)}｜警告 {len(warn)}｜"
          f"{payload['elapsed_sec']} 秒")
    for s in stocks:
        r = s.get("resolved") or {}
        ch, mg = s.get("chips") or {}, s.get("margin") or {}
        print(f"  {s['code']} {s['name']}：收 {r.get('close')}（{r.get('change_pct')}%，{r.get('date')}）"
              f"｜法人 {ch.get('total_net')} 張（{ch.get('date')}）｜融資 {mg.get('margin_change')}（{mg.get('date')}）")
    for w in warn:
        print("  ⚠", w)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
