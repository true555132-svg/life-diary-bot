"""AI 辦公室：老闆用 LINE 派工、看進度。

這裡只是信箱和畫面。收到的指令排進 hq_commands，家裡主機的 collab/worker.py 來拿；狀態由家裡主機送上來，存在 hq_state。
只認老闆本人的一對一對話（老闆是誰由家裡主機帶管理金鑰告知）；其他人打一樣的字，照舊當成筆記。
"""
import hashlib, hmac, json, os, re, time
from datetime import datetime, timedelta, timezone

from flask import Blueprint, abort, jsonify, request

import db

bp = Blueprint("hq", __name__)
SECRET = os.getenv("LINE_CHANNEL_SECRET", "")
ADMIN_KEY = os.getenv("ADMIN_KEY", "changeme")
BASE_URL = os.getenv("RENDER_EXTERNAL_URL", "https://life-diary-bot.onrender.com")
LINK_DAYS = 30
OFFLINE = 300  # 秒；家裡主機超過這麼久沒回報就當作沒開
TASK = re.compile(r"^\s*(?:派工|派|交辦)(?:\s*[：:]|\s+)\s*(.+)$", re.DOTALL)
FIX = re.compile(r"^\s*改\s*[：:]\s*(.+)$", re.DOTALL)
NUMBER = re.compile(r"^(取消|重做)\s*#?\s*(\d{1,5})$")
HELP = "要交代事情，打「派：」加上內容，例如：\n派：整理朗德這週還沒決定的事\n\n看進度打「進度」，要你決定的打「待決」。"


def init():
    db._query("CREATE TABLE IF NOT EXISTS hq_commands (id SERIAL PRIMARY KEY, event_id TEXT UNIQUE, user_id TEXT NOT NULL, kind TEXT NOT NULL, "
              "body TEXT NOT NULL, created DOUBLE PRECISION NOT NULL, status TEXT NOT NULL DEFAULT 'pending'); "
              "CREATE TABLE IF NOT EXISTS hq_state (k TEXT PRIMARY KEY, v TEXT NOT NULL, at DOUBLE PRECISION NOT NULL); SELECT 1", (), write=True)


# ── 存取 ──
def put(k: str, v) -> None:
    db._query("INSERT INTO hq_state (k,v,at) VALUES (%s,%s,%s) ON CONFLICT (k) DO UPDATE SET v=excluded.v, at=excluded.at RETURNING k",
              (k, json.dumps(v, ensure_ascii=False), time.time()), write=True)


def get(k: str):
    rows = db._query("SELECT v, at FROM hq_state WHERE k=%s", (k,))
    return (json.loads(rows[0][0]), rows[0][1]) if rows else (None, 0)


def queue(event, kind: str, body: str) -> None:
    db._query("INSERT INTO hq_commands (event_id,user_id,kind,body,created) VALUES (%s,%s,%s,%s,%s) ON CONFLICT (event_id) DO NOTHING RETURNING id",
              (event.webhook_event_id, event.source.user_id, kind, body[:2000], time.time()), write=True)


def queue_web(kind: str, body: str) -> None:
    """綁定過的手機網頁送來的指令；身分由 fleet.device 驗過。同一題重按只收一次。"""
    db._query("INSERT INTO hq_commands (event_id,user_id,kind,body,created) VALUES (%s,%s,%s,%s,%s) ON CONFLICT (event_id) DO NOTHING RETURNING id",
              ("web:" + body, (get("state")[0] or {}).get("owner", ""), kind, body[:2000], time.time()), write=True)


# ── LINE ──
def is_boss(event, state) -> bool:
    uid = getattr(event.source, "user_id", None) or ""
    return bool(state and state.get("owner") and event.source.type == "user" and hmac.compare_digest(uid.encode(), state["owner"].encode()))


def clock(at: float) -> str:
    return datetime.fromtimestamp(at, timezone(timedelta(hours=8))).strftime("%m/%d %H:%M")


def offline(at: float) -> str:
    return f"\n（家裡電腦沒有回應，最後一次是 {clock(at)}。開機後會接著做。）" if time.time() - at > OFFLINE else ""


def answered(at: float) -> set:
    """剛在 LINE 答過、家裡主機還沒來得及更新狀態的題目（只看比目前狀態新的回答）。"""
    rows = db._query("SELECT body FROM hq_commands WHERE kind='post' AND (created>%s OR status='pending')", (at - 15,))
    return {r[0].split(":")[1] for r in rows if r[0].count(":") >= 1}


def pending(state, at) -> tuple:
    """回傳 (文字, 按鈕)。"""
    skip = answered(at)
    asks, boss = ([x for x in state.get(k, []) if x["id"] not in skip] for k in ("ask", "boss"))
    if not asks and not boss:
        return "目前沒有要你決定的事。" + offline(at), []
    lines, buttons, n = [], [], 0
    for x in asks:
        n += 1
        lines += [f"{n}. {x['project']}｜{x['title']}", x["why"]] + ([f"建議：{x['advise']}"] if x["advise"] else []) + [""]
        buttons += [(f"{n} {o}", f"hq:ans:{x['id']}:{i}") for i, o in enumerate(x["options"])]
    for x in boss:
        n += 1
        lines += [f"{n}. AI 做好的 #{x['no']} {x['title']}", x["head"], ""]
        buttons += [(f"{n} {a}", d) for a, d in x["buttons"]]
    return "\n".join(x for x in lines if x is not None).strip() + offline(at), buttons


CLARIFY_MIN = 30  # 分鐘；AI 反問後，這段時間內老闆的下一句話當作回答


def followup(event, msg: str, reply) -> bool:
    """派工被 AI 反問後，老闆直接回的話（不用再打「派：」）接回那件；回 True 表示已處理、不存成筆記。"""
    c, at = get("clarify")
    if not c or time.time() - at > CLARIFY_MIN * 60 or not is_boss(event, get("state")[0]):
        return False
    db._query("DELETE FROM hq_state WHERE k='clarify' RETURNING k", (), write=True)
    queue(event, "task", f"{c['body']}\n\n（你先前問老闆：{c['question']}）\n老闆回答：{msg}"[:2000])
    reply(event.reply_token, f"收到，當作回答上一件：「{c['body'][:30]}」，接著處理，做好會回報。", [("看進度", "hq:status")])
    return True


def text(event, msg: str, reply) -> bool:
    """是派工相關的指令就處理並回 True；不是就回 False，照舊存成筆記。"""
    word, m = msg.strip(), None
    exact = {"進度": "status", "辦公室": "status", "待決": "ask", "要決定": "ask", "暫停派工": "pause", "繼續派工": "resume", "綁定手機": "pair", "解除手機": "unpair", "派": "help", "派工": "help", "派：": "help", "派:": "help"}.get(word)
    if not exact:
        m = next(((k, r.match(word)) for k, r in (("task", TASK), ("fix", FIX), ("no", NUMBER)) if r.match(word)), None)
        if not m:
            return False
    state, at = get("state")
    if not is_boss(event, state):
        return False
    say, late = lambda t, b=(): reply(event.reply_token, t, list(b) or [("看進度", "hq:status"), ("待決", "hq:ask")]), offline(at)
    if exact == "help":
        say(HELP)
    elif exact in ("pair", "unpair"):
        import fleet
        say(fleet.pair_text() if exact == "pair" else (fleet.unpair() or "所有手機都已解除綁定。"))
    elif exact == "status":
        say(status(state, at))
    elif exact == "ask":
        say(*pending(state, at))
    elif exact:
        queue(event, exact, word)
        say(("好，先停手，進行中的也會暫停。要恢復打「繼續派工」。" if exact == "pause" else "好，繼續做。") + late)
    elif m[0] == "task":
        db._query("DELETE FROM hq_state WHERE k='clarify' RETURNING k", (), write=True)  # 新交代一件，舊的反問就不接了
        queue(event, "task", m[1].group(1).strip())
        say("收到，交給家裡的電腦了。做好會回報；看不懂或做不到也會跟你說。" + late)
    elif m[0] == "fix":
        queue(event, "fix", m[1].group(1).strip())
        say("收到，照你說的改，改好再給你看。" + late)
    else:
        act, no = m[1].groups()
        queue(event, "cancel" if act == "取消" else "redo", no)
        say(f"好，#{no} {'取消' if act == '取消' else '重新做'}。" + late)
    return True


def postback(event, data: str, reply) -> bool:
    if not data.startswith("hq:"):
        return False
    state, at = get("state")
    if not is_boss(event, state):
        return True
    act, _, arg = data[3:].partition(":")
    say = lambda t, b=(): reply(event.reply_token, t, list(b) or [("看進度", "hq:status"), ("待決", "hq:ask")])
    if act == "status":
        say(status(state, at))
    elif act == "ask":
        say(*pending(state, at))
    elif act in ("approve", "return", "ans"):
        if act != "return" and arg.split(":")[0] in answered(at):
            say("這件你剛剛已經回答過了。")
            return True
        queue(event, "post", f"{act}:{arg}")
        if act == "return":
            say("要怎麼改？打「改：」加上你的意見，例如：\n改：數字用 12 月的，再短一點")
        else:
            rest, buttons = pending(state, at)
            say(("好，已採用。" if act == "approve" else "記下了。") + "\n\n" + rest, buttons)
    return True


def status(state, at) -> str:
    import fleet
    return f"{fleet.summary() or state['text']}\n\n{clock(at)} 更新{offline(at)}\n辦公室畫面：\n{link()}\n操作台（要先打「綁定手機」）：\n{BASE_URL}/desk"


# ── 簽章連結 ──
def sign(exp: int) -> str:
    return hmac.new(SECRET.encode(), f"office|{exp}".encode(), hashlib.sha256).hexdigest()[:32]


def link() -> str:
    exp = (int(time.time()) // 86400 + LINK_DAYS) * 86400  # 同一天拿到的連結都一樣，方便加到主畫面
    return f"{BASE_URL}/office?exp={exp}&sig={sign(exp)}"


def viewer():
    exp, sig = request.args.get("exp", ""), request.args.get("sig", "")
    return bool(SECRET and exp.isdigit() and len(exp) < 12 and int(exp) > time.time() and hmac.compare_digest(sig.encode(), sign(int(exp)).encode()))


def worker():
    k = request.headers.get("X-Admin-Key", "")
    if ADMIN_KEY == "changeme" or not hmac.compare_digest(k.encode(), ADMIN_KEY.encode()):
        abort(403)


# ── 家裡主機用 ──
@bp.route("/hq/sync", methods=["POST"])
def sync():
    worker()
    body = request.get_json(force=True) or {}
    if body.get("state"):
        put("state", body["state"])
    for i in body.get("done", [])[:50]:
        db._query("UPDATE hq_commands SET status='done' WHERE id=%s RETURNING id", (int(i),), write=True)
    rows = db._query("SELECT id, user_id, kind, body FROM hq_commands WHERE status='pending' ORDER BY id LIMIT 20", ())
    return jsonify(commands=[dict(id=r[0], user_id=r[1], kind=r[2], body=r[3]) for r in rows], office=link())


@bp.route("/hq/doc", methods=["POST"])
def doc_in():
    worker()
    body = request.get_json(force=True) or {}
    i = str(body.get("id", ""))
    if not re.fullmatch(r"T[\w-]{5,30}", i):
        abort(400)
    put("doc:" + i, str(body.get("body", ""))[:60000])
    db._query("DELETE FROM hq_state WHERE k LIKE 'doc:%%' AND at<%s RETURNING k", (time.time() - 60 * 86400,), write=True)
    return jsonify(url=f"{link()}#{i}")


# ── 手機頁面 ──
@bp.after_request
def guard(r):
    r.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex", "X-Frame-Options": "DENY"})
    if r.mimetype == "text/html":
        r.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; font-src data:; connect-src 'self'; base-uri 'none'; form-action 'none'"
    return r


@bp.route("/office")
def office():
    if not viewer():
        return "連結過期了，回 LINE 打「進度」拿新的。", 403
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "office.html"), encoding="utf-8") as f:
        return f.read()


@bp.route("/office/data")
def data():
    if not viewer():
        abort(403)
    state, at = get("state")
    state = state or {}
    keep = {k: state.get(k) for k in ("counts", "staff", "tasks", "usage", "line")}  # 老闆的 LINE 編號和批准代碼不送到網頁
    keep["ask"] = [dict(project=x["project"], title=x["title"], advise=x["advise"]) for x in state.get("ask", [])]
    return jsonify(**keep, at=at, now=time.time(), offline=time.time() - at > OFFLINE)


@bp.route("/office/doc/<i>")
def doc_out(i):
    if not viewer():
        abort(403)
    body, at = get("doc:" + i)
    return jsonify(body=body, at=at) if body else (jsonify(body=None), 404)
