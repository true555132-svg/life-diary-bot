"""Postgres 存取層 - 生活紀錄機器人"""
import os, threading
import psycopg2

DATABASE_URL = os.getenv("DATABASE_URL", "")
_lock = threading.Lock()


def _conn():
    return psycopg2.connect(DATABASE_URL)


def init_db():
    if not DATABASE_URL:
        print("[DB] DATABASE_URL 未設定，略過初始化")
        return
    with _lock:
        conn = _conn()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS diary_entries (
                id          SERIAL PRIMARY KEY,
                user_id     TEXT NOT NULL,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
                entry_type  TEXT NOT NULL DEFAULT 'text',
                content     TEXT DEFAULT '',
                image_url   TEXT DEFAULT '',
                tags        TEXT DEFAULT '',
                mood_score  INTEGER
            )
        """)
        cur.execute("ALTER TABLE diary_entries ADD COLUMN IF NOT EXISTS tags TEXT DEFAULT ''")
        cur.execute("ALTER TABLE diary_entries ADD COLUMN IF NOT EXISTS mood_score INTEGER")
        cur.execute("ALTER TABLE diary_entries ADD COLUMN IF NOT EXISTS category TEXT DEFAULT ''")
        cur.execute("ALTER TABLE diary_entries ADD COLUMN IF NOT EXISTS title TEXT DEFAULT ''")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_diary_user_time ON diary_entries(user_id, created_at)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ask_queue (
                id          SERIAL PRIMARY KEY,
                user_id     TEXT NOT NULL,
                question    TEXT NOT NULL,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
                status      TEXT NOT NULL DEFAULT 'pending',
                answered_at TIMESTAMPTZ
            )
        """)
        cur.execute("ALTER TABLE ask_queue ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'ask'")
        cur.execute("ALTER TABLE ask_queue ADD COLUMN IF NOT EXISTS answer TEXT DEFAULT ''")
        conn.commit()
        cur.close()
        conn.close()


def insert_entry(user_id: str, entry_type: str, content: str = "", image_url: str = "",
                  tags: list = None, mood_score: int = None, category: str = "", title: str = ""):
    """回傳新紀錄的編號；沒有資料庫回傳 None。"""
    if not DATABASE_URL:
        return None
    with _lock:
        conn = _conn()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO diary_entries (user_id, entry_type, content, image_url, tags, mood_score, category, title) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (user_id, entry_type, content, image_url, ",".join(tags or []), mood_score, category, title),
        )
        new_id = cur.fetchone()[0]
        conn.commit()
        cur.close()
        conn.close()
    return new_id


def get_entries(user_id: str, since_days: int):
    if not DATABASE_URL:
        return []
    conn = _conn()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, created_at, entry_type, content, image_url, tags, mood_score, category, title
        FROM diary_entries
        WHERE user_id=%s AND created_at >= now() - interval '%s days'
        ORDER BY created_at ASC
        """,
        (user_id, since_days),
    )
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return [
        {
            "id": r[0], "created_at": r[1].isoformat(), "entry_type": r[2], "content": r[3] or "",
            "image_url": r[4] or "", "tags": (r[5] or "").split(",") if r[5] else [],
            "mood_score": r[6], "category": r[7] or "", "title": r[8] or "",
        }
        for r in rows
    ]


def update_entry_content(entry_id: int, content: str, tags: list = None, mood_score: int = None):
    if not DATABASE_URL:
        return
    with _lock:
        conn = _conn()
        cur = conn.cursor()
        cur.execute(
            "UPDATE diary_entries SET content=%s, tags=%s, mood_score=%s WHERE id=%s",
            (content, ",".join(tags or []), mood_score, entry_id),
        )
        conn.commit()
        cur.close()
        conn.close()


def count_keyword_occurrences(user_id: str, keyword: str, since_days: int) -> int:
    if not DATABASE_URL:
        return 0
    conn = _conn()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT COUNT(*) FROM diary_entries
        WHERE user_id=%s AND created_at >= now() - interval '%s days' AND content ILIKE %s
        """,
        (user_id, since_days, f"%{keyword}%"),
    )
    n = cur.fetchone()[0]
    cur.close()
    conn.close()
    return n


def _query(sql: str, args: tuple, write: bool = False) -> list:
    if not DATABASE_URL:
        return []
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute(sql, args)
        rows = cur.fetchall()
        if write:
            conn.commit()
        cur.close()
        return rows
    finally:
        conn.close()


def get_entry(user_id: str, entry_id: int):
    """一定同時比對記事本 key，按鈕資料不能拿到別本的紀錄。"""
    rows = _query("SELECT id, created_at, entry_type, content, image_url, category, title FROM diary_entries "
                  "WHERE id=%s AND user_id=%s", (entry_id, user_id))
    if not rows:
        return None
    r = rows[0]
    return {"id": r[0], "created_at": r[1].isoformat(), "entry_type": r[2], "content": r[3] or "",
            "image_url": r[4] or "", "category": r[5] or "", "title": r[6] or "", "tags": [], "mood_score": None}


def set_category(user_id: str, entry_id: int, category: str) -> bool:
    return bool(_query("UPDATE diary_entries SET category=%s WHERE id=%s AND user_id=%s RETURNING id",
                       (category, entry_id, user_id), write=True))


def count_by_category(user_id: str) -> dict:
    rows = _query("SELECT COALESCE(NULLIF(category,''),'未分類'), COUNT(*) FROM diary_entries WHERE user_id=%s GROUP BY 1", (user_id,))
    return dict(rows)


def list_by_category(user_id: str, category: str, limit: int = 10) -> list:
    rows = _query("SELECT id, created_at, title, content FROM diary_entries "
                  "WHERE user_id=%s AND COALESCE(NULLIF(category,''),'未分類')=%s ORDER BY created_at DESC LIMIT %s",
                  (user_id, category, limit))
    return [{"id": r[0], "created_at": r[1], "title": r[2] or "", "content": r[3] or ""} for r in rows]


def get_distinct_user_ids():
    if not DATABASE_URL:
        return []
    conn = _conn()
    cur = conn.cursor()
    cur.execute("SELECT DISTINCT user_id FROM diary_entries")
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return [r[0] for r in rows]


def get_key_summary():
    """每個記事本(個人/群組) key 的筆數與最新紀錄時間，給總覽頁用。"""
    if not DATABASE_URL:
        return []
    conn = _conn()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT user_id, COUNT(*), MAX(created_at)
        FROM diary_entries
        GROUP BY user_id
        ORDER BY MAX(created_at) DESC
        """
    )
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return [{"key": r[0], "count": r[1], "last_at": r[2].isoformat()} for r in rows]


# ── 問答佇列：雲端收問題，家裡主機用訂閱額度回答 ──
def add_question(user_id: str, question: str, kind: str = "ask"):
    """kind：ask＝從筆記找答案；chat＝即時對話（只開給老闆）。"""
    rows = _query("INSERT INTO ask_queue (user_id, question, kind) VALUES (%s,%s,%s) RETURNING id", (user_id, question, kind), write=True)
    return rows[0][0] if rows else None


def pending_questions(limit: int = 5) -> list:
    rows = _query("SELECT id, user_id, question, created_at, kind FROM ask_queue WHERE status='pending' ORDER BY id LIMIT %s", (limit,))
    return [{"id": r[0], "user_id": r[1], "question": r[2], "created_at": r[3].isoformat(), "kind": r[4]} for r in rows]


def chat_history(user_id: str, before_id: int, hours: int = 3, limit: int = 8) -> list:
    """「聊：」最近幾輪對話，讓家裡主機接得上前面在講什麼。"""
    rows = _query("SELECT question, answer FROM ask_queue WHERE user_id=%s AND kind='chat' AND status='done' AND id<%s "
                  "AND created_at >= now() - make_interval(hours => %s) ORDER BY id DESC LIMIT %s", (user_id, before_id, hours, limit))
    return [{"q": r[0], "a": r[1] or ""} for r in reversed(rows)]


def finish_question(qid: int, answer: str = ""):
    """回傳 user_id；已處理過或不存在回傳 None（避免重複推播）。"""
    rows = _query("UPDATE ask_queue SET status='done', answered_at=now(), answer=%s WHERE id=%s AND status='pending' RETURNING user_id",
                  (answer[:4800], qid), write=True)
    return rows[0][0] if rows else None
