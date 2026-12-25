"""中央任務庫。用真的 Postgres（pgserver），LINE 是假的。執行：python -m pytest tests/test_fleet.py"""
import json, os, sys, tempfile, threading, time, urllib.error, uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

pgserver = pytest.importorskip("pgserver")
os.environ.update(LINE_CHANNEL_SECRET="s3cret", LINE_CHANNEL_ACCESS_TOKEN="t", ADMIN_KEY="adm", DATABASE_URL="")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as bot, db, fleet, hq  # noqa: E402

BOSS = "U" + "a" * 32


@pytest.fixture(scope="session")
def pg():
    keep = os.getenv("HQ_TEST_PG")  # 指定固定資料夾就不必每次重建資料庫（省一分鐘）；只能放測試用的
    s = pgserver.get_server(keep or tempfile.mkdtemp(prefix="hqpg"), cleanup_mode="stop" if keep else "delete")
    yield s.get_uri()
    s.cleanup()


@pytest.fixture
def web(pg, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_URL", pg)
    with fleet.tx() as c:
        ready = fleet.one(c, "select to_regclass('hq_tasks') t")["t"]
    if not ready:
        hq.init(), fleet.init(), fleet.init()  # 重複初始化不可壞
    with fleet.tx() as c:
        names = [r["tablename"] for r in fleet.rows(c, "select tablename from pg_tables where schemaname='public'")]
        c.execute(f"truncate {','.join(names)} restart identity")
    hq.put("state", dict(owner=BOSS, text="舊畫面", ask=[], boss=[]))
    monkeypatch.setattr(bot, "reply_text", lambda *a: None)
    return bot.app.test_client()


class PC:
    def __init__(self, web, name, primary=False):
        code = web.post("/hq/machine/code", json=dict(name=name, primary=primary), headers={"X-Admin-Key": "adm"}).get_json()["code"]
        self.j = web.post("/hq/machine/join", json=dict(code=code, host=name)).get_json()
        self.id, self.head, self.code = self.j["id"], {"X-Machine": self.j["id"], "X-Machine-Key": self.j["key"]}, code

    def __call__(self, fn, **a):
        r = bot.app.test_client().post("/hq/rpc", json=dict(fn=fn, args=a), headers=self.head)
        assert r.status_code == 200, r.status_code
        j = r.get_json()
        return j["ok"] if "ok" in j else "拒絕：" + j["refused"]


@pytest.fixture
def two(web):
    return PC(web, "home", True), PC(web, "office")


def new(pc, n=0, **k):
    return pc("add", project="測試", objective=f"目標{n}", kind="draft", **k)


def expire(i):
    with fleet.tx() as c:
        c.execute("update hq_tasks set lock_until=0 where task_id=%s", (i,))


def test_twenty_claimers_one_winner(two):
    i = new(two[0])
    gate = threading.Barrier(20)

    def go(n):
        gate.wait()
        return two[n % 2]("claim", repos=[])
    for _ in range(3):
        with ThreadPoolExecutor(20) as ex:
            got = [x for x in ex.map(go, range(20)) if x]
        assert [g["task_id"] for g in got] == [i]
        two[0]("control", task_id=i, act="pause"), two[0]("control", task_id=i, act="resume")


def test_many_tasks_split_without_overlap(two):
    ids = {new(two[0], n) for n in range(12)}
    with ThreadPoolExecutor(12) as ex:
        got = [x["task_id"] for x in ex.map(lambda n: two[n % 2]("claim", repos=[]), range(12)) if x]
    assert len(got) == len(set(got)) and set(got) <= ids
    while x := two[1]("claim", repos=[]):
        got.append(x["task_id"])
    assert sorted(got) == sorted(ids)


def test_old_worker_cannot_write_after_takeover(two):
    a, b = two
    i = new(a)
    t1 = a("claim", repos=[])
    assert b("claim", repos=[]) is None and a("beat", task_id=i, epoch=t1["epoch"]) == "執行中"
    res = dict(ok=True, exit=0, seconds=1, usage={}, data={"x": 1}, error="")
    assert a("save_step", task_id=i, name="r1:撰寫0", agent="claude", res=res, epoch=t1["epoch"])
    expire(i)
    t2 = b("claim", repos=[])
    assert t2["epoch"] == t1["epoch"] + 1 and t2["takeovers"] == 1
    assert b("step", task_id=i, name="r1:撰寫0") == {"x": 1}  # 接手的那台從做完的步驟接著做
    assert a("beat", task_id=i, epoch=t1["epoch"]) == "lost"
    assert a("update", task_id=i, epoch=t1["epoch"], act="完成", kw={"status": "已完成"}) is False
    assert a("save_step", task_id=i, name="r1:審稿0", agent="codex", res=res, epoch=t1["epoch"]) is False
    assert "別台" in a("op_begin", op_key="x", task_id=i, epoch=t1["epoch"])
    assert b("update", task_id=i, epoch=t2["epoch"], act="完成", kw={"status": "已完成"}) is True
    assert "寫入被擋下" in [e["act"] for e in a("events", task_id=i)]
    assert len(a("runs", task_id=i)) == 2  # 舊程式用掉的額度照算


def test_same_machine_restart_gets_new_epoch(two):
    i = new(two[0])
    t1 = two[0]("claim", repos=[])
    expire(i)
    t2 = two[0]("claim", repos=[])
    assert two[0]("update", task_id=i, epoch=t1["epoch"], kw={"status": "已完成"}) is False and t2["epoch"] == 2


def test_crash_loop_stops(two):
    i = new(two[0])
    for n in range(4):
        assert two[n % 2]("claim", repos=[])["task_id"] == i
        expire(i)
    assert two[0]("claim", repos=[]) is None and two[0]("get", task_id=i)["status"] == "執行失敗"


def test_pin_repo_and_dependency(two):
    a, b = two
    i = new(a, 1, pin=a.id)
    j = new(a, 2, repo="langde-site")
    k = new(a, 3, depends_on=i)
    assert b("claim", repos=[]) is None
    assert b("claim", repos=["langde-site"])["task_id"] == j
    t = a("claim", repos=[])
    assert t["task_id"] == i and a("claim", repos=[]) is None
    a("update", task_id=i, epoch=t["epoch"], kw={"status": "已完成"})
    assert b("claim", repos=[])["task_id"] == k


def test_code_steps_stay_on_their_machine(two):
    a, b = two
    i = a("add", project="p", objective="o", kind="code", repo="r")
    t = a("claim", repos=["r"])
    a("save_step", task_id=i, name="r1:開發0", agent="claude", res=dict(ok=True, exit=0, seconds=1, data={"x": 1}), epoch=t["epoch"])
    assert a("step", task_id=i, name="r1:開發0") and b("step", task_id=i, name="r1:開發0") is None


def test_duplicate_add(two):
    i = new(two[0], idem="line:1")
    assert two[1]("add", project="別的", objective="重送", idem="line:1") == i
    assert "相同任務" in new(two[1])
    with ThreadPoolExecutor(8) as ex:
        got = set(ex.map(lambda n: two[n % 2]("add", project="p", objective="同時", idem="line:2"), range(8)))
    assert len(got) == 1


def test_operation_ledger(two):
    a, b = two
    assert a("op_begin", op_key="price:1")["state"] == "go"
    assert b("op_begin", op_key="price:1")["state"] == "unknown" == a("op_begin", op_key="price:1")["state"]
    assert a("op_end", op_key="price:1", status="done", result="ok") and b("op_begin", op_key="price:1")["state"] == "done"
    a("op_begin", op_key="price:2"), a("op_end", op_key="price:2", status="failed")
    with ThreadPoolExecutor(8) as ex:
        assert [r["state"] for r in ex.map(lambda n: two[n % 2]("op_begin", op_key="price:2"), range(8))].count("go") == 1


def test_line_sent_once(two, web, monkeypatch):
    sent, fail = [], [None]

    def api(path, body=None, retry=""):
        if "quota" in path:
            return {"type": "limited", "value": 200, "totalUsage": 1}
        if retry in sent:
            raise urllib.error.HTTPError("", 409, "", {}, None)
        sent.append(retry)
        if fail[0]:
            raise fail[0]
        return {}
    monkeypatch.setattr(fleet, "line_api", api)
    say = lambda pc, key: web.post("/hq/notify", json=dict(key=key, text="做好了"), headers=pc.head).get_json()
    assert say(two[0], "T1:done")["sent"] and say(two[1], "T1:done")["repeat"] and len(sent) == 1
    fail[0] = TimeoutError()  # 送出去了但沒收到回應
    assert "不明" in say(two[0], "T2:done")["why"]
    fail[0] = None
    assert say(two[1], "T2:done")["sent"] and len(sent) == 2


def test_commands_primary_first_then_backup(two, web):
    a, b = two
    a("hello"), hq.queue_web("task", "x"), hq.queue_web("post", "ans:S-1:0")
    assert b("hello")["commands"] == []
    with fleet.tx() as c:
        c.execute("update hq_machines set seen=0 where is_primary")
    got = b("hello")["commands"]
    assert [c["body"] for c in got] == ["x"]  # 主控台的題目只有主機能寫
    assert [c["body"] for c in a("hello")["commands"]] == ["ans:S-1:0"]
    b("hello", done=[got[0]["id"]])
    with fleet.tx() as c:
        c.execute("update hq_commands set lease=0")
    assert [c["body"] for c in a("hello")["commands"]] == ["ans:S-1:0"]


def test_hold_stops_both(two):
    new(two[0]), two[0]("hold", on=True)
    assert two[0]("claim", repos=[]) is None and two[1]("claim", repos=[]) is None and two[1]("hello")["hold"]
    two[1]("hold", on=False)
    assert two[1]("claim", repos=[])


def test_strangers(two, web):
    i = new(two[0])
    assert web.post("/hq/rpc", json=dict(fn="listing")).status_code == 403
    assert web.post("/hq/rpc", json=dict(fn="listing"), headers={**two[0].head, "X-Machine-Key": "x"}).status_code == 403
    assert web.post("/hq/rpc", json=dict(fn="tx"), headers=two[0].head).status_code == 400
    assert web.post("/hq/rpc", json=dict(fn="claim", args={"c": 1}), headers=two[0].head).status_code == 400
    assert web.post("/hq/machine/code", json=dict(name="x")).status_code == 403
    assert web.post("/hq/machine/join", json=dict(code=two[0].code)).status_code == 403  # 用過的代碼
    assert "不能改" in two[0]("update", task_id=i, epoch=1, kw={"lock_owner": "x"})
    for u in ("/desk/data", f"/desk/task/{i}"):
        assert web.get(u).status_code == 401
    assert web.post("/desk/do", json=dict(act="hold"), headers={"X-HQ": "1", "Origin": "http://localhost"}).status_code == 401
    with fleet.tx() as c:
        c.execute("update hq_machines set enabled=false where id=%s", (two[1].id,))
    assert bot.app.test_client().post("/hq/rpc", json=dict(fn="listing"), headers=two[1].head).status_code == 403


def test_phone_from_pairing_to_approval(two, web):
    a, H = two[0], {"X-HQ": "1", "Origin": "https://localhost"}
    code = fleet.pair_text().split("#")[1].split("\n")[0]
    assert web.get("/desk/pair").status_code == 200  # 預覽不會用掉代碼
    r = web.post("/desk/pair", json=dict(code=code), headers=H)
    assert "HttpOnly" in r.headers["Set-Cookie"] and "SameSite=Strict" in r.headers["Set-Cookie"] and "Secure" in r.headers["Set-Cookie"]
    assert bot.app.test_client().post("/desk/pair", json=dict(code=code), headers=H).status_code == 403
    web.set_cookie("hq_device", r.headers["Set-Cookie"].split("=", 1)[1].split(";")[0], path="/desk")
    do = lambda **k: web.post("/desk/do", json=k, headers=H).get_json()
    eid = uuid.uuid4().hex
    assert do(act="new", text="整理朗德", ai="codex", priority=2, eid=eid) == do(act="new", text="整理朗德", ai="codex", priority=2, eid=eid) == {"ok": True}
    got = a("hello")["commands"]
    assert len(got) == 1 and json.loads(got[0]["body"]) == {"text": "整理朗德\n請 Codex 執行、Claude 審查。", "priority": 2} and got[0]["user_id"] == BOSS
    i = new(a, approval=True)
    t = a("claim", repos=[])
    a("update", task_id=i, epoch=t["epoch"], act="等老闆決策", kw=dict(status="等待老闆決策", approval_status="待批准", approval_nonce="n1", execution_result=json.dumps({"成品": {"headline": "結論"}, "審查狀態": "codex 已審查"})))
    shown = next(x for x in web.get("/desk/data").get_json()["tasks"] if x["task_id"] == i)
    assert shown["head"] == "結論" and "execution_result" not in shown
    assert "寫清楚" in do(act="return", id=i, nonce="n1")["refused"]
    assert do(act="return", id=i, nonce="n1", note="短一點") == {"ok": True} and "處理過" in do(act="approve", id=i, nonce="n1")["refused"]
    assert do(act="priority", id=i, priority=1) and a("get", task_id=i)["priority"] == 1
    assert web.get(f"/desk/task/{i}").get_json()["events"][-1]["who"] == "老闆手機"
    assert web.post("/desk/do", json=dict(act="hold"), headers={"X-HQ": "1", "Origin": "https://evil.example"}).status_code == 403
    assert web.post("/desk/do", json=dict(act="hold"), headers={"Origin": "https://localhost"}).status_code == 403
    fleet.unpair()
    assert web.get("/desk/data").status_code == 401


def test_line_status_uses_live_numbers(two):
    new(two[0]), two[0]("hello")
    s = fleet.summary()
    assert "home在線" in s and "office離線" in s and "排隊 1" in s
