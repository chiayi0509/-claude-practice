# 給 Google Cloud Run 用的「打包說明書」：告訴雲端要準備什麼環境、放哪些檔案、怎麼啟動
# 用 Python 3.13 的精簡版環境（不用額外安裝套件，程式只用到 Python 內建功能）
FROM python:3.13-slim
WORKDIR /app
# 只放網站需要的兩個檔案
COPY stock_server.py stock.html ./
# 讓程式印出來的訊息馬上出現在雲端的紀錄裡
ENV PYTHONUNBUFFERED=1
CMD ["python", "stock_server.py"]
