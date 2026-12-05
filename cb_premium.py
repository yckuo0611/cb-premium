#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
可轉債 vs 本股 折溢價篩選器(收盤資料)

用法:
    python cb_premium.py                 # 列出折價最多的前 20 檔
    python cb_premium.py --top 10        # 前 10 檔
    python cb_premium.py --desc          # 改成溢價最高的
    python cb_premium.py --date 20261202 # 指定可轉債行情日期
    python cb_premium.py --only-confirmed# 只列出「轉換價已確認」的
    python cb_premium.py --selftest      # 用內建假資料測試計算邏輯(不連網)

資料來源:
    可轉債收盤價 : 櫃買中心 RSta0113 每日行情檔(Big5 CSV)
    上市股價     : 證交所 MI_INDEX
    上櫃股價     : 櫃買中心 OpenAPI tpex_mainboard_daily_close_quotes(只有最新一天)
    轉換價       : conv_price.csv(你自己維護,最準)> 櫃買 OpenAPI 的「發行時轉換價」(可能已過時)

溢價率 = 可轉債收盤價 / 轉換價值 - 1,轉換價值 = 100 / 轉換價 * 股價(負數 = 折價)
這是收盤後資料,不是即時行情;不構成投資建議。
"""
import argparse
import csv
import datetime as dt
import io
import json
import os
import ssl
import sys
import urllib.request

UA = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "*/*",
    "Accept-Language": "zh-TW,zh;q=0.9",
    "Referer": "https://www.tpex.org.tw/",
}
TPEX_CB_URL = ("https://www.tpex.org.tw/storage/bond_zone/tradeinfo/cb/"
               "{y}/{ym}/RSta0113.{ymd}-C.csv")
TWSE_URL = ("https://www.twse.com.tw/exchangeReport/MI_INDEX"
            "?response=json&date={ymd}&type=ALLBUT0999")
TPEX_STOCK_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
TPEX_ISSUE_URL = "https://www.tpex.org.tw/openapi/v1/bond_ISSBD5_data"
CONV_FILE = "conv_price.csv"


# ---------------------------------------------------------------- 工具
def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    ctx = ssl.create_default_context()
    # Python 3.13+ 預設啟用 VERIFY_X509_STRICT,會拒絕缺少 Subject Key Identifier 的
    # 台灣政府網站憑證。只關掉這項嚴格檢查,憑證鏈與網域驗證仍然保留。
    if hasattr(ssl, "VERIFY_X509_STRICT"):
        ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return r.read()


def to_float(s):
    if s is None:
        return None
    s = str(s).replace(",", "").strip()
    if s in ("", "--", "-", "---", "N/A", "null"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def pick(d, *needles):
    """在 dict 的 key 中找第一個包含任一關鍵字(不分大小寫)的值。"""
    for k, v in d.items():
        kl = str(k).lower()
        if any(n.lower() in kl for n in needles):
            return v
    return None


# ---------------------------------------------------------------- 解析
def parse_cb_csv(raw_bytes):
    """RSta0113:Big5、每列第一欄是列型標籤,一檔兩列(等價/議價),
    代號名稱只出現在第一列。只取「等價」列的收市價。
    回傳 {cb代號: (名稱, 收市價, 成交量單位)}"""
    try:
        text = raw_bytes.decode("cp950")
    except UnicodeDecodeError:
        text = raw_bytes.decode("big5", errors="replace")
    header = None
    out = {}
    code = name = None
    for row in csv.reader(io.StringIO(text)):
        if not row:
            continue
        tag = row[0].strip()
        if tag == "HEADER":
            header = [c.strip() for c in row[1:]]
        elif tag == "BODY" and header:
            cells = [c.strip() for c in row[1:]]
            rec = dict(zip(header, cells))
            if rec.get("代號"):
                code, name = rec["代號"], rec.get("名稱", "")
            if rec.get("交易") != "等價" or not code:
                continue
            close = to_float(rec.get("收市"))
            if close is None or close <= 0:
                continue          # 當天沒成交
            out[code] = (name, close, to_float(rec.get("單位")) or 0)
    return out


def parse_twse(js):
    """MI_INDEX 新舊格式都試。回傳 {股票代號: 收盤價}"""
    out = {}
    tables = js.get("tables") or []
    cands = [(t.get("fields", []), t.get("data", [])) for t in tables]
    if js.get("fields9"):
        cands.append((js["fields9"], js.get("data9", [])))
    for fields, data in cands:
        if "證券代號" in fields and "收盤價" in fields:
            ic, ip = fields.index("證券代號"), fields.index("收盤價")
            for r in data:
                p = to_float(r[ip])
                if p is not None and p > 0:
                    out[str(r[ic]).strip()] = p
    return out


def parse_tpex_stock(js):
    """回傳 ({股票代號: 收盤價}, 資料日期字串或 None)"""
    out, date = {}, None
    for r in js:
        c = pick(r, "SecuritiesCompanyCode", "代號")
        p = to_float(pick(r, "Close", "收盤"))
        if date is None:
            date = pick(r, "Date", "日期")
        if c and p is not None and p > 0:
            out[str(c).strip()] = p
    return out, date


def parse_issue(js):
    """回傳 {cb代號: 發行時轉換價}。欄位名稱不確定,用關鍵字找。"""
    out = {}
    for r in js:
        c = pick(r, "債券代碼", "BondCode", "BondId", "SecuritiesCode")
        p = to_float(pick(r, "PriceAtIssuance", "發行時轉換價", "ConversionPrice",
                          "ConvPrice", "轉換價"))
        if c and p and p > 0:
            out[str(c).strip()] = p
    return out


def load_conv_override(path=CONV_FILE):
    """conv_price.csv 格式: cb_id,conv_price (第一列可有標題)"""
    out = {}
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.reader(f):
            if len(row) >= 2 and to_float(row[1]):
                out[row[0].strip()] = to_float(row[1])
    return out


# ---------------------------------------------------------------- 計算
def build_rows(cb, stocks, conv_override, conv_issue):
    rows = []
    for code, (name, cb_close, vol) in cb.items():
        if not code.isdigit() or len(code) < 5:
            continue                          # 私募債等
        stock_id = code[:4]
        sp = stocks.get(stock_id)
        if sp is None:
            continue
        if code in conv_override:
            cp, src = conv_override[code], "已確認"
        elif code in conv_issue:
            cp, src = conv_issue[code], "發行價(可能過時)"
        else:
            continue
        parity = 100.0 / cp * sp
        rows.append({
            "代號": code, "名稱": name, "股票": stock_id,
            "CB收盤": cb_close, "股價": sp, "轉換價": cp,
            "轉換價值": round(parity, 2),
            "溢價率%": round((cb_close / parity - 1) * 100, 2),
            "成交量": vol, "轉換價來源": src,
        })
    return rows


# ---------------------------------------------------------------- 抓資料
def fetch_cb(date=None):
    d = dt.datetime.strptime(date, "%Y%m%d").date() if date else dt.date.today()
    for back in range(0, 10):
        day = d - dt.timedelta(days=back)
        if day.weekday() >= 5:
            continue
        ymd = day.strftime("%Y%m%d")
        url = TPEX_CB_URL.format(y=ymd[:4], ym=ymd[:6], ymd=ymd)
        try:
            data = parse_cb_csv(http_get(url))
            if data:
                return ymd, data
            print(f"[除錯] {ymd} 檔案讀到了但解析不出資料: {url}", file=sys.stderr)
        except Exception as e:
            print(f"[除錯] {ymd} 失敗: {type(e).__name__}: {e}\n        {url}",
                  file=sys.stderr)
        if date:
            break
    raise SystemExit("找不到可轉債行情檔(可能尚未更新、休市,或連線被擋)")


def fetch_stocks(ymd):
    stocks = {}
    try:
        stocks.update(parse_twse(json.loads(http_get(TWSE_URL.format(ymd=ymd)))))
    except Exception as e:
        print(f"[警告] 上市股價抓取失敗: {e}", file=sys.stderr)
    try:
        tp, tdate = parse_tpex_stock(json.loads(http_get(TPEX_STOCK_URL)))
        stocks.update({k: v for k, v in tp.items() if k not in stocks})
        if tdate and str(tdate)[-4:] != ymd[4:]:
            print(f"[警告] 上櫃股價日期 {tdate} 與可轉債行情日 {ymd} 不一致,"
                  f"上櫃標的的溢價率僅供參考", file=sys.stderr)
    except Exception as e:
        print(f"[警告] 上櫃股價抓取失敗: {e}", file=sys.stderr)
    if not stocks:
        raise SystemExit("股價完全抓不到,請檢查網路")
    return stocks


def fetch_issue():
    try:
        js = json.loads(http_get(TPEX_ISSUE_URL))
        res = parse_issue(js)
        if not res:
            print(f"[除錯] 發行資料共 {len(js)} 筆,但抓不到轉換價欄位。"
                  f"第一筆內容: {json.dumps(js[0], ensure_ascii=False) if js else '(空)'}",
                  file=sys.stderr)
        return res
    except Exception as e:
        print(f"[警告] 發行時轉換價抓取失敗: {e}(只會用 conv_price.csv)", file=sys.stderr)
        return {}


# ---------------------------------------------------------------- 輸出
def show(rows, top, desc, ymd):
    rows.sort(key=lambda r: r["溢價率%"], reverse=desc)
    rows = rows[:top]
    print(f"\n可轉債行情日期: {ymd}   共 {len(rows)} 檔({'溢價最高' if desc else '折價最多'})")
    print(f"{'代號':<8}{'名稱':<10}{'CB收盤':>8}{'股價':>9}{'轉換價':>9}{'溢價率%':>9}  轉換價來源")
    for r in rows:
        print(f"{r['代號']:<8}{r['名稱']:<10}{r['CB收盤']:>8.2f}{r['股價']:>9.2f}"
              f"{r['轉換價']:>9.2f}{r['溢價率%']:>9.2f}  {r['轉換價來源']}")
    return rows


def save_csv(rows, ymd):
    path = f"cb_premium_{ymd}.csv"
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"\n已存檔: {os.path.abspath(path)}(可用 Excel 開啟)")


def save_html(rows, ymd, path, n_issue, n_total, max_price):
    import html
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    tr = []
    for r in rows:
        neg = r["溢價率%"] < 0
        cls = ' class="neg"' if neg else ""
        mark = "" if r["轉換價來源"] == "已確認" else " *"
        tr.append(
            f"<tr{cls}><td>{html.escape(r['代號'])}<br><small>{html.escape(r['名稱'])}</small></td>"
            f"<td>{r['CB收盤']:.2f}</td><td>{r['股價']:.2f}</td>"
            f"<td>{r['轉換價']:.2f}{mark}</td><td><b>{r['溢價率%']:+.2f}%</b></td></tr>")
    limit = f"可轉債收盤價 ≤ {max_price:g}" if max_price > 0 else "不限價格"
    doc = f"""<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>可轉債折溢價</title><style>
body{{font-family:-apple-system,"Noto Sans TC",sans-serif;margin:0;padding:12px;background:#fafafa;color:#222}}
h1{{font-size:18px;margin:0 0 4px}} .meta{{font-size:12px;color:#666;margin-bottom:10px}}
table{{width:100%;border-collapse:collapse;background:#fff;font-size:14px}}
th,td{{padding:8px 6px;border-bottom:1px solid #eee;text-align:right}}
th:first-child,td:first-child{{text-align:left}} th{{background:#f0f0f0;font-size:12px}}
tr.neg td{{background:#e8f5e9}} small{{color:#666}}
.note{{font-size:12px;color:#a33;margin-top:10px;line-height:1.6}}
</style></head><body>
<h1>可轉債折溢價(由低到高)</h1>
<div class="meta">行情日期 {ymd} · {limit} · 更新 {now}<br>綠底 = 折價(溢價率 &lt; 0)</div>
<table><tr><th>代號/名稱</th><th>CB收盤</th><th>股價</th><th>轉換價</th><th>溢價率</th></tr>
{''.join(tr)}</table>
<div class="note">* 標示的轉換價是「發行時」轉換價,多數已調降,實際溢價率通常更低。
{n_issue}/{n_total} 檔使用發行價。請把正確轉換價填進 conv_price.csv。<br>
收盤後資料,非即時行情,不構成投資建議。</div></body></html>"""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)
    print(f"已輸出網頁: {os.path.abspath(path)}")


# ---------------------------------------------------------------- 自我測試
def selftest():
    cb_csv = (
        'TITLE,櫃檯買賣轉(交)換公司債買賣斷交易行情表\n'
        'DATADATE,日期:115年12月02日\n'
        'ALIGN,C,L,C,R\n'
        'HEADER,代號,名稱,交易,收市,漲跌,開市,最高,最低,筆數,單位,金額,均價\n'
        'BODY,"11011","台泥一永  ","等價","103.90 ","","","","","5","20","",""\n'
        'BODY,"","","議價","","","","","","","","",""\n'
        'BODY,"49675","十銓五    ","等價","150.00","","","","","3","10","",""\n'
        'BODY,"","","議價","","","","","","","","",""\n'
        'BODY,"99999","無成交一  ","等價","","","","","","","","",""\n'
        'BODY,"","","議價","","","","","","","","",""\n'
        'BODY,"A0001","私募債    ","等價","100","","","","","1","1","",""\n'
    ).encode("cp950")
    cb = parse_cb_csv(cb_csv)
    assert set(cb) == {"11011", "49675", "A0001"}, cb
    assert cb["11011"][1] == 103.9 and cb["49675"][0] == "十銓五"
    twse = {"tables": [{"fields": ["證券代號", "證券名稱", "收盤價"],
                        "data": [["1101", "台泥", "25.05"], ["2330", "台積電", "--"]]}]}
    st = parse_twse(twse)
    assert st == {"1101": 25.05}, st
    tp, d = parse_tpex_stock([{"Date": "1151202", "SecuritiesCompanyCode": "4967",
                               "Close": "120.5"}])
    assert tp == {"4967": 120.5} and d == "1151202"
    issue = parse_issue([{"債券代碼": "11011", "發行時轉換價格": "36.5"}])
    assert issue == {"11011": 36.5}
    issue2 = parse_issue([{"BondCode": "49675", "PutOptionPrice": "100.0",
                           "Conversion/ExchangePriceAtIssuance": "120.5"},
                          {"BondCode": "", "Conversion/ExchangePriceAtIssuance": "0.0000"}])
    assert issue2 == {"49675": 120.5}, issue2
    stocks = {**st, **tp}
    rows = build_rows(cb, stocks, {"49675": 100.0}, issue)
    by = {r["代號"]: r for r in rows}
    assert "A0001" not in by
    # 台泥一永: 轉換價 36.5 -> 轉換價值 100/36.5*25.05 = 68.63 ; 溢價 = 103.9/68.63-1 = 51.4%
    assert abs(by["11011"]["轉換價值"] - 68.63) < 0.01
    assert abs(by["11011"]["溢價率%"] - 51.39) < 0.05, by["11011"]
    # 十銓五: 轉換價 100 -> 轉換價值 120.5 ; 溢價 = 150/120.5-1 = 24.48%
    assert abs(by["49675"]["溢價率%"] - 24.48) < 0.05, by["49675"]
    assert by["49675"]["轉換價來源"] == "已確認"
    print("selftest 通過")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--desc", action="store_true", help="改列溢價最高")
    ap.add_argument("--date", help="可轉債行情日期 YYYYMMDD")
    ap.add_argument("--min-volume", type=float, default=1, help="最低成交單位數")
    ap.add_argument("--max-price", type=float, default=120,
                    help="可轉債收盤價上限,預設 120;0 代表不限")
    ap.add_argument("--html", help="輸出手機版網頁到這個路徑,例如 docs/index.html")
    ap.add_argument("--no-csv", action="store_true", help="不輸出 CSV")
    ap.add_argument("--only-confirmed", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()

    ymd, cb = fetch_cb(a.date)
    stocks = fetch_stocks(ymd)
    override = load_conv_override()
    issue = {} if a.only_confirmed else fetch_issue()
    rows = build_rows(cb, stocks, override, issue)
    n_built = len(rows)
    rows = [r for r in rows if r["成交量"] >= a.min_volume]
    if a.max_price > 0:
        rows = [r for r in rows if r["CB收盤"] <= a.max_price]
    if not rows:
        stock_hit = sum(1 for c in cb if c[:4] in stocks)
        conv_hit = sum(1 for c in cb if c in override or c in issue)
        print(f"[除錯] 可轉債有成交 {len(cb)} 檔;股價 {len(stocks)} 檔"
              f"(對得上的 {stock_hit} 檔);轉換價 {len(override)+len(issue)} 筆"
              f"(對得上的 {conv_hit} 檔);算出 {n_built} 檔,"
              f"成交量過濾後 {len(rows)} 檔", file=sys.stderr)
        raise SystemExit("沒有可計算的資料")
    n_issue = sum(r["轉換價來源"] != "已確認" for r in rows)
    shown = show(rows, a.top, a.desc, ymd)
    if n_issue:
        print(f"\n注意: {n_issue}/{len(rows)} 檔使用發行時轉換價,多數已調降,"
              f"實際溢價率通常更低。請把正確轉換價填進 {CONV_FILE}。")
    if a.html:
        save_html(shown, ymd, a.html, n_issue, len(rows), a.max_price)
    if not a.no_csv:
        save_csv(sorted(rows, key=lambda r: r["溢價率%"], reverse=a.desc), ymd)


if __name__ == "__main__":
    main()
