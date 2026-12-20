"""
台股即時報價小伺服器

用法：在這個資料夾執行  python stock_server.py
然後用瀏覽器打開      http://localhost:8000

為什麼需要它：證交所的報價資料不允許網頁直接讀取（瀏覽器的 CORS 限制），
所以由這支程式在你的電腦上幫網頁去拿資料，再轉交給網頁。
"""

import json
import re
import urllib.request
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs

PORT = 8000
FOLDER = Path(__file__).parent  # 這支程式所在的資料夾
TWSE_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?json=1&delay=0&ex_ch="


def to_number(text):
    """證交所的數字是文字，例如 "2125.0000"；沒有資料時是 "-"。轉成數字，失敗就回傳 None。"""
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def fetch_quotes(codes):
    """向證交所查詢股價。每個代號同時查上市(tse)和上櫃(otc)，存在的那個才會有資料。"""
    channels = []
    for code in codes:
        channels.append(f"tse_{code}.tw")
        channels.append(f"otc_{code}.tw")
    request = urllib.request.Request(
        TWSE_URL + "|".join(channels),
        headers={"User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        raw = json.loads(response.read().decode("utf-8"))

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
            "code": item.get("c"),
            "name": item.get("n"),
            "market": "上市" if item.get("ex") == "tse" else "上櫃",
            "price": price,
            "yesterday": yesterday,
            "change": change,
            "percent": percent,
            "open": to_number(item.get("o")),
            "high": to_number(item.get("h")),
            "low": to_number(item.get("l")),
            "volume": to_number(item.get("v")),  # 累積成交量(張)
            "date": item.get("d"),
            "time": item.get("t"),
        })
    return quotes


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(FOLDER), **kwargs)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/":
            # 打開首頁時直接顯示股票網頁
            self.path = "/stock.html"
            return super().do_GET()
        if url.path == "/api/quote":
            return self.send_quotes(url)
        return super().do_GET()

    def send_quotes(self, url):
        text = parse_qs(url.query).get("codes", [""])[0]
        # 只接受像 2330、00878、6488 這種代號，避免奇怪的輸入
        codes = [c for c in text.upper().split(",") if re.fullmatch(r"[0-9A-Z]{4,6}", c)]
        try:
            result = {"quotes": fetch_quotes(codes) if codes else []}
            status = 200
        except Exception as error:
            result = {"error": f"抓取資料失敗：{error}"}
            status = 502
        body = json.dumps(result, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    print(f"股票網頁已啟動：請用瀏覽器打開 http://localhost:{PORT}")
    print("要關閉時，在這個視窗按 Ctrl + C")
    HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
