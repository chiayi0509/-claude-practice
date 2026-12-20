"""
台股即時報價小伺服器

用法：在這個資料夾執行  python stock_server.py
然後用瀏覽器打開      http://localhost:8000

為什麼需要它：證交所、Yahoo、Google 新聞的資料不允許網頁直接讀取（瀏覽器的 CORS 限制），
所以由這支程式在你的電腦上幫網頁去拿資料，再轉交給網頁。

網頁可以向它要這些資料（都是 JSON）：
  /api/quote?codes=2330,2317     即時報價 + 五檔
  /api/intraday?code=2330&market=上市   今天的分時走勢（每分鐘一筆）
  /api/kline?code=2330&market=上市&period=day   K 線（day 日K / week 週K / month 月K）
  /api/news?code=2330&name=台積電       近 7 天新聞（拿來找漲跌原因）
  /api/announce?code=2330        公司重大訊息
  /api/stocks                    全部上市櫃股票的收盤資料（搜尋名稱、漲幅排行用）
  /api/market                    加權、櫃買、類股指數 + 台指期（日盤、夜盤）
  /api/version                   伺服器的程式版本（啟動器判斷要不要重開用）
  代號 T00 代表加權指數，可以像股票一樣查 quote / intraday / kline
"""

import base64
import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote

# ---- 在自己電腦跑 vs. 在 Google Cloud Run 跑 ----
# Cloud Run 會自動設定 K_SERVICE（服務名稱）和 PORT（要用的連接埠），用它們判斷現在在哪裡
IN_CLOUD = "K_SERVICE" in os.environ
PORT = int(os.environ.get("PORT", 8000))
# 在雲端要接受外面的連線（0.0.0.0）；在自己電腦只給本機用（127.0.0.1）
HOST = os.environ.get("HOST", "0.0.0.0" if IN_CLOUD else "127.0.0.1")
# 網站密碼：有設定就要先登入才能用。雲端一定要設（見最下面的檢查）
PASSWORD = os.environ.get("STOCK_PASSWORD", "")
FOLDER = Path(__file__).parent  # 這支程式所在的資料夾
# 程式版本 = 這個檔案最後修改的時間。啟動器用它判斷「在跑的伺服器是不是舊版」，舊版就重開
CODE_VERSION = str(Path(__file__).stat().st_mtime)
TWSE_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?json=1&delay=0&ex_ch="
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1m&range=1d"
GOOGLE_NEWS_URL = "https://news.google.com/rss/search?q={q}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
TWSE_ALL_URL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TPEX_ALL_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
TWSE_ANNOUNCE_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap04_L"
TPEX_ANNOUNCE_URL = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O"
TAIFEX_URL = "https://mis.taifex.com.tw/futures/api/getQuoteList"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

# 網頁最上方要顯示的大盤指數：(證交所頻道, 顯示名稱)
INDEX_CHANNELS = [("tse_t00.tw", "加權指數"), ("otc_o00.tw", "櫃買指數")]
# 類股指數
SECTOR_CHANNELS = [
    ("tse_t13.tw", "電子"), ("tse_t24.tw", "半導體"), ("tse_t28.tw", "電子零組件"), ("tse_t25.tw", "電腦週邊"),
    ("tse_t26.tw", "光電"), ("tse_t27.tw", "通信網路"), ("tse_t17.tw", "金融保險"), ("tse_t15.tw", "航運"),
    ("tse_t22.tw", "生技醫療"), ("tse_t10.tw", "鋼鐵"), ("tse_t03.tw", "塑膠"), ("tse_t14.tw", "建材營造"),
]
# 可以像股票一樣看走勢圖的指數：代號 → (證交所頻道, Yahoo 代號)
# （櫃買指數 Yahoo 沒有資料，所以只有加權指數）
INDEX_CODES = {"T00": ("tse_t00.tw", "^TWII")}


def to_number(text):
    """外部資料的數字常是文字，例如 "2125.0000"、"+0.12 "；沒有資料時是 "-"。轉成數字，失敗就回傳 None。"""
    try:
        return float(str(text).strip())
    except (TypeError, ValueError):
        return None


def download(url, timeout=10):
    """下載網址內容，回傳文字。"""
    request = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8")


# ---- 簡單的快取：同樣的資料在幾分鐘內重複要，就直接用上次的，不用再去外面抓 ----
_cache = {}


def cached(key, seconds, make):
    now = time.time()
    if key in _cache and now - _cache[key][0] < seconds:
        return _cache[key][1]
    try:
        value = make()
    except Exception:
        if key in _cache:
            return _cache[key][1]  # 外面暫時抓不到（例如被限制次數），先用上一次的資料
        raise
    _cache[key] = (now, value)
    return value


def split_levels(text):
    """五檔的格式像 "2130.0000_2135.0000_..._"，拆成數字清單。"""
    return [to_number(x) for x in (text or "").split("_") if x]


def fetch_quotes(codes):
    """向證交所查詢股價。每個代號同時查上市(tse)和上櫃(otc)，存在的那個才會有資料。"""
    channels = []
    for code in codes:
        if code in INDEX_CODES:
            channels.append(INDEX_CODES[code][0])  # 指數有自己的頻道名稱
            continue
        channels.append(f"tse_{code}.tw")
        channels.append(f"otc_{code}.tw")
    raw = json.loads(download(TWSE_URL + "|".join(channels)))

    quotes = []
    for item in raw.get("msgArray", []):
        if not item.get("c"):
            continue  # 查無此股票（或上市股去查上櫃）時，證交所會回傳空白資料，跳過
        yesterday = to_number(item.get("y"))  # 昨日收盤價
        price = to_number(item.get("z"))      # 最近成交價
        if price is None:
            # 剛好這一刻沒有成交時，改用最佳買價(第一檔)當參考
            price = to_number((item.get("b") or "").split("_")[0])
        change = None
        percent = None
        if price is not None and yesterday:
            change = price - yesterday
            percent = change / yesterday * 100
        quotes.append({
            "code": item.get("c").upper(),  # 指數的代號是小寫 t00，統一轉大寫
            "name": item.get("n"),
            "fullname": item.get("nf"),
            "market": "上市" if item.get("ex") == "tse" else "上櫃",
            "price": price,
            "yesterday": yesterday,
            "change": change,
            "percent": percent,
            "open": to_number(item.get("o")),
            "high": to_number(item.get("h")),
            "low": to_number(item.get("l")),
            "limitUp": to_number(item.get("u")),    # 漲停價
            "limitDown": to_number(item.get("w")),  # 跌停價
            "volume": to_number(item.get("v")),     # 累積成交量(張)
            "asks": split_levels(item.get("a")),    # 委賣價（五檔）
            "askVols": split_levels(item.get("f")),
            "bids": split_levels(item.get("b")),    # 委買價（五檔）
            "bidVols": split_levels(item.get("g")),
            "date": item.get("d"),
            "time": item.get("t"),
            "ts": int(item["tlong"]) if str(item.get("tlong", "")).isdigit() else None,  # 資料時間(毫秒)
        })
    return quotes


def yahoo_symbol(code, market):
    """Yahoo 財經的代號：上市 2330.TW、上櫃 6488.TWO、加權指數 ^TWII（^ 要轉成網址格式 %5E）。"""
    if code in INDEX_CODES:
        return quote(INDEX_CODES[code][1])
    return f"{code}.TWO" if market == "上櫃" else f"{code}.TW"


def fetch_intraday(code, market):
    """今天（或最近一個交易日）每分鐘的成交價與成交量，來源是 Yahoo 財經。"""
    symbol = yahoo_symbol(code, market)
    raw = json.loads(download(YAHOO_CHART_URL.format(symbol=symbol)))
    result = raw["chart"]["result"][0]
    meta = result["meta"]
    quote_data = result["indicators"]["quote"][0]
    points = []
    for ts, close, volume in zip(result.get("timestamp", []), quote_data["close"], quote_data["volume"]):
        if close is None:
            continue
        # [時間(毫秒), 成交價, 這一分鐘的成交量(張)]；Yahoo 的量是「股」，1 張 = 1000 股
        points.append([ts * 1000, round(close, 2), round((volume or 0) / 1000)])
    session = meta.get("currentTradingPeriod", {}).get("regular", {})
    return {
        "prevClose": meta.get("chartPreviousClose") or meta.get("previousClose"),
        "start": session.get("start", 0) * 1000,
        "end": session.get("end", 0) * 1000,
        "points": points,
    }


# K 線的種類 → (Yahoo 的資料間隔, 抓多長的時間)
KLINE_PERIODS = {"day": ("1d", "2y"), "week": ("1wk", "10y"), "month": ("1mo", "max")}
YAHOO_KLINE_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval={interval}&range={range}"


def fetch_kline(code, market, period):
    """日K/週K/月K：每一根 K 棒的 開、高、低、收、量，來源是 Yahoo 財經。"""
    interval, length = KLINE_PERIODS[period]
    symbol = yahoo_symbol(code, market)

    def make():
        raw = json.loads(download(YAHOO_KLINE_URL.format(symbol=symbol, interval=interval, range=length)))
        result = raw["chart"]["result"][0]
        q = result["indicators"]["quote"][0]
        candles = []
        for row in zip(result.get("timestamp", []), q["open"], q["high"], q["low"], q["close"], q["volume"]):
            ts, open_, high, low, close, volume = row
            if None in (open_, high, low, close):
                continue  # 停牌或資料缺漏的那天跳過
            # [時間(毫秒), 開, 高, 低, 收, 量(張)]
            candles.append([ts * 1000, round(open_, 2), round(high, 2), round(low, 2), round(close, 2), round((volume or 0) / 1000)])
        # Yahoo 的週K、月K 最後面會多附一根「今天」的 K 棒，跟本週（本月）那根重複，
        # 把它的最高、最低、收盤併進前一根後刪掉
        if period != "day" and len(candles) >= 2:
            prev, last = candles[-2], candles[-1]
            same_period = (time.gmtime(prev[0] / 1000 + 28800)[:2] == time.gmtime(last[0] / 1000 + 28800)[:2]
                           if period == "month" else last[0] - prev[0] < 7 * 86400 * 1000)
            if same_period:
                prev[2], prev[3], prev[4] = max(prev[2], last[2]), min(prev[3], last[3]), last[4]
                candles.pop()
        return {"candles": candles}
    return cached(f"kline:{symbol}:{period}", 60, make)


def search_news(query):
    """用 Google 新聞搜尋，回傳 [{title, source, link, time}]。"""
    xml_text = download(GOOGLE_NEWS_URL.format(q=quote(query)))
    news = []
    for item in ET.fromstring(xml_text).iter("item"):
        title = " ".join((item.findtext("title") or "").split())  # 去掉標題裡多餘的換行和空白
        source = item.findtext("source") or ""
        if source and title.endswith(" - " + source):
            title = title[: -len(" - " + source)]  # 標題後面會附上媒體名稱，拿掉
        try:
            published = parsedate_to_datetime(item.findtext("pubDate")).timestamp() * 1000
        except (TypeError, ValueError):
            published = 0
        news.append({"title": title, "source": source, "link": item.findtext("link"), "time": published})
    return news


# 不是新聞的東西：網友討論區、個股資料頁、標題只有網址的貼文
NOT_NEWS = re.compile(
    r"股市爆料同學會|個股 - 股市|CMoney台股股市|個股概覽|股利政策|主力券商|河流圖|本益比查詢|持股明細"
    r"|成分股比例|熱門話題|https?://"
)
NEWS_LIMIT = 10  # 只留最新的 10 筆


def is_real_news(item):
    return not NOT_NEWS.search(item["title"])


def fetch_news(code, name):
    def make():
        news, seen_titles = [], set()

        def add(items):
            for n in items:
                key = re.sub(r"\s", "", n["title"])  # 同一篇新聞可能被不同網站轉載，用標題去掉重複
                if is_real_news(n) and key not in seen_titles:
                    seen_titles.add(key)
                    news.append(n)

        if code in INDEX_CODES:
            add(search_news("台股 加權指數 when:7d"))  # 指數沒有公司名稱，改搜大盤新聞
        else:
            add(search_news(f"{name} {code} when:7d"))
        if len(news) < NEWS_LIMIT:
            # 過濾後不到 10 筆，放寬條件再搜一次：只用名稱 + 「股」
            add(search_news(f"\"{name}\" 股 when:7d"))
        news.sort(key=lambda n: n["time"], reverse=True)  # 最新的排前面
        return news[:NEWS_LIMIT]
    return cached(f"news:{code}", 600, make)


def roc_to_text(roc):
    """民國日期 "1151218" → "2026/12/18"。"""
    roc = str(roc or "").strip()
    if len(roc) != 7 or not roc.isdigit():
        return roc
    return f"{int(roc[:3]) + 1911}/{roc[3:5]}/{roc[5:]}"


def fetch_announcements(code):
    """公司重大訊息（上市 + 上櫃，證交所與櫃買中心每天更新）。"""
    def load_all():
        rows = []
        for url in (TWSE_ANNOUNCE_URL, TPEX_ANNOUNCE_URL):
            try:
                for row in json.loads(download(url, timeout=15)):
                    row = {k.strip(): v for k, v in row.items()}  # 有些欄位名稱後面多一個空白
                    rows.append({
                        "code": row.get("公司代號") or row.get("SecuritiesCompanyCode"),
                        "date": roc_to_text(row.get("發言日期")),
                        "time": str(row.get("發言時間", "")).zfill(6),
                        "subject": (row.get("主旨") or "").replace("\r", "").replace("\n", ""),
                        "detail": (row.get("說明") or "").replace("\r", ""),
                    })
            except Exception:
                pass  # 其中一邊抓不到，另一邊還是可以用
        return rows
    rows = cached("announce", 600, load_all)
    return [r for r in rows if r["code"] == code]


def fetch_all_stocks():
    """全部上市、上櫃股票最近一個交易日的收盤資料。30 分鐘更新一次。"""
    def make():
        stocks = []
        date = ""
        for row in json.loads(download(TWSE_ALL_URL, timeout=20)):
            close, change = to_number(row.get("ClosingPrice")), to_number(row.get("Change"))
            date = date or roc_to_text(row.get("Date"))
            stocks.append(make_stock(row.get("Code"), row.get("Name"), "上市",
                                     close, change, to_number(row.get("TradeVolume"))))
        for row in json.loads(download(TPEX_ALL_URL, timeout=20)):
            close, change = to_number(row.get("Close")), to_number(row.get("Change"))
            stocks.append(make_stock(row.get("SecuritiesCompanyCode"), row.get("CompanyName"), "上櫃",
                                     close, change, to_number(row.get("TradingShares"))))
        return {"date": date, "stocks": stocks}
    return cached("stocks", 1800, make)


def index_item(item, label):
    """證交所的一筆指數資料 → 網頁要用的格式。"""
    price, yesterday = to_number(item.get("z")), to_number(item.get("y"))
    if price is None:
        price = yesterday  # 開盤前還沒有今天的數字，先顯示昨收
    change = percent = None
    if price is not None and yesterday:
        change = price - yesterday
        percent = change / yesterday * 100
    return {"code": (item.get("c") or "").upper(), "name": label, "price": price,
            "change": change, "percent": percent, "date": item.get("d"), "time": item.get("t")}


def fetch_futures(market_type):
    """台指期報價（期交所）。market_type "0" = 日盤，"1" = 夜盤。回傳依到期月份排好的合約清單。
    期交所偶爾會擋下連續的查詢：失敗時等一下重試一次，還是失敗就沿用上一次的資料（由 cached 處理）。"""
    def make():
        try:
            return download_futures(market_type)
        except Exception:
            time.sleep(1)
            return download_futures(market_type)
    return cached(f"futures:{market_type}", 10, make)


def download_futures(market_type):
    body = {"MarketType": market_type, "SymbolType": "F", "KindID": "1", "CID": "TXF", "ExpireMonth": "",
            "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A"}
    request = urllib.request.Request(TAIFEX_URL, data=json.dumps(body).encode("utf-8"),
                                     headers={**HEADERS, "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as response:
        raw = json.loads(response.read().decode("utf-8"))
    contracts = []
    for row in raw["RtData"]["QuoteList"]:
        symbol = row.get("SymbolID", "")
        month = re.search(r"(\d{2})\d$", row.get("DispCName", ""))  # "臺指期017" → 01 月
        if not month or "/" in symbol:
            continue  # 沒有月份的是現貨指數本身、有 "/" 的是價差單，都不是我們要的合約
        time_text = str(row.get("CTime") or "").zfill(6)
        contracts.append({
            "month": int(month.group(1)),
            "price": to_number(row.get("CLastPrice")),
            "change": to_number(row.get("CDiff")),
            "percent": to_number(row.get("CDiffRate")),
            "high": to_number(row.get("CHighPrice")),
            "low": to_number(row.get("CLowPrice")),
            "volume": to_number(row.get("CTotalVolume")),
            "date": row.get("CDate"),
            "time": f"{time_text[:2]}:{time_text[2:4]}:{time_text[4:]}",
        })
    return contracts


def fetch_market():
    """大盤指數 + 類股指數 + 台指期（日盤近月、次月，夜盤近月）。任何一邊抓不到，其他照樣回傳。"""
    def make():
        result = {"indices": [], "sectors": [], "futures": [], "night": None, "errors": []}
        try:
            channels = INDEX_CHANNELS + SECTOR_CHANNELS
            raw = json.loads(download(TWSE_URL + "|".join(c for c, _ in channels)))
            by_channel = {f"{i.get('ex')}_{i.get('ch')}": i for i in raw.get("msgArray", [])}
            for key, target in ((INDEX_CHANNELS, "indices"), (SECTOR_CHANNELS, "sectors")):
                result[target] = [index_item(by_channel[c], label) for c, label in key if c in by_channel]
        except Exception as error:
            result["errors"].append(f"指數：{error}")
        try:
            result["futures"] = fetch_futures("0")[:2]
        except Exception as error:
            result["errors"].append(f"台指期：{error}")
        try:
            night = fetch_futures("1")
            result["night"] = night[0] if night else None
        except Exception:
            pass  # 夜盤休市（例如週末）時期交所會回錯誤，不算失敗
        return result
    return cached("market", 10, make)


def make_stock(code, name, market, close, change, shares):
    percent = None
    if close is not None and change is not None and close - change > 0:
        percent = round(change / (close - change) * 100, 2)  # 漲跌幅 = 漲跌 ÷ 昨收
    return {
        "code": (code or "").strip(), "name": (name or "").strip(), "market": market,
        "close": close, "change": change, "percent": percent,
        "volume": round(shares / 1000) if shares else 0,  # 股 → 張
    }


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(FOLDER), **kwargs)

    def log_message(self, *args):
        pass  # 不要每個要求都印一行紀錄，畫面比較乾淨

    def password_ok(self):
        """檢查密碼。瀏覽器會跳出登入框，帳號隨便填、密碼要對。沒設密碼（自己電腦）就直接通過。"""
        if not PASSWORD:
            return True
        header = self.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                _, _, given = base64.b64decode(header[6:]).decode("utf-8").partition(":")
                # compare_digest：比對時間固定，別人無法靠「比對花多久」一個字一個字猜密碼
                if hmac.compare_digest(given.encode("utf-8"), PASSWORD.encode("utf-8")):
                    return True
            except Exception:
                pass
        body = "需要密碼才能使用".encode("utf-8")
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="stock", charset="UTF-8"')  # 讓瀏覽器跳出登入框
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    def do_HEAD(self):
        if self.password_ok():
            super().do_HEAD()

    def do_GET(self):
        if not self.password_ok():
            return
        url = urlparse(self.path)
        params = {k: v[0] for k, v in parse_qs(url.query).items()}
        code = params.get("code", "").upper()
        # 只接受像 2330、00878、6488 這種代號，避免奇怪的輸入
        valid = lambda c: re.fullmatch(r"[0-9A-Z]{4,6}", c) is not None or c in INDEX_CODES
        code_ok = valid(code)

        if url.path == "/":
            self.path = "/stock.html"  # 打開首頁時直接顯示股票網頁
            return super().do_GET()
        if url.path == "/api/quote":
            codes = [c for c in params.get("codes", "").upper().split(",") if valid(c)]
            return self.send_api(lambda: {"quotes": fetch_quotes(codes) if codes else []})
        if url.path == "/api/intraday" and code_ok:
            return self.send_api(lambda: fetch_intraday(code, params.get("market", "")))
        if url.path == "/api/kline" and code_ok and params.get("period") in KLINE_PERIODS:
            return self.send_api(lambda: fetch_kline(code, params.get("market", ""), params["period"]))
        if url.path == "/api/news" and code_ok:
            name = params.get("name", "")[:20] or code
            return self.send_api(lambda: {"news": fetch_news(code, name)})
        if url.path == "/api/announce" and code_ok:
            return self.send_api(lambda: {"items": fetch_announcements(code)})
        if url.path == "/api/stocks":
            return self.send_api(fetch_all_stocks)
        if url.path == "/api/market":
            return self.send_api(fetch_market)
        if url.path == "/api/version":
            return self.send_json({"version": CODE_VERSION}, 200)
        if url.path.startswith("/api/"):
            return self.send_json({"error": "參數不正確"}, 400)
        return super().do_GET()

    def do_POST(self):
        if not self.password_ok():
            return
        # 啟動器發現伺服器是舊版時，會用這個請它關掉（只在自己電腦有效，雲端版不提供）
        if urlparse(self.path).path == "/api/shutdown" and not IN_CLOUD:
            self.send_json({"ok": True}, 200)
            threading.Thread(target=self.server.shutdown).start()  # 回應送出後再關，不能在這裡直接關
            return
        self.send_json({"error": "參數不正確"}, 400)

    def send_api(self, make_result):
        try:
            self.send_json(make_result(), 200)
        except Exception as error:
            self.send_json({"error": f"抓取資料失敗：{error}"}, 502)

    def send_json(self, result, status):
        body = json.dumps(result, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    if IN_CLOUD and not PASSWORD:
        # 雲端網址是公開的，沒有密碼就拒絕啟動，避免任何人都能用
        print("錯誤：在雲端執行時一定要設定 STOCK_PASSWORD（網站密碼）")
        sys.exit(1)
    print(f"股票網頁已啟動：請用瀏覽器打開 http://localhost:{PORT}", flush=True)
    print("要關閉時，在這個視窗按 Ctrl + C", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
