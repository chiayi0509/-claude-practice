"""
台股報價啟動器（.pyw 檔執行時不會出現黑色終端視窗）

點兩下桌面的「台股報價」捷徑就會執行這支程式：
- 如果股票伺服器已經在跑 → 直接打開瀏覽器
- 如果還沒在跑 → 在背景啟動伺服器，再打開瀏覽器
伺服器會一直在背景執行，直到你關機或重新開機（它很小，幾乎不佔資源）。
"""

import sys
import threading
import urllib.request
import webbrowser
from http.server import ThreadingHTTPServer
from pathlib import Path

# .pyw 沒有終端視窗，程式「印到畫面」的訊息沒地方去會出錯，
# 所以改成寫進同資料夾的 stock_server.log
log_file = open(Path(__file__).parent / "stock_server.log", "a", encoding="utf-8", buffering=1)
sys.stdout = log_file
sys.stderr = log_file

import stock_server  # 同資料夾的 stock_server.py

URL = f"http://localhost:{stock_server.PORT}"


class SingleServer(ThreadingHTTPServer):
    # Windows 預設允許兩個程式同時佔用同一個連接埠，這裡關掉，避免重複開啟
    allow_reuse_address = False


def server_is_running():
    try:
        urllib.request.urlopen(URL, timeout=1)
        return True
    except Exception:
        return False


if server_is_running():
    webbrowser.open(URL)
else:
    server = SingleServer(("127.0.0.1", stock_server.PORT), stock_server.Handler)
    # 伺服器準備好之後 0.5 秒再開瀏覽器
    threading.Timer(0.5, webbrowser.open, args=[URL]).start()
    server.serve_forever()
