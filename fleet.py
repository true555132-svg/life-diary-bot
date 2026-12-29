"""中央任務庫：公司、家裡兩台電腦共用同一份任務（Postgres）。

- 搶任務、續租、寫回結果都是單一條件式 UPDATE；時間一律用資料庫的時鐘，不信任各台電腦的時間。
- 每次有人接手，epoch 加一。舊程式醒來時帶的是舊 epoch，寫不進任何東西。
- 對外動作（LINE 通知等）先在 hq_ops 登記；登記了卻沒有結果的算「結果不明」，要查核，不會直接重做。
- 每台電腦一把自己的鑰匙，雲端只存雜湊。這裡不能叫電腦執行任意指令，只有固定的幾個動作。
"""
import hashlib, hmac, json, os, re, secrets, time, urllib.error, urllib.request, uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import psycopg2
from flask import Blueprint, abort, jsonify, make_response, redirect, request
from psycopg2.extras import RealDictCursor

import db
import hq

bp = Blueprint("fleet", __name__)
bp.after_request(hq.guard)
WAIT, GIVEN, RUN, REVIEW, FIX, BOSS, DONE, FAIL, CANCEL, PAUSE = (
    "等待執行", "已分配", "執行中", "等待審查", "修正中", "等待老闆決策", "已完成", "執行失敗", "已取消", "已暫停")
ACTIVE, ENDED = (GIVEN, RUN, REVIEW, FIX), (DONE, CANCEL)
LEASE = int(os.getenv("HQ_LEASE", "120"))  # 秒；超過這麼久沒續租，另一台可以接手
AWAY = int(os.getenv("HQ_AWAY", "300"))  # 秒；主機超過這麼久沒報到，備援機才接 LINE 指令
MAX_TAKEOVERS = 3    # 一直把電腦弄當的任務不要無限接手
COOKIE = "hq_device"
AGENTS = ("claude", "codex")
KINDS = ("analysis", "code", "draft", "solo")
CLOCK = "extract(epoch from clock_timestamp())"

SCHEMA = """
create table if not exists hq_machines(
 id text primary key, name text not null, key_hash text not null, is_primary boolean default false, enabled boolean default true,
 seen double precision default 0, info text default '{}', created_at text);
create table if not exists hq_tasks(
 no serial primary key, task_id text unique not null, project text not null, title text default '', kind text not null, objective text not null, acceptance text default '',
 benefit text default '', priority integer default 5, status text not null, assigned_agent text not null, review_agent text not null, money integer default 0,
 pin text default '', repo text default '', input_reference text default '', test_command text default '', depends_on text default '',
 execution_result text default '', review_result text default '', disputes text default '[]', report text default '',
 revision_count integer default 0, attempts integer default 0, takeovers integer default 0, round integer default 1,
 approval_required integer default 0, approval_status text default '不需要', approval_nonce text default '', boss_note text default '',
 estimated_cost text default '', actual_cost text default '', next_review_at text default '',
 lock_owner text default '', epoch integer default 0, lock_until double precision default 0, heartbeat double precision default 0,
 dedupe text not null, idem text unique, created_at text, started_at text default '', finished_at text default '', updated_at text);
create unique index if not exists hq_one_live on hq_tasks(dedupe) where status not in ('已完成','已取消','執行失敗');
create table if not exists hq_steps(
 task_id text, name text, agent text, machine text, ok integer, exit_code integer, seconds real, usage text, output text, error text, at text, primary key(task_id,name));
create table if not exists hq_runs(n serial primary key, task_id text, name text, agent text, machine text, ok integer, exit_code integer, seconds real, usage text, error text, at text);
create table if not exists hq_events(n serial primary key, task_id text, at text, who text, act text, detail text);
create table if not exists hq_seen(event_id text primary key, at text);
create table if not exists hq_ops(
 op_key text primary key, task_id text default '', machine text, status text not null, detail text default '', result text default '', at text, done_at text default '');
create table if not exists hq_codes(code_hash text primary key, kind text, data text, expires double precision);
create table if not exists hq_devices(token_hash text primary key, name text, created_at text, seen double precision default 0);
alter table hq_commands add column if not exists machine text default '';
alter table hq_commands add column if not exists lease double precision default 0;
alter table hq_commands add column if not exists tries integer default 0;
"""


class Refused(Exception):
    pass


def now() -> str:
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


@contextmanager
def tx():
    """一個請求一筆交易；出錯整筆退回。"""
    conn = psycopg2.connect(db.DATABASE_URL, connect_timeout=10)
    try:
        with conn, conn.cursor(cursor_factory=RealDictCursor) as c:
            c.execute("set local lock_timeout='8s'")
            yield c
    finally:
        conn.close()


def init():
    if not db.DATABASE_URL:
        return
    with tx() as c:
        c.execute("select pg_advisory_xact_lock(8660)")  # 兩個 gunicorn 同時啟動也只有一個在建表
        c.execute(SCHEMA)


def one(c, q, a=()):
    c.execute(q, a)
    return c.fetchone()


def rows(c, q, a=()):
    c.execute(q, a)
    return [dict(r) for r in c.fetchall()]


def event(c, task_id, who, act, detail=""):
    c.execute("insert into hq_events(task_id,at,who,act,detail) values(%s,%s,%s,%s,%s)", (task_id, now(), who, act, str(detail)[:2000]))


def held(c) -> bool:
    r = one(c, "select v from hq_state where k='hold'")
    return bool(r and json.loads(r["v"]))


# ── 任務（函式名稱和本機 collab/store.py 一樣，由 /hq/rpc 呼叫）──
def get(c, m, task_id):
    r = one(c, "select * from hq_tasks where task_id=%s", (task_id,))
    if not r:
        raise Refused(f"找不到任務 {task_id}")
    return dict(r)


def listing(c, m, status=()):
    # 清單不帶大欄位以外的東西；報告另外拿
    return rows(c, "select * from hq_tasks" + (" where status = any(%s)" if status else "") + " order by priority, no desc limit 300", (list(status),) if status else ())


def add(c, m, project, objective, kind="analysis", assigned="claude", reviewer="codex", acceptance="", priority=5, inputs="", test_command="", approval=False,
        estimated_cost="", next_review_at="", who="", money=False, title="", pin="", repo="", benefit="", depends_on="", idem=None):
    if kind not in KINDS:
        raise Refused("不認得的任務類型")
    if assigned not in AGENTS or reviewer not in AGENTS or assigned == reviewer:
        raise Refused("執行與審查必須是不同的 AI（claude／codex）")
    if not objective.strip():
        raise Refused("目標不可空白")
    if pin and not one(c, "select 1 from hq_machines where id=%s", (pin,)):
        raise Refused("指定的電腦不存在")
    if depends_on:
        get(c, m, depends_on)
    if idem:
        old = one(c, "select task_id from hq_tasks where idem=%s", (idem,))
        if old:
            return old["task_id"]  # 同一句指令重送：回原本那件，不再開一件
    dedupe = sha("|".join((project, kind, " ".join(objective.split()), inputs)))
    task_id = datetime.now(timezone(timedelta(hours=8))).strftime("T%m%d-%H%M%S-") + secrets.token_hex(2)
    r = one(c, """insert into hq_tasks(task_id,project,title,kind,objective,acceptance,benefit,priority,status,assigned_agent,review_agent,money,pin,repo,input_reference,test_command,
            depends_on,approval_required,estimated_cost,next_review_at,dedupe,idem,created_at,updated_at)
            values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict do nothing returning task_id""",
            (task_id, project, title.strip()[:30], kind, objective, acceptance, benefit, priority, WAIT, assigned, reviewer, int(money), pin, repo, inputs, test_command,
             depends_on, int(approval), estimated_cost, next_review_at, dedupe, idem, now(), now()))
    if not r:
        old = one(c, "select task_id from hq_tasks where (dedupe=%s and status not in (%s,%s,%s)) or idem=%s", (dedupe, *ENDED, FAIL, idem))
        if old and idem and one(c, "select 1 from hq_tasks where idem=%s", (idem,)):
            return old["task_id"]
        raise Refused(f"相同任務已存在：{old['task_id'] if old else ''}")
    event(c, task_id, who or m, "建立", objective)
    return task_id


def claim(c, m, task_id=None, repos=()):
    """搶一件。釘在別台的、需要這台沒有的程式庫的、前置任務沒做完的都不給。"""
    if held(c):
        return None
    # 接手太多次的先收掉，避免一件壞任務輪流拖垮兩台
    for r in rows(c, f"update hq_tasks set status=%s, lock_owner='', execution_result='連續接手仍做不完，已停止', updated_at=%s where status = any(%s) and lock_until<{CLOCK} and takeovers>=%s returning task_id",
                  (FAIL, now(), list(ACTIVE), MAX_TAKEOVERS)):
        event(c, r["task_id"], "中央", "執行失敗", "接手次數達上限")
    r = one(c, f"""select no, status, lock_owner from hq_tasks t where (status=%s or (status = any(%s) and lock_until<{CLOCK}))
        and (pin='' or pin=%s) and (repo='' or repo = any(%s)) and (%s::text is null or task_id=%s)
        and (depends_on='' or exists(select 1 from hq_tasks d where d.task_id=t.depends_on and d.status=%s))
        order by priority, no limit 1 for update of t skip locked""", (WAIT, list(ACTIVE), m, list(repos), task_id, task_id, DONE))
    if not r:
        return None
    over = r["status"] != WAIT
    t = one(c, f"""update hq_tasks set status=%s, lock_owner=%s, epoch=epoch+1, lock_until={CLOCK}+%s, heartbeat={CLOCK}, takeovers=takeovers+%s,
        started_at=case when started_at='' then %s else started_at end, updated_at=%s where no=%s returning *""", (GIVEN, m, LEASE, int(over), now(), now(), r["no"]))
    event(c, t["task_id"], m, "接手" if over else "分配", f"原本在 {r['lock_owner']}" if over else "")
    return dict(t)


def beat(c, m, task_id, epoch):
    r = one(c, f"""update hq_tasks set lock_until={CLOCK}+%s, heartbeat={CLOCK}, status=case when status=%s then %s else status end
        where task_id=%s and lock_owner=%s and epoch=%s and status = any(%s) returning status""", (LEASE, GIVEN, RUN, task_id, m, epoch, list(ACTIVE)))
    if r:
        return r["status"]
    t = get(c, m, task_id)
    return t["status"] if t["lock_owner"] == m and t["epoch"] == epoch else "lost"


WRITABLE = {"status", "execution_result", "review_result", "disputes", "actual_cost", "revision_count", "approval_status", "approval_nonce", "attempts", "report"}


def update(c, m, task_id, epoch, act="", detail="", kw=None):
    kw = dict(kw or {})
    if not set(kw) <= WRITABLE:
        raise Refused("不能改這個欄位")
    s = kw.get("status")
    if s not in (None, WAIT, *ACTIVE, BOSS, DONE, FAIL):
        raise Refused("不能改成這個狀態")
    if s and s not in ACTIVE:
        kw.update(lock_until=0)
        if s in (DONE, FAIL):
            kw["finished_at"] = now()
    kw["updated_at"] = now()
    c.execute(f"update hq_tasks set {','.join(k + '=%s' for k in kw)} where task_id=%s and lock_owner=%s and epoch=%s and status = any(%s)", (*kw.values(), task_id, m, epoch, list(ACTIVE)))
    wrote = bool(c.rowcount)  # 先記下來；下面寫事件會蓋掉 rowcount
    if wrote and act:
        event(c, task_id, m, act, detail)
    elif not wrote:
        event(c, task_id, m, "寫入被擋下", f"{act}（版本 {epoch} 已過期或任務已停止）")
    return wrote


def control(c, m, task_id, act, who="", nonce="", note="", priority=None):
    note, t = note.strip()[:500], one(c, "select * from hq_tasks where task_id=%s for update", (task_id,))
    if not t:
        raise Refused("找不到這件任務")
    s = t["status"]
    if act in ("approve", "return"):
        if s != BOSS or t["approval_status"] != "待批准" or not nonce or not hmac.compare_digest(nonce.encode(), t["approval_nonce"].encode()):
            raise Refused("這件事已經處理過，或按鈕已失效")
        if act == "approve":
            new = dict(status=DONE, approval_status="已批准", approval_nonce="", finished_at=now())
        elif not note:
            raise Refused("退回要寫清楚怎麼改")
        else:
            new = dict(status=WAIT, approval_status="已退回", approval_nonce="", boss_note=note, round=t["round"] + 1, revision_count=0, attempts=0, takeovers=0)
    elif act == "pause" and s in (WAIT, *ACTIVE):
        new = dict(status=PAUSE)
    elif act == "resume" and s in (PAUSE, FAIL):
        new = dict(status=WAIT, attempts=t["attempts"] + (s == FAIL), takeovers=0, lock_owner="", lock_until=0, finished_at="")
    elif act == "cancel" and s not in ENDED:
        new = dict(status=CANCEL, approval_nonce="", finished_at=now())
    elif act == "priority" and s not in ENDED and priority in range(1, 10):
        new, note = dict(priority=priority), f"改成 {priority}"
    else:
        raise Refused(f"「{s}」的任務不能做這個動作")
    new["updated_at"] = now()
    try:
        c.execute(f"update hq_tasks set {','.join(k + '=%s' for k in new)} where task_id=%s", (*new.values(), task_id))
    except psycopg2.errors.UniqueViolation:
        raise Refused("已有另一件相同的任務在進行") from None
    event(c, task_id, who or m, act, note)
    return new.get("status", s)


def step(c, m, task_id, name):
    """已做完的步驟。改程式的步驟只在原本那台有效，因為檔案在那台的硬碟裡。"""
    r = one(c, "select s.output from hq_steps s left join hq_tasks t using(task_id) where s.task_id=%s and s.name=%s and s.ok=1 and (coalesce(t.kind,'')<>'code' or s.machine=%s)", (task_id, name, m))
    return json.loads(r["output"]) if r else None


def save_step(c, m, task_id, name, agent, res, epoch=None):
    row = (task_id, name, agent, m, int(res["ok"]), res["exit"], round(res["seconds"], 1), json.dumps(res.get("usage") or {}, ensure_ascii=False))
    mine = task_id == "intake" or one(c, "select 1 from hq_tasks where task_id=%s and lock_owner=%s and epoch=%s", (task_id, m, epoch))
    if mine:
        c.execute("""insert into hq_steps values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict(task_id,name) do update set agent=excluded.agent, machine=excluded.machine, ok=excluded.ok,
            exit_code=excluded.exit_code, seconds=excluded.seconds, usage=excluded.usage, output=excluded.output, error=excluded.error, at=excluded.at""",
                  (*row, json.dumps(res.get("data"), ensure_ascii=False), res.get("error", "")[:2000], now()))
    if agent in AGENTS:  # 額度確實用掉了，舊程式的也要算
        c.execute("insert into hq_runs(task_id,name,agent,machine,ok,exit_code,seconds,usage,error,at) values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", (*row, res.get("error", "")[:2000], now()))
    return bool(mine)


def runs(c, m, task_id=None, since=""):
    return rows(c, "select * from hq_runs where at>=%s and (%s::text is null or task_id=%s) order by n", (since, task_id, task_id))


def events(c, m, task_id):
    return rows(c, "select * from hq_events where task_id=%s order by n", (task_id,))


def first_time(c, m, event_id):
    c.execute("insert into hq_seen values(%s,%s) on conflict do nothing", (event_id, now()))
    return bool(c.rowcount)


# ── 對外動作登記 ──
def op_begin(c, m, op_key, task_id="", epoch=None, detail=""):
    """go＝可以做；done＝做過了；unknown＝上次開始了但不知道結果，要先查核。"""
    if task_id and epoch is not None and not one(c, "select 1 from hq_tasks where task_id=%s and lock_owner=%s and epoch=%s for update", (task_id, m, epoch)):
        raise Refused("這件任務已經由別台接手")
    c.execute("insert into hq_ops(op_key,task_id,machine,status,detail,at) values(%s,%s,%s,'started',%s,%s) on conflict do nothing", (op_key, task_id, m, str(detail)[:500], now()))
    if c.rowcount:
        return {"state": "go"}
    r = one(c, "select * from hq_ops where op_key=%s for update", (op_key,))
    if r["status"] == "failed":  # 確定沒做成，才可以重做
        c.execute("update hq_ops set status='started', machine=%s, at=%s, done_at='' where op_key=%s", (m, now(), op_key))
        return {"state": "go"}
    return {"state": "done" if r["status"] == "done" else "unknown", "machine": r["machine"], "at": r["at"], "result": r["result"]}


def op_end(c, m, op_key, status, result=""):
    if status not in ("done", "failed"):
        raise Refused("結果只能是 done 或 failed")
    c.execute("update hq_ops set status=%s, result=%s, done_at=%s where op_key=%s and status='started'", (status, str(result)[:1000], now(), op_key))
    return bool(c.rowcount)


# ── 電腦報到、LINE 指令 ──
def hello(c, m, info=None, state=None, done=()):
    """報到＋拿指令。指令也有租約：拿走的那台當掉，兩分鐘後由另一台處理。"""
    me = one(c, f"update hq_machines set seen={CLOCK}, info=%s where id=%s returning is_primary", (json.dumps(info or {}, ensure_ascii=False)[:4000], m))
    if state and me["is_primary"]:
        c.execute("insert into hq_state(k,v,at) values('state',%s,%s) on conflict(k) do update set v=excluded.v, at=excluded.at", (json.dumps(state, ensure_ascii=False), time.time()))
    if done:
        c.execute("update hq_commands set status='done' where id = any(%s) and machine=%s", ([int(i) for i in done], m))
    away = not me["is_primary"] and not one(c, f"select 1 from hq_machines where is_primary and enabled and seen>{CLOCK}-%s", (AWAY,))
    got = []
    if me["is_primary"] or away:
        got = rows(c, f"""update hq_commands set machine=%s, lease={CLOCK}+600, tries=tries+1 where id in (
            select id from hq_commands where status='pending' and lease<{CLOCK} and (%s or body not like 'ans:%%') order by id limit 5 for update skip locked)
            returning id,user_id,kind,body,tries""", (m, me["is_primary"]))
    return dict(commands=sorted(got, key=lambda r: r["id"]), office=hq.link(), hold=held(c))


def doc(c, m, task_id, body):
    get(c, m, task_id)
    c.execute("insert into hq_state(k,v,at) values(%s,%s,%s) on conflict(k) do update set v=excluded.v, at=excluded.at", ("doc:" + task_id, json.dumps(str(body)[:60000], ensure_ascii=False), time.time()))
    return True


def clarify(c, m, body, question):
    """派工看不懂、反問老闆；老闆下一句話由 hq.followup 接回。"""
    c.execute("insert into hq_state(k,v,at) values('clarify',%s,%s) on conflict(k) do update set v=excluded.v, at=excluded.at",
              (json.dumps({"body": str(body)[:1500], "question": str(question)[:400]}, ensure_ascii=False), time.time()))
    return True


def hold(c, m, on):
    c.execute("insert into hq_state(k,v,at) values('hold',%s,%s) on conflict(k) do update set v=excluded.v, at=excluded.at", (json.dumps(bool(on)), time.time()))
    return bool(on)


CALLS = {f.__name__: f for f in (get, listing, add, claim, beat, update, control, step, save_step, runs, events, first_time, op_begin, op_end, hello, hold, doc, clarify)}


def machine() -> str:
    m, key = request.headers.get("X-Machine", ""), request.headers.get("X-Machine-Key", "")
    if not m or not key:
        abort(403)
    with tx() as c:
        r = one(c, "select key_hash from hq_machines where id=%s and enabled", (m,))
    if not r or not hmac.compare_digest(r["key_hash"], sha(key)):
        abort(403)
    return m


@bp.route("/hq/rpc", methods=["POST"])
def rpc():
    m, body = machine(), request.get_json(force=True) or {}
    fn = CALLS.get(body.get("fn"))
    if not fn:
        abort(400)
    try:
        with tx() as c:
            out = fn(c, m, **(body.get("args") or {}))
    except Refused as e:
        return jsonify(refused=str(e))
    except TypeError:
        abort(400)
    return jsonify(ok=out)


# ── LINE 通知（只送給老闆本人；電腦不必保管 LINE 權杖）──
def line_api(path, body=None, retry=""):
    head = {"Authorization": "Bearer " + os.getenv("LINE_CHANNEL_ACCESS_TOKEN", ""), "Content-Type": "application/json", **({"X-Line-Retry-Key": retry} if retry else {})}
    with urllib.request.urlopen(urllib.request.Request("https://api.line.me" + path, headers=head, data=json.dumps(body).encode() if body else None), timeout=15) as r:
        return json.loads(r.read() or b"{}")


@bp.route("/hq/notify", methods=["POST"])
def notify():
    """同一把 op_key 只會送出一則：先登記，再帶固定的 LINE 重送碼。結果不明時用同一碼重送，LINE 那邊會擋掉重複。"""
    m, b = machine(), request.get_json(force=True) or {}
    key, text = "line:" + str(b.get("key") or "")[:150], str(b.get("text") or "")[:4900]
    if key == "line:" or not text:
        abort(400)
    owner = (hq.get("state")[0] or {}).get("owner")
    if not owner:
        return jsonify(sent=False, why="還不知道老闆的 LINE")
    with tx() as c:
        r = op_begin(c, m, key, detail=text[:200])
        old = one(c, "select at from hq_ops where op_key=%s", (key,))["at"]
    if r["state"] == "done":
        return jsonify(sent=True, repeat=True)
    if r["state"] == "unknown" and old < (datetime.now(timezone(timedelta(hours=8))) - timedelta(hours=23)).strftime("%Y-%m-%d %H:%M:%S"):
        return jsonify(sent=False, why="結果不明超過一天，不重送")  # LINE 的重送碼只保留 24 小時
    msg = {"type": "text", "text": text}
    if b.get("buttons"):
        msg["quickReply"] = {"items": [{"type": "action", "action": {"type": "postback", "label": str(a)[:20], "data": str(d)[:300], "displayText": str(a)[:20]}} for a, d in b["buttons"][:13]]}
    state, why = "done", ""
    try:
        if not b.get("must"):
            q, used = line_api("/v2/bot/message/quota"), line_api("/v2/bot/message/quota/consumption")
            if q.get("type") == "limited" and q["value"] - used["totalUsage"] <= int(b.get("keep", 15)):
                state, why = "failed", "LINE 本月則數快用完"
        if state == "done":
            line_api("/v2/bot/message/push", {"to": owner, "messages": [msg]}, str(uuid.uuid5(uuid.NAMESPACE_URL, key)))
    except urllib.error.HTTPError as e:
        if e.code != 409:  # 409＝LINE 說這個重送碼已經收過
            if e.code >= 500:
                return jsonify(sent=False, why=f"LINE {e.code}，結果不明")
            state, why = "failed", f"LINE {e.code}"
    except (OSError, ValueError, KeyError) as e:
        return jsonify(sent=False, why=f"{type(e).__name__}，結果不明")
    with tx() as c:
        op_end(c, m, key, state, why)
    return jsonify(sent=state == "done", why=why)


# ── 新增電腦：主機開一次性代碼，另一台輸入代碼換自己的鑰匙 ──
def new_code(c, kind, data="", minutes=10) -> str:
    code = "".join(secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789") for _ in range(12))
    c.execute(f"delete from hq_codes where expires<{CLOCK}")
    c.execute(f"insert into hq_codes values(%s,%s,%s,{CLOCK}+%s)", (sha(code), kind, data, minutes * 60))
    return code


def use_code(c, kind, code):
    r = one(c, f"delete from hq_codes where code_hash=%s and kind=%s and expires>{CLOCK} returning data", (sha(re.sub(r"\W", "", code).upper()), kind))
    if not r:
        raise Refused("代碼不對、用過了，或已過期")
    return r["data"]


@bp.route("/hq/machine/code", methods=["POST"])
def machine_code():
    hq.worker()  # 只有持有管理金鑰的主機能開
    b = request.get_json(force=True) or {}
    with tx() as c:
        return jsonify(code=new_code(c, "machine", json.dumps(dict(name=str(b["name"])[:20], primary=bool(b.get("primary")))), 60))


@bp.route("/hq/machine/join", methods=["POST"])
def machine_join():
    b = request.get_json(force=True) or {}
    key, host = secrets.token_urlsafe(32), re.sub(r"[^\w-]", "", str(b.get("host", "")))[:40] or "pc"
    try:
        with tx() as c:
            d = json.loads(use_code(c, "machine", str(b.get("code", ""))))
            mid = f"{host}-{secrets.token_hex(2)}"
            if d["primary"]:
                c.execute("update hq_machines set is_primary=false")
            c.execute("insert into hq_machines(id,name,key_hash,is_primary,created_at) values(%s,%s,%s,%s,%s)", (mid, d["name"], sha(key), d["primary"], now()))
            owner = one(c, "select v from hq_state where k='state'")
    except Refused as e:
        return jsonify(refused=str(e)), 403
    return jsonify(id=mid, key=key, name=d["name"], primary=d["primary"], boss=sha((json.loads(owner["v"]) if owner else {}).get("owner") or secrets.token_hex(8)))


# ── 手機：綁定過的手機才能操作 ──
def pair_text() -> str:
    with tx() as c:
        code = new_code(c, "phone")
    return f"點開後按「綁定這支手機」，10 分鐘內有效、只能用一次：\n{hq.BASE_URL}/desk/pair#{code}\n\n手機掉了，打「解除手機」。"


def unpair() -> None:
    with tx() as c:
        c.execute("delete from hq_devices")


def device(write=False) -> str:
    tok = request.cookies.get(COOKIE, "")
    if write and (request.headers.get("X-HQ") != "1" or request.headers.get("Origin", "").split("://")[-1] != request.host):
        abort(403)
    with tx() as c:
        r = tok and one(c, f"update hq_devices set seen={CLOCK} where token_hash=%s returning name", (sha(tok),))
    if not r:
        abort(401)
    return r["name"]


@bp.route("/desk/pair", methods=["GET", "POST"])
def pair():
    if request.method == "GET":  # 代碼在 # 後面，不會進伺服器紀錄；預覽機器人點開也不會用掉
        return page()
    if request.headers.get("X-HQ") != "1":
        abort(403)
    tok = secrets.token_urlsafe(32)
    try:
        with tx() as c:
            use_code(c, "phone", str((request.get_json(force=True) or {}).get("code", "")))
            c.execute("insert into hq_devices(token_hash,name,created_at) values(%s,%s,%s)", (sha(tok), "老闆手機", now()))
    except Refused as e:
        return jsonify(refused=str(e)), 403
    r = make_response(jsonify(ok=True))
    r.set_cookie(COOKIE, tok, max_age=180 * 86400, httponly=True, secure=not request.host.startswith("127.0.0.1"), samesite="Strict", path="/desk")
    return r


def page():
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "desk.html"), encoding="utf-8") as f:
        return f.read()


@bp.route("/desk")
def desk():
    return page()  # 頁面本身沒有資料；資料要綁定過的手機才拿得到


SHOW = "no,task_id,project,title,kind,status,priority,assigned_agent,review_agent,pin,lock_owner,objective,created_at,started_at,finished_at,updated_at,takeovers,revision_count,approval_nonce,execution_result,disputes,benefit"


def brief(t) -> dict:
    """清單只送一句結論，不送整包結果。"""
    try:
        r = json.loads(t.pop("execution_result") or "{}")
        head = next((r[k].get(f) for k, f in (("成品", "headline"), ("摘要", "headline"), ("說明", "summary")) if isinstance(r, dict) and r.get(k)), "")
        alone = r.get("審查狀態", "") if isinstance(r, dict) else ""
    except ValueError:
        head, alone = "", ""
    return {**t, "head": head or "", "review_state": alone, "disputes": len(json.loads(t["disputes"] or "[]")), "objective": t["objective"][:300]}


@bp.route("/desk/data")
def desk_data():
    device()
    with tx() as c:
        ts = rows(c, f"select {SHOW}, heartbeat from hq_tasks where status not in (%s,%s) union all (select {SHOW}, heartbeat from hq_tasks where status in (%s,%s) order by updated_at desc limit 40)", (*ENDED, *ENDED))
        ms = rows(c, f"select id,name,is_primary,enabled,{CLOCK}-seen as ago,info from hq_machines order by is_primary desc")
        day = rows(c, "select agent, count(*) n, sum(ok) ok from hq_runs where at>=%s group by agent", (now()[:10],))
        ops = rows(c, "select op_key,at,machine,detail from hq_ops where status='started' order by at desc limit 10")
        waiting = rows(c, "select id,kind,body from hq_commands where status='pending' and kind='task' order by id")
        by = rows(c, "select project, count(*) total, sum((status=%s)::int) done, sum((status = any(%s))::int) going from hq_tasks where status<>%s group by project order by max(no) desc", (DONE, list(ACTIVE), CANCEL))
        stop = held(c)
    st, at = hq.get("state")
    for x in ms:
        x["info"], x["ago"] = json.loads(x["info"] or "{}"), round(float(x["ago"]))
    return jsonify(tasks=[brief(t) for t in ts], machines=ms, runs=day, ops=ops, inbox=waiting, brands=by, hold=stop, today=now()[:10],
                   ask=[dict(id=x["id"], project=x["project"], title=x["title"], why=x["why"], advise=x["advise"], options=x["options"]) for x in (st or {}).get("ask", [])])


@bp.route("/desk/task/<i>")
def desk_task(i):
    device()
    try:
        with tx() as c:
            t = get(c, "", i)
            st = rows(c, "select name,agent,machine,ok,seconds,output,error,at from hq_steps where task_id=%s order by at", (i,))
            ev = events(c, "", i)
    except Refused as e:
        return jsonify(refused=str(e)), 404
    doc, _ = hq.get("doc:" + i)
    return jsonify(task={**brief(dict(t)), "objective": t["objective"], "boss_note": t["boss_note"], "actual_cost": t["actual_cost"], "error": t["execution_result"][:500] if t["status"] == FAIL else ""},
                   steps=[{**s, "output": (s["output"] or "")[:12000]} for s in st], events=ev, report=doc)


@bp.route("/desk/do", methods=["POST"])
def desk_do():
    who, b = device(True), request.get_json(force=True) or {}
    act = b.get("act")
    try:
        if act == "new":
            text, eid = str(b.get("text", "")).strip()[:2000], str(b.get("eid", ""))
            if not text or not re.fullmatch(r"[\w-]{16,64}", eid):
                raise Refused("先寫要做什麼")
            owner = (hq.get("state")[0] or {}).get("owner")
            if not owner:
                raise Refused("家裡電腦還沒報到過")
            ai = {"claude": "請 Claude 執行、Codex 審查。", "codex": "請 Codex 執行、Claude 審查。", "both": "請 Claude 跟 Codex 各自分析再互相審查。", "solo": "簡單的事，一個 AI 做就好。"}.get(b.get("ai"), "")
            pri = b.get("priority") if b.get("priority") in range(1, 10) else 3
            db._query("INSERT INTO hq_commands (event_id,user_id,kind,body,created) VALUES (%s,%s,'task',%s,%s) ON CONFLICT (event_id) DO NOTHING RETURNING id",
                      ("web:" + eid, owner, json.dumps(dict(text=text + ("\n" + ai if ai else ""), priority=pri), ensure_ascii=False), time.time()), write=True)
            return jsonify(ok=True)
        if act == "answer":
            hq.queue_web("post", f"ans:{b['id']}:{int(b['n'])}")
            return jsonify(ok=True)
        with tx() as c:
            if act in ("hold", "go"):
                hold(c, who, act == "hold")
            else:
                control(c, who, str(b.get("id")), act, who, str(b.get("nonce", "")), str(b.get("note", "")), b.get("priority"))
        return jsonify(ok=True)
    except Refused as e:
        return jsonify(refused=str(e))


def summary() -> str:
    """LINE「進度」用：中央任務庫的即時狀況。沒有電腦加入時回空字串，沿用舊畫面。"""
    if not db.DATABASE_URL:
        return ""
    with tx() as c:
        ms = rows(c, f"select name, {CLOCK}-seen as ago from hq_machines where enabled order by is_primary desc")
        if not ms:
            return ""
        n = {r["status"]: r["n"] for r in rows(c, "select status, count(*) n from hq_tasks group by status")}
        top = rows(c, "select no,title,objective,status from hq_tasks where status not in (%s,%s) order by priority,no limit 6", ENDED)
        stop = held(c)
    up = "、".join(f"{m['name']}{'在線' if m['ago'] < AWAY else '離線'}" for m in ms)
    return "\n".join((["目前已暫停，打「繼續派工」恢復"] if stop else []) + [up, f"進行中 {sum(n.get(s, 0) for s in ACTIVE)}｜排隊 {n.get(WAIT, 0)}｜等你決定 {n.get(BOSS, 0)}｜失敗 {n.get(FAIL, 0)}"]
                     + [f"#{t['no']} {t['title'] or t['objective'][:18]}（{t['status']}）" for t in top])


# Owner-only sourcing dashboard. Separate read-only credential, never a worker/device key.
@bp.route("/desk/sourcing-feed", methods=["GET"])
def sourcing_feed():
    supplied = request.headers.get("Authorization", "")
    if not supplied.startswith("Bearer ") or not hmac.compare_digest(
        sha(supplied[7:]), "610e38ff61b00deb6e9a07f9ad8207bda3fb5cffe875f60904160775142c7ed2"
    ):
        abort(401)
    with tx() as c:
        c.execute("set transaction read only")
        c.execute("set local statement_timeout='5s'")
        machines = rows(c, f"""select id,name,is_primary,enabled,
            round(({CLOCK}-seen)::numeric)::bigint as ago from hq_machines
            where enabled order by is_primary desc,name""")
        tasks = rows(c, f"""select t.no,t.project,left(t.title,120) as title,t.status,
            t.assigned_agent,t.review_agent,t.updated_at, t.lock_owner,t.pin,
            t.lock_until>{CLOCK} as leased,
            case when t.heartbeat>0 then round(({CLOCK}-t.heartbeat)::numeric)::bigint end as ago,
            s.name as last_step,s.agent as last_agent,s.machine as last_machine,s.at as last_at,s.ok as last_ok
            from hq_tasks t left join lateral
            (select name,agent,machine,at,ok from hq_steps where task_id=t.task_id order by at desc limit 1) s on true
            order by case when status=any(%s) then 0 when status=%s then 1 else 2 end, t.updated_at desc,t.no desc limit 100""",(list(ACTIVE),WAIT))
        pending = one(c, "select count(*) as n from hq_commands where kind='task' and status='pending'")["n"]
        paused = held(c)
    return jsonify(at=now(), machines=machines, tasks=tasks, pending=pending, paused=paused)
