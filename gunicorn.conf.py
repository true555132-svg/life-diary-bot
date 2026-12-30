# Render 的啟動指令是 gunicorn app:app（不看 Procfile），gunicorn 會自動讀這個檔。
# 一定要單一 worker＋多執行緒：等 AI 的時候，家裡主機要連得進來交回結果（排隊放在記憶體）。
workers = 1
threads = 8
timeout = 120
