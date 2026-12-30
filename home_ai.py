"""AI 呼叫的共用出口：交給家裡主機用 Claude／ChatGPT 帳號額度跑，不花付費 API（老闆 2026-12-30）。

原本直接打 api.anthropic.com、api.openai.com 的地方改用這裡的 urlopen()／post()，回傳格式和原 API 一樣，呼叫端不用改。
家裡主機（D:\\AI\\home-ai\\worker.py）來 /api/home-ai/next 領工作、/api/home-ai/done 交回。
排隊只放在記憶體（gunicorn 單一 worker）；重新部署會清空，等待中的那筆會回報失敗，再按一次即可。
家裡電腦沒開、額度用完：直接回報失敗，不會自動改走付費 API。要切回付費 API：環境變數 HOME_AI_BACKEND=api。
同一份檔案也放在 life-diary-bot，改了兩邊要一起改。
"""
import base64, io, json, os, threading, time, urllib.error, urllib.request, uuid

from flask import Blueprint, jsonify, request

ONLINE_SECONDS = 45                       # 這麼久沒來領工作，就當家裡電腦沒開
MIN_WAIT = {"claude": 120, "image": 480}  # 家裡跑比直接打 API 慢，原本的逾時太短，最少等這麼久
DAILY = {"claude": int(os.getenv("HOME_AI_DAILY_CLAUDE", "400")), "image": int(os.getenv("HOME_AI_DAILY_IMAGE", "80"))}   # 防程式出錯耗光額度

_cv = threading.Condition()
_jobs = {}                                # id -> {kind, body, state, at, result, error}
_worker = {"seen": 0.0, "job_at": 0.0}
_count = {"day": "", "claude": 0, "image": 0}


class HomeAIError(RuntimeError):
    pass


def use_api():
    return os.getenv("HOME_AI_BACKEND", "home").strip().lower() == "api"


def key(name):
    """給「沒設金鑰就停用功能」的判斷用：走帳號額度時不需要真的金鑰。"""
    return os.getenv(name, "") or ("" if use_api() else "home-worker")


def online():
    return time.time() - _worker["seen"] < ONLINE_SECONDS


def _run(kind, body, timeout):
    if not online():
        raise HomeAIError("家裡電腦沒開或沒連上，AI 先不能用（走帳號額度，不走付費 API）")
    limit, day, jid = max(float(timeout or 0), MIN_WAIT[kind]), time.strftime("%Y%m%d", time.gmtime(time.time() + 8 * 3600)), uuid.uuid4().hex
    with _cv:
        if _count["day"] != day:
            _count.update(day=day, claude=0, image=0)
        if _count[kind] >= DAILY[kind]:
            raise HomeAIError(f"今天的 AI 次數已到上限（{DAILY[kind]} 次），明天再用")
        _count[kind] += 1
        job = _jobs[jid] = {"kind": kind, "body": body, "state": "queued", "at": time.time()}
        _cv.notify_all()
        try:
            if not _cv.wait_for(lambda: job["state"] in ("done", "failed"), timeout=limit):
                raise HomeAIError("家裡電腦太久沒回覆，請再試一次")
        finally:
            _jobs.pop(jid, None)
    if job["state"] == "failed":
        raise HomeAIError(job["error"])
    return job["result"]


def claude(body, timeout=120):
    """body 和 Messages API 相同，回傳也相同（content／usage／stop_reason）。"""
    return _run("claude", {k: body[k] for k in ("model", "max_tokens", "system", "messages", "output_config") if k in body}, timeout)


def image(prompt, images=(), size="1024x1024", timeout=300):
    """images：[bytes] 參考圖。回傳 PNG bytes。"""
    r = _run("image", {"prompt": prompt, "size": size, "images": [base64.b64encode(b).decode() for b in images]}, timeout)
    return base64.b64decode(r["b64_json"])


# ── 和原本 HTTP 呼叫同形狀的替身 ──────────────────────────
def urlopen(req, timeout=120):
    """取代 urllib.request.urlopen(打 Anthropic 的 Request)。"""
    if use_api():
        return urllib.request.urlopen(req, timeout=timeout)
    try:
        return io.BytesIO(json.dumps(claude(json.loads(req.data), timeout)).encode())
    except HomeAIError as e:
        raise urllib.error.HTTPError(req.full_url, 503, str(e), None, io.BytesIO(json.dumps({"error": {"message": str(e)}}, ensure_ascii=False).encode()))


class _Resp:
    def __init__(self, status, data):
        self.status_code, self._data, self.text = status, data, "" if status == 200 else data["error"]["message"]

    def json(self):
        return self._data


def _files(files):
    out = []
    for _, f in (files.items() if isinstance(files, dict) else files or []):
        b = f[1] if isinstance(f, (tuple, list)) else f
        out.append(b.read() if hasattr(b, "read") else b)
    return out


def post(url, headers=None, json=None, data=None, files=None, timeout=120):
    """取代 requests.post(打 Anthropic 或 OpenAI 圖片)。"""
    if use_api():
        import requests
        return requests.post(url, headers=headers, json=json, data=data, files=files, timeout=timeout)
    d = json or data or {}
    try:
        if "anthropic" in url:
            return _Resp(200, claude(d, timeout))
        refs, n = _files(files), max(1, min(int(d.get("n") or 1), 4))
        imgs = [image(d["prompt"], refs, d.get("size") or "1024x1024", timeout) for _ in range(n)]
        return _Resp(200, {"data": [{"b64_json": base64.b64encode(b).decode()} for b in imgs], "usage": {}})
    except HomeAIError as e:
        return _Resp(503, {"error": {"message": str(e)}})


# ── 家裡主機用的兩個入口 ──────────────────────────────────
def make_blueprint(auth_ok):
    bp = Blueprint("home_ai", __name__)

    @bp.route("/api/home-ai/next", methods=["POST"])
    def home_ai_next():
        if not auth_ok():
            return jsonify({"error": "unauthorized"}), 403
        d = request.get_json(silent=True) or {}
        kinds, wait = d.get("kinds") or ["claude", "image"], min(float(d.get("wait") or 0), 25)
        pick = lambda: next((k for k, j in _jobs.items() if j["state"] == "queued" and j["kind"] in kinds), None)
        with _cv:
            _worker["seen"] = time.time()
            jid = pick() or (wait and _cv.wait_for(pick, timeout=wait)) or None
            _worker["seen"] = now = time.time()
            if not jid:
                return jsonify({"job": None, "fast": now - _worker["job_at"] < 180})
            _worker["job_at"] = now
            j = _jobs[jid]
            j["state"], body = "working", j.pop("body")
            return jsonify({"job": {"id": jid, "kind": j["kind"], "body": body}})

    @bp.route("/api/home-ai/done", methods=["POST"])
    def home_ai_done():
        if not auth_ok():
            return jsonify({"error": "unauthorized"}), 403
        d = request.get_json(silent=True) or {}
        with _cv:
            _worker["seen"] = time.time()
            j = _jobs.get(str(d.get("id")))
            if not j or j["state"] != "working":
                return jsonify({"ok": False})
            if d.get("result"):
                j.update(state="done", result=d["result"])
            else:
                j.update(state="failed", error=str(d.get("error") or "沒有產生結果")[:300])
            _cv.notify_all()
        return jsonify({"ok": True})

    @bp.route("/api/home-ai/status", methods=["GET"])
    def home_ai_status():
        if not auth_ok():
            return jsonify({"error": "unauthorized"}), 403
        with _cv:
            return jsonify({"backend": "api" if use_api() else "home", "online": online(), "waiting": len(_jobs), "today": dict(_count), "limit": DAILY})

    return bp
