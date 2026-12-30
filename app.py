"""
靈感紀錄 LINE Bot
- 文字/連結/圖片/影片都存進 Postgres (diary_entries)
- 聊天：老闆打「聊：」即時對話（同一佇列 kind=chat，帶最近幾輪）；被派工反問後下一句直接接回（hq.followup）
- 問答：開頭打「問：」先排進 ask_queue，家裡主機 home_worker.py 用訂閱額度回答後經 /ask/answer 推播（不存成筆記）
- 派工：老闆打「派：」「進度」「待決」等，見 hq.py；由家裡主機執行，畫面在 /office
- 被動分析：整則訊息是指令（例如「復盤」「整理今天」「分析這週」）才回覆 AI 復盤
- 不主動推送（以下排程函式保留未啟用）：APScheduler 每天/每週定時 push 摘要給所有曾互動過的使用者
"""
import os, re, time, threading, json, hashlib, hmac
from urllib.parse import quote
from flask import Flask, request, abort, jsonify, render_template_string

from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import Configuration, ApiClient, MessagingApi, ReplyMessageRequest, PushMessageRequest, TextMessage, QuickReply, QuickReplyItem, PostbackAction
from linebot.v3.webhooks import MessageEvent, TextMessageContent, ImageMessageContent, VideoMessageContent, PostbackEvent

import db
import analyzer
import home_ai
import links
import hq
import fleet
from datetime import datetime, timedelta, timezone

app = Flask(__name__)

LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET", "")
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_SERVICE_KEY = os.getenv("SUPABASE_SERVICE_KEY", "")
SUPABASE_BUCKET = os.getenv("SUPABASE_BUCKET", "diary-images")
ADMIN_KEY = os.getenv("ADMIN_KEY", "changeme")
TZ_OFFSET_HOURS = 8  # Asia/Taipei

configuration = Configuration(access_token=LINE_CHANNEL_ACCESS_TOKEN)
handler = WebhookHandler(LINE_CHANNEL_SECRET)

db.init_db()
hq.init()
app.register_blueprint(hq.bp)
fleet.init()
app.register_blueprint(fleet.bp)
app.register_blueprint(home_ai.make_blueprint(lambda: _worker_ok()))   # 分類、復盤交給家裡主機用帳號額度跑

# 整則訊息是指令才分析；平常聊天提到「建議」「整理」一律照常記錄
_WHEN = r"(今天|今日|本日|這週|本週|這周|本周|七天|一週|一周|上週|上周|這個月|本月|三十天|30天)"
ANALYZE_COMMAND = re.compile(
    rf"^(幫我)?{_WHEN}?(的)?(幫我)?(分析|總結|建議|整理|回顧|復盤|覆盤|富盤|看看|看一下)(一下)?(的)?{_WHEN}?[。！!？?~～ ]*$")
# 「聊：xxx」＝即時對話，家裡主機用訂閱額度回，記得前幾句；只開給老闆
CHAT_COMMAND = re.compile(r"^\s*聊(?:\s*[：:]|\s+|$)\s*(.*)$", re.DOTALL)
# 「問：xxx」＝問答，只根據收集過的紀錄回答，不存成筆記
ASK_COMMAND = re.compile(r"^\s*問(?:\s*[：:]|\s+|$)\s*(.*)$", re.DOTALL)  # 問：xxx／問 xxx／單打「問」
PERIOD_KEYWORDS = [
    (["今天", "今日", "本日"], 1, "今天"),
    (["這週", "本週", "這周", "本周", "七天", "一週", "一周"], 7, "這週"),
    (["上週", "上周"], 14, "最近兩週"),  # 簡化：抓兩週讓 AI 自己抓上週
    (["這個月", "本月", "三十天", "30天"], 30, "這個月"),
]
DEFAULT_PERIOD_DAYS = 7
DEFAULT_PERIOD_LABEL = "最近七天"

# 關鍵字提醒：在 since_days 天內出現次數達到 threshold 時，提醒一次
KEYWORD_ALERTS = {
    "頭痛": {"threshold": 3, "since_days": 14},
    "失眠": {"threshold": 3, "since_days": 14},
    "壓力": {"threshold": 3, "since_days": 14},
    "焦慮": {"threshold": 3, "since_days": 14},
}


def upload_image_to_supabase(filename: str, data: bytes, content_type: str = "image/jpeg") -> str:
    if not SUPABASE_SERVICE_KEY:
        return ""
    import urllib.request
    try:
        url = f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{filename}"
        req = urllib.request.Request(url, data=data, method="POST", headers={
            "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
            "Content-Type": content_type,
            "x-upsert": "true",
        })
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
        return f"{SUPABASE_URL}/storage/v1/object/public/{SUPABASE_BUCKET}/{filename}"
    except Exception as e:
        print(f"[Supabase Upload Error] {e}")
        return ""


def now_str():
    return time.strftime("%Y/%m/%d %H:%M:%S", time.gmtime(time.time() + TZ_OFFSET_HOURS * 3600))


def detect_period(text: str):
    for keywords, days, label in PERIOD_KEYWORDS:
        if any(k in text for k in keywords):
            return days, label
    return DEFAULT_PERIOD_DAYS, DEFAULT_PERIOD_LABEL


def is_analyze_command(text: str) -> bool:
    return bool(ANALYZE_COMMAND.match(text.strip()))


def reply_text(reply_token: str, text: str, buttons: list = None):
    """buttons：[(按鈕文字, postback 資料)]，LINE 最多 13 顆、文字 20 字。"""
    quick = QuickReply(items=[QuickReplyItem(action=PostbackAction(label=label[:20], data=data, display_text=label[:20]))
                              for label, data in buttons[:13]]) if buttons else None
    with ApiClient(configuration) as api_client:
        MessagingApi(api_client).reply_message(
            ReplyMessageRequest(reply_token=reply_token, messages=[TextMessage(text=text[:5000], quick_reply=quick)])
        )


LINK_DAYS = 7
BASE_URL = os.getenv("RENDER_EXTERNAL_URL", "https://life-diary-bot.onrender.com")


def _sign(key: str, exp: int) -> str:
    return hmac.new(LINE_CHANNEL_SECRET.encode(), f"my|{key}|{exp}".encode(), hashlib.sha256).hexdigest()[:32]


def my_link(key: str) -> str:
    """只能看這一本、7 天後失效的網頁連結，不需要管理密碼。"""
    exp = int(time.time()) + LINK_DAYS * 86400
    return f"{BASE_URL}/my/{quote(key)}?exp={exp}&sig={_sign(key, exp)}"


MENU_COMMAND = re.compile(r"^(清單|目錄|選單|分類|我的紀錄|看清單)$")


def after_save(reply_token: str, entry_id, category: str, title: str):
    buttons = [("分析這則", f"a:{entry_id}"), ("改分類", f"c:{entry_id}")] if entry_id else []
    reply_text(reply_token, f"已存到【{category}】\n{title}", buttons + [("看清單", "menu")])


def show_menu(reply_token: str, key: str):
    counts = db.count_by_category(key)
    names = [c for c in analyzer.CATEGORIES + ["未分類"] if counts.get(c)]
    if not names:
        reply_text(reply_token, "還沒有任何紀錄。直接傳文字、截圖或連結給我就會存起來。")
        return
    text = "目前紀錄（點分類看內容）\n" + "\n".join(f"{c}：{counts[c]} 則" for c in names)
    text += f"\n\n看全部和圖片（{LINK_DAYS} 天有效，轉傳等於分享內容）：\n{my_link(key)}"
    reply_text(reply_token, text, [(f"{c} {counts[c]}", f"l:{c}") for c in names] + [("今天復盤", "rv:1"), ("本週復盤", "rv:7")])


def show_list(reply_token: str, key: str, category: str):
    rows = db.list_by_category(key, category)
    lines, buttons = [f"【{category}】最近 {len(rows)} 則"], []
    for i, r in enumerate(rows, 1):
        day = time.strftime("%m/%d", time.gmtime(r["created_at"].timestamp() + TZ_OFFSET_HOURS * 3600))
        lines.append(f"{i}. {day} {r['title'] or ' '.join(r['content'].split())[:30]}")
        buttons.append((f"分析 {i}", f"a:{r['id']}"))
    reply_text(reply_token, "\n".join(lines), buttons + [("回分類", "menu")])


@handler.add(PostbackEvent)
def handle_postback(event):
    if hq.postback(event, event.postback.data, reply_text):
        return
    key = get_record_key(event)
    action, _, arg = event.postback.data.partition(":")
    if action == "menu":
        return show_menu(event.reply_token, key)
    if action == "l":
        return show_list(event.reply_token, key, arg)
    if action == "rv" and arg in ("1", "7"):
        entries = enrich_entries(db.get_entries(key, int(arg)))
        return reply_text(event.reply_token, analyzer.analyze(entries, "今天" if arg == "1" else "這週"))
    entry_id, _, category = arg.partition(":")
    entry = db.get_entry(key, int(entry_id)) if entry_id.isdigit() else None
    if not entry:
        return reply_text(event.reply_token, "找不到這則紀錄。")
    if action == "a":
        entry = enrich_entries([entry])[0]
        return reply_text(event.reply_token, analyzer.analyze_one(entry), [("看清單", "menu")])
    if action == "c":
        return reply_text(event.reply_token, f"「{entry['title'] or '這則'}」要改到哪一類？",
                          [(c, f"s:{entry_id}:{c}") for c in analyzer.CATEGORIES])
    if action == "s" and category in analyzer.CATEGORIES:
        db.set_category(key, entry["id"], category)
        return reply_text(event.reply_token, f"已改到【{category}】", [("分析這則", f"a:{entry_id}"), ("看清單", "menu")])


def push_text(user_id: str, text: str):
    with ApiClient(configuration) as api_client:
        MessagingApi(api_client).push_message(
            PushMessageRequest(to=user_id, messages=[TextMessage(text=text)])
        )


def get_record_key(event) -> str:
    """群組/聊天室訊息共用同一本記事本（用 group_id/room_id 當 key），個人訊息用 user_id。"""
    src = event.source
    if src.type == "group":
        return src.group_id
    if src.type == "room":
        return src.room_id
    return src.user_id


def get_sender_name(event) -> str:
    """群組/聊天室裡標註是誰寫的，個人對話則不需要。"""
    src = event.source
    sender_user_id = getattr(src, "user_id", "")
    if not sender_user_id or src.type == "user":
        return ""
    try:
        import urllib.request
        if src.type == "group":
            url = f"https://api.line.me/v2/bot/group/{src.group_id}/member/{sender_user_id}"
        elif src.type == "room":
            url = f"https://api.line.me/v2/bot/room/{src.room_id}/member/{sender_user_id}"
        else:
            return ""
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read()).get("displayName", "")
    except Exception:
        return ""


def enrich_image_entries(entries: list) -> list:
    """分析時才補生成圖片描述/標籤/心情，並快取回資料庫，避免每次上傳照片都花錢。"""
    for e in entries:
        if e["entry_type"] == "image" and e["image_url"] and "[圖片]" in e["content"]:
            caption = analyzer.describe_image(e["image_url"])
            if not caption:
                continue
            prefix = e["content"].split("] ", 1)[0] + "] " if e["content"].startswith("[") else ""
            new_content = f"{prefix}{caption}"
            tags, mood = analyzer.classify_entry(caption)
            db.update_entry_content(e["id"], new_content, tags, mood)
            e["content"], e["tags"], e["mood_score"] = new_content, tags, mood
    return entries


def enrich_entries(entries: list) -> list:
    """復盤前補上圖片重點和網頁摘要，寫回資料庫，下次不用重做。"""
    for e in enrich_image_entries(entries):
        if e["entry_type"] == "text" and "http" in e["content"]:
            content = links.enrich(e["content"])
            if content != e["content"]:
                db.update_entry_content(e["id"], content, e["tags"], e["mood_score"])
                e["content"] = content
    return entries


def check_keyword_alerts(user_id: str, text: str):
    for keyword, cfg in KEYWORD_ALERTS.items():
        if keyword not in text:
            continue
        count = db.count_keyword_occurrences(user_id, keyword, cfg["since_days"])
        if count == cfg["threshold"]:
            push_text(
                user_id,
                f"⚠️ 最近 {cfg['since_days']} 天內你提到「{keyword}」已經 {count} 次了，"
                f"要不要留意一下，或考慮找人聊聊/就醫？",
            )


@app.route("/callback", methods=["POST"])
def callback():
    signature = request.headers.get("X-Line-Signature", "")
    body = request.get_data(as_text=True)
    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)
    except Exception as e:
        print(f"[Webhook Error] {e}")
    return "OK"


@handler.add(MessageEvent, message=TextMessageContent)
def handle_text(event):
    key = get_record_key(event)
    text = event.message.text.strip()

    if hq.text(event, text, reply_text):  # 老闆本人的派工、進度、待決；其他人照舊
        return

    if MENU_COMMAND.match(text):
        show_menu(event.reply_token, key)
        return

    m = ASK_COMMAND.match(text)
    if m:
        question = m.group(1).strip()
        if not question:
            return reply_text(event.reply_token, "「問：」後面接你的問題，例如：問：我上週存的 AI 工具有哪些？")
        db.add_question(key, question)
        return reply_text(event.reply_token, "收到，家裡主機查詢中，約 1 分鐘回覆。（家裡電腦沒開機的話，開機後才會回）")

    m = CHAT_COMMAND.match(text)
    if m and hq.is_boss(event, hq.get("state")[0]):
        said = m.group(1).strip()
        if not said:
            return reply_text(event.reply_token, "「聊：」後面直接打你想講的，例如：聊：濾網業績掉了，你覺得先看哪裡？\n我會記得前面幾句，接著聊也要打「聊」。")
        db.add_question(key, said, kind="chat")
        return reply_text(event.reply_token, "收到，想一下馬上回你（約 10～30 秒）。" + hq.offline(hq.get("state")[1]))

    if is_analyze_command(text):
        days, label = detect_period(text)
        entries = enrich_entries(db.get_entries(key, days))
        summary = analyzer.analyze(entries, label)
        reply_text(event.reply_token, summary)
        return

    if hq.followup(event, text, reply_text):  # 剛被 AI 反問，這句當作回答，接回那件派工
        return

    sender = get_sender_name(event)
    content = f"[{sender}] {text}" if sender else text
    content = links.enrich(content) if "http" in content else content
    category, title, _ = analyzer.organize(text=content)
    entry_id = db.insert_entry(key, "text", content=content, category=category, title=title)
    after_save(event.reply_token, entry_id, category, title)


@handler.add(MessageEvent, message=ImageMessageContent)
def handle_image(event):
    import urllib.request
    key = get_record_key(event)
    msg_id = event.message.id
    image_url = ""
    data = b""
    try:
        dl_url = f"https://api-data.line.me/v2/bot/message/{msg_id}/content"
        req = urllib.request.Request(dl_url, headers={"Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}"})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = r.read()
        filename = f"{int(time.time())}_{msg_id}.jpg"
        image_url = upload_image_to_supabase(filename, data)
    except Exception as e:
        print(f"[Image Download Error] {e}")

    sender = get_sender_name(event)
    prefix = f"[{sender}] " if sender else ""
    category, title, notes = analyzer.organize(image=data) if data else ("其他", "圖片下載失敗", "")
    # 沒讀到重點時保留 [圖片]，復盤前會再試一次
    entry_id = db.insert_entry(key, "image", content=prefix + (notes or "[圖片]"), image_url=image_url,
                               category=category, title=title)
    after_save(event.reply_token, entry_id, category, title)


@handler.add(MessageEvent, message=VideoMessageContent)
def handle_video(event):
    sender = get_sender_name(event)
    entry_id = db.insert_entry(get_record_key(event), "video", content=f"[{sender}] [影片]" if sender else "[影片]",
                               category="其他", title="影片（內容未分析）")
    after_save(event.reply_token, entry_id, "其他", "影片內容不會分析，重點請打字補充")


# ── 主動分析（排程） ──────────────────────────────────────

def run_scheduled_analysis(days: int, label: str, header: str):
    user_ids = db.get_distinct_user_ids()
    for uid in user_ids:
        entries = db.get_entries(uid, days)
        if not entries:
            continue
        entries = enrich_entries(entries)
        summary = analyzer.analyze(entries, label)
        try:
            push_text(uid, f"{header}\n\n{summary}")
        except Exception as e:
            print(f"[Push Error] user={uid} {e}")


def daily_job():
    run_scheduled_analysis(1, "今天", "🌙 今日復盤")


def weekly_job():
    run_scheduled_analysis(7, "這週", "🗒️ 本週復盤")


def start_scheduler():
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from apscheduler.triggers.cron import CronTrigger
        sched = BackgroundScheduler(timezone="Asia/Taipei")
        sched.add_job(daily_job, CronTrigger(hour=21, minute=0))
        sched.add_job(weekly_job, CronTrigger(day_of_week="sun", hour=20, minute=0))
        sched.start()
        print("[Scheduler] started: daily 21:00, weekly Sun 20:00 (Asia/Taipei)")
    except Exception as e:
        print(f"[Scheduler] failed to start: {e}")


# 使用者要求只收集、不主動推送（排程復盤和 /cron 已停用）；要分析時自己問


# ── 自己的紀錄頁（簽章連結） ──────────────────────────

MY_HTML = """<!DOCTYPE html>
<html lang="zh-TW"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<meta name="robots" content="noindex">
<title>我的紀錄</title>
<style>
body{font-family:-apple-system,"Noto Sans TC","Microsoft JhengHei",sans-serif;background:#f5f6f8;margin:0 auto;max-width:720px;padding:16px;color:#1a1a1a}
h1{font-size:20px;margin:0 0 12px}
nav{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px}
nav a{background:#fff;border:1px solid #d5dbe3;border-radius:99px;padding:8px 14px;font-size:14px;color:#1a1a1a;text-decoration:none}
nav a[aria-current]{background:#1b2b4b;border-color:#1b2b4b;color:#fff}
article{background:#fff;border:1px solid #e3e7ed;border-radius:10px;padding:12px 14px;margin-bottom:10px}
small{color:#5f6b82}
h2{font-size:16px;margin:4px 0}
p{margin:0;white-space:pre-wrap;overflow-wrap:anywhere;font-size:14px;line-height:1.6}
img{max-width:100%;border-radius:8px;margin-top:8px}
</style></head><body>
<h1>我的紀錄</h1>
<nav>{% for name, n in tabs %}<a href="{{base}}&cat={{name|urlencode}}" {% if name == cat %}aria-current="page"{% endif %}>{{name}} {{n}}</a>{% endfor %}</nav>
{% for e in entries %}
<article>
  <small>{{e.day}}・{{e.category or "未分類"}}</small>
  {% if e.title %}<h2>{{e.title}}</h2>{% endif %}
  <p>{{e.content}}</p>
  {% if e.image_url %}<img src="{{e.image_url}}" alt="{{e.title}}" loading="lazy">{% endif %}
</article>
{% else %}<p>這一類還沒有紀錄。</p>{% endfor %}
</body></html>"""


@app.route("/my/<key>")
def my_entries(key):
    exp, sig = request.args.get("exp", ""), request.args.get("sig", "")
    if not (LINE_CHANNEL_SECRET and exp.isdigit() and int(exp) > time.time()
            and hmac.compare_digest(sig.encode(), _sign(key, int(exp)).encode())):
        return "連結失效了，回 LINE 打「清單」拿新的。", 403
    entries = list(reversed(db.get_entries(key, 3650)))
    for e in entries:
        e["category"] = e.get("category") or "未分類"
        e["day"] = datetime.fromisoformat(e["created_at"]).astimezone(timezone(timedelta(hours=TZ_OFFSET_HOURS))).strftime("%m/%d %H:%M")
    counts = {}
    for e in entries:
        counts[e["category"]] = counts.get(e["category"], 0) + 1
    tabs = [("全部", len(entries))] + [(c, counts[c]) for c in analyzer.CATEGORIES + ["未分類"] if counts.get(c)]
    cat = request.args.get("cat", "全部")
    shown = [e for e in entries if cat in ("全部", e["category"])][:200]
    return render_template_string(MY_HTML, entries=shown, tabs=tabs, cat=cat,
                                  base=f"/my/{quote(key)}?exp={exp}&sig={sig}")


# ── 簡單檢視頁 ─────────────────────────────────────────────

VIEW_HTML = """<!DOCTYPE html>
<html lang="zh-TW"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>生活紀錄</title>
<style>
body{font-family:-apple-system,sans-serif;background:#f5f6f8;margin:0;padding:16px}
.entry{background:#fff;border-radius:10px;padding:12px 14px;margin-bottom:10px;box-shadow:0 1px 2px rgba(0,0,0,.08)}
.entry-time{font-size:11px;color:#9aa0a6;margin-bottom:4px}
.entry-content{font-size:14px;color:#1a1a1a;white-space:pre-wrap}
.entry img{max-width:240px;border-radius:8px;display:block;margin-top:6px}
.entry-meta{margin-top:4px}
.tag-pill{display:inline-block;background:#e8f4fd;color:#0d6efd;font-size:10px;padding:2px 7px;border-radius:10px;margin-right:4px}
.mood-pill{display:inline-block;background:#fff3cd;color:#856404;font-size:10px;padding:2px 7px;border-radius:10px}
.analyze-bar{margin-bottom:14px;display:flex;gap:6px}
.analyze-btn{background:#0d6efd;color:#fff;text-decoration:none;font-size:12px;padding:6px 12px;border-radius:16px;font-weight:600}
</style></head><body>
<h2>生活紀錄（最近 {{days}} 天）</h2>
<div class="analyze-bar">
  <a class="analyze-btn" href="/analyze/{{user_id}}?key={{admin_key}}&days=7">分析最近七天</a>
  <a class="analyze-btn" href="/analyze/{{user_id}}?key={{admin_key}}&days=30">分析這個月</a>
</div>
{% for e in entries %}
<div class="entry">
  <div class="entry-time">{{e.created_at}} <span class="tag-pill">{{e.category or "未分類"}}</span> {{e.title}}</div>
  <div class="entry-content">{{e.content}}</div>
  {% if e.image_url %}<img src="{{e.image_url}}">{% endif %}
  <div class="entry-meta">
    {% for t in e.tags %}<span class="tag-pill">{{t}}</span>{% endfor %}
    {% if e.mood_score %}<span class="mood-pill">心情 {{e.mood_score}}/5</span>{% endif %}
  </div>
</div>
{% endfor %}
</body></html>"""


@app.route("/view/<user_id>")
def view_entries(user_id):
    if request.args.get("key", "") != ADMIN_KEY:
        abort(403)
    days = int(request.args.get("days", 30))
    entries = db.get_entries(user_id, days)
    entries = list(reversed(entries))
    return render_template_string(VIEW_HTML, entries=entries, days=days, user_id=user_id, admin_key=ADMIN_KEY)


ANALYZE_HTML = """<!DOCTYPE html>
<html lang="zh-TW"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>分析結果</title>
<style>
body{font-family:-apple-system,sans-serif;background:#f5f6f8;margin:0;padding:16px}
.box{background:#fff;border-radius:10px;padding:16px;white-space:pre-wrap;font-size:14px;line-height:1.7;box-shadow:0 1px 2px rgba(0,0,0,.08)}
a{font-size:12px;color:#0d6efd}
</style></head><body>
<h2>{{label}}分析結果</h2>
<p><a href="/view/{{user_id}}?key={{admin_key}}">&larr; 回紀錄列表</a></p>
<div class="box">{{summary}}</div>
</body></html>"""


@app.route("/analyze/<user_id>")
def analyze_view(user_id):
    if request.args.get("key", "") != ADMIN_KEY:
        abort(403)
    days = int(request.args.get("days", 7))
    label = "這個月" if days >= 30 else ("今天" if days <= 1 else "最近七天")
    entries = enrich_entries(db.get_entries(user_id, days))
    summary = analyzer.analyze(entries, label)
    return render_template_string(ANALYZE_HTML, summary=summary, label=label, user_id=user_id, admin_key=ADMIN_KEY)


ADMIN_HTML = """<!DOCTYPE html>
<html lang="zh-TW"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>生活紀錄 - 總覽</title>
<style>
body{font-family:-apple-system,sans-serif;background:#f5f6f8;margin:0;padding:16px}
.row{background:#fff;border-radius:10px;padding:12px 14px;margin-bottom:10px;box-shadow:0 1px 2px rgba(0,0,0,.08);display:flex;justify-content:space-between;align-items:center}
.row a{color:#0d6efd;text-decoration:none;font-weight:600}
.row .meta{font-size:12px;color:#9aa0a6}
.key{font-size:11px;color:#888;word-break:break-all;margin-top:2px}
</style></head><body>
<h2>生活紀錄總覽（{{rows|length}} 本記事本）</h2>
{% for row in rows %}
<div class="row">
  <div>
    <a href="/view/{{row.key}}?key={{admin_key}}">{{row.count}} 筆紀錄</a>
    <div class="key">{{row.key}}</div>
  </div>
  <div class="meta">最新：{{row.last_at}}</div>
</div>
{% endfor %}
</body></html>"""


@app.route("/admin")
def admin_overview():
    if request.args.get("key", "") != ADMIN_KEY:
        abort(403)
    rows = db.get_key_summary()
    return render_template_string(ADMIN_HTML, rows=rows, admin_key=ADMIN_KEY)


def _worker_ok() -> bool:
    k = request.headers.get("X-Admin-Key", "")
    return ADMIN_KEY != "changeme" and hmac.compare_digest(k, ADMIN_KEY)


@app.route("/ask/pending")
def ask_pending():
    if not _worker_ok():
        abort(403)
    qs = db.pending_questions()
    for q in qs:
        if q["kind"] == "chat":
            q["history"] = db.chat_history(q["user_id"], q["id"])
            q["entries"] = db.get_entries(q["user_id"], 14)
        else:
            q["entries"] = db.get_entries(q["user_id"], 365)
    return jsonify(qs)


@app.route("/ask/answer", methods=["POST"])
def ask_answer():
    if not _worker_ok():
        abort(403)
    data = request.get_json(force=True) or {}
    text = str(data.get("answer", ""))[:4800] or "這題沒有產生回答，請換個問法再問一次。"
    user_id = db.finish_question(int(data.get("id", 0)), text)
    if user_id:
        push_text(user_id, text)
    return jsonify({"ok": bool(user_id)})


@app.route("/")
def index():
    return "Life Diary Bot is running. v6"


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5001)))
