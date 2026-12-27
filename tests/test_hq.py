"""派工信箱與辦公室頁。資料庫換成本機 SQLite，LINE 簽章、路由、頁面都是真的。執行：python -m pytest tests"""
import base64, hashlib, hmac, itertools, json, os, sqlite3, sys, time

import pytest

os.environ.update(LINE_CHANNEL_SECRET="s3cret", LINE_CHANNEL_ACCESS_TOKEN="t", ADMIN_KEY="adm", DATABASE_URL="")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as bot, db, hq  # noqa: E402

BOSS, N = "U" + "a" * 32, itertools.count(1)


def sqlite_query(path):
    def q(sql, args=(), write=False):
        c = sqlite3.connect(path, timeout=10)
        try:
            if ";" in sql:
                c.executescript(sql.replace("SERIAL PRIMARY KEY", "INTEGER PRIMARY KEY"))
                return []
            rows = c.execute(sql.replace("%s", "?").replace("%%", "%"), args).fetchall()
            c.commit()
            return rows
        finally:
            c.close()
    return q


STATE = dict(owner=BOSS, line="@bot", text="等你決定 2 件", counts=dict(ask=2, do=16, going=0, wait=0, done=0), staff=[], tasks=[], usage={},
             ask=[dict(id="S-1", project="朗德", title="補貨可以叫嗎？", why="w", advise="先叫", options=["可以", "先不要"])],
             boss=[dict(no=1, id="T1-1", title="對帳", head="h", buttons=[["採用", "hq:approve:T1-1:abc"], ["退回修改", "hq:return:T1-1"]])])


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_query", sqlite_query(str(tmp_path / "t.db")))
    hq.init()
    said = []
    monkeypatch.setattr(bot, "reply_text", lambda token, text, buttons=None: said.append((text, buttons or [])))
    monkeypatch.setattr(bot.analyzer, "organize", lambda **k: ("其他", "標題", ""))
    w = bot.app.test_client()
    w.said = said
    return w


def sync(w, **body):
    return w.post("/hq/sync", json=body, headers={"X-Admin-Key": "adm"}).get_json()


def line(w, text=None, data=None, user=BOSS, kind="user", eid=None):
    src = {"type": kind, "userId": user, **({"groupId": "C" + "b" * 32} if kind == "group" else {})}
    e = {"source": src, "timestamp": 1, "mode": "active", "webhookEventId": eid or f"E{next(N)}", "deliveryContext": {"isRedelivery": False}, "replyToken": "r"}
    e |= {"type": "message", "message": {"type": "text", "id": "1", "text": text, "quoteToken": "q"}} if text else {"type": "postback", "postback": {"data": data}}
    b = json.dumps({"destination": "x", "events": [e]}).encode()
    sig = base64.b64encode(hmac.new(b"s3cret", b, hashlib.sha256).digest()).decode()
    assert w.post("/callback", data=b, headers={"X-Line-Signature": sig}).status_code == 200


def test_boss_command_reaches_home_once(web):
    sync(web, state=STATE)
    line(web, "派：整理朗德\n待決的事", eid="same")
    line(web, "派：整理朗德\n待決的事", eid="same")
    got = sync(web)["commands"]
    assert [(c["kind"], c["body"], c["user_id"]) for c in got] == [("task", "整理朗德\n待決的事", BOSS)]
    assert "收到" in web.said[0][0]
    assert sync(web, done=[got[0]["id"]])["commands"] == []


@pytest.mark.parametrize("who", [dict(user="U" + "c" * 32), dict(kind="group")])
def test_only_boss_in_private_chat(web, who):
    sync(web, state=STATE)
    line(web, "派：刪掉全部", **who)
    line(web, data="hq:approve:T1-1:abc", **who)
    assert sync(web)["commands"] == [] and "已存到" in web.said[0][0]


def test_normal_notes_still_saved(web):
    sync(web, state=STATE)
    for t in ("派對要準備飲料", "改天去看展", "進度落後了要追", "取消訂閱那個 App", "今天看到一盞燈"):
        line(web, t)
    assert sync(web)["commands"] == [] and all("已存到" in t for t, _ in web.said) and len(web.said) == 5


def test_every_word(web):
    sync(web, state=STATE)
    for t in ("改：短一點", "取消 3", "重做 #4", "暫停派工", "繼續派工"):
        line(web, t)
    assert [(c["kind"], c["body"]) for c in sync(web)["commands"]] == [("fix", "短一點"), ("cancel", "3"), ("redo", "4"), ("pause", "暫停派工"), ("resume", "繼續派工")]
    line(web, "派")
    assert "例如" in web.said[-1][0]


def test_decide_on_phone(web):
    sync(web, state=STATE)
    line(web, "待決")
    text, buttons = web.said[-1]
    assert "1. 朗德｜補貨可以叫嗎？" in text and buttons == [("1 可以", "hq:ans:S-1:0"), ("1 先不要", "hq:ans:S-1:1"), ("2 採用", "hq:approve:T1-1:abc"), ("2 退回修改", "hq:return:T1-1")]
    line(web, data="hq:ans:S-1:0")
    assert "補貨" not in web.said[-1][0] and "對帳" in web.said[-1][0]
    line(web, data="hq:ans:S-1:1")
    assert "已經回答過" in web.said[-1][0]
    line(web, data="hq:return:T1-1")
    assert [c["body"] for c in sync(web)["commands"]] == ["ans:S-1:0", "return:T1-1"]


def test_offline_is_said(web, monkeypatch):
    sync(web, state=STATE)
    now = time.time()
    monkeypatch.setattr(hq.time, "time", lambda: now + 900)
    line(web, "進度")
    assert "家裡電腦沒有回應" in web.said[-1][0]


def test_page_needs_signature_and_hides_secrets(web):
    sync(web, state=STATE)
    url = sync(web)["office"].split(".com")[1]
    assert web.get(url).status_code == 200 and web.get("/office").status_code == 403
    assert web.get(url[:-1] + ("0" if url[-1] != "0" else "1")).status_code == 403
    got = web.get(url.replace("/office?", "/office/data?"))
    raw = got.get_data(as_text=True)
    assert BOSS not in raw
    assert "hq:approve" not in raw and '"owner"' not in raw
    assert got.get_json()["ask"][0]["title"] == "補貨可以叫嗎？"
    assert web.get("/office/data").status_code == 403


def test_doc_and_admin_key(web):
    assert web.post("/hq/sync", json={}).status_code == 403 and web.post("/hq/doc", json={}, headers={"X-Admin-Key": "x"}).status_code == 403
    url = web.post("/hq/doc", json={"id": "T1225-1-ab", "body": "# 標題"}, headers={"X-Admin-Key": "adm"}).get_json()["url"]
    page, _, i = url.split(".com")[1].partition("#")
    assert web.get(page.replace("/office?", f"/office/doc/{i}?")).get_json()["body"] == "# 標題"
    assert web.get(f"/office/doc/{i}").status_code == 403


def test_answer_after_clarify_joins_task(web):
    sync(web, state=STATE)
    hq.put("clarify", {"body": "LINE 操作改好用", "question": "是客服收件匣還是 AI助手？"})
    line(web, "對，AI助手")
    got = sync(web)["commands"]
    assert [c["kind"] for c in got] == ["task"]
    assert "LINE 操作改好用" in got[0]["body"] and "老闆回答：對，AI助手" in got[0]["body"]
    assert "接著處理" in web.said[-1][0]
    line(web, "這句是普通筆記")  # 只接一次
    assert "已存到" in web.said[-1][0]


def test_clarify_expires_and_others_ignored(web):
    sync(web, state=STATE)
    hq.put("clarify", {"body": "b", "question": "q"})
    line(web, "我是別人", user="U" + "c" * 32)
    assert "已存到" in web.said[-1][0]
    db._query("UPDATE hq_state SET at=%s WHERE k='clarify'", (time.time() - 3600,), write=True)
    line(web, "太晚了")
    assert "已存到" in web.said[-1][0] and sync(web)["commands"] == []


def test_chat_only_for_boss(web):
    db._query("CREATE TABLE ask_queue (id INTEGER PRIMARY KEY, user_id TEXT, question TEXT, created_at TEXT, status TEXT DEFAULT 'pending', answered_at TEXT, kind TEXT DEFAULT 'ask', answer TEXT DEFAULT '')", (), write=True)
    sync(web, state=STATE)
    line(web, "聊：業績掉了先看哪")
    assert "馬上回你" in web.said[-1][0]
    assert db._query("SELECT kind, question FROM ask_queue", ()) == [("chat", "業績掉了先看哪")]
    line(web, "聊：我是別人", user="U" + "c" * 32)
    assert "已存到" in web.said[-1][0]
