"""
台股報價啟動器（.pyw 檔執行時不會出現黑色終端視窗）

點兩下桌面的「台股報價」捷徑就會執行這支程式：
- 如果股票伺服器已經在跑，而且是最新版 → 直接打開瀏覽器
- 如果在跑的是舊版（stock_server.py 之後有修改過）→ 先把舊的關掉，再啟動新的
- 如果還沒在跑 → 在背景啟動伺服器，再打開瀏覽器
伺服器會一直在背景執行，直到你關機或重新開機（它很小，幾乎不佔資源）。
"""

import json
import sys
import threading
import time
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


def running_version():
    """問在跑的伺服器是哪一版；太舊的伺服器沒有這個功能，回傳 None。"""
    try:
        with urllib.request.urlopen(URL + "/api/version", timeout=2) as response:
            return json.loads(response.read().decode("utf-8")).get("version")
    except Exception:
        return None


def stop_old_server():
    """請舊的伺服器自己關掉，最多等 5 秒。關掉了回傳 True。"""
    try:
        request = urllib.request.Request(URL + "/api/shutdown", data=b"", method="POST")
        urllib.request.urlopen(request, timeout=2)
    except Exception:
        pass
    for _ in range(25):
        if not server_is_running():
            return True
        time.sleep(0.2)
    return False


if server_is_running() and running_version() != stock_server.CODE_VERSION:
    print("在跑的伺服器是舊版，重新啟動")
    if not stop_old_server():
        print("舊版伺服器關不掉（可能是很舊的版本），請重新開機後再試")

if server_is_running():
    webbrowser.open(URL)
else:
    server = SingleServer(("127.0.0.1", stock_server.PORT), stock_server.Handler)
    # 伺服器準備好之後 0.5 秒再開瀏覽器
    threading.Timer(0.5, webbrowser.open, args=[URL]).start()
    server.serve_forever()
