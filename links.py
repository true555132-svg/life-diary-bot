"""紀錄裡的網址：抓網頁標題和摘要，復盤時才看得出是什麼。抓不到就維持原樣。"""
import html, ipaddress, re, socket, urllib.request
from urllib.parse import urlparse

URL = re.compile(r"https?://[^\s<>\"'，。、）)】]+")
MARK = "〔網頁："


def _public(url: str) -> bool:
    """只抓外網，避免有人貼內部位址讓伺服器去讀。"""
    try:
        host = urlparse(url).hostname
        return bool(host) and all(ipaddress.ip_address(a[4][0]).is_global for a in socket.getaddrinfo(host, None))
    except (OSError, ValueError):
        return False


class _Safe(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, newurl) if _public(newurl) else None


def _meta(page: str, *names: str) -> str:
    for n in names:
        for tag in re.findall(r"<meta\b[^>]*>", page, re.I):
            if re.search(r"""(?:property|name)=["']%s["']""" % re.escape(n), tag, re.I):
                m = re.search(r"""content=(["'])(.*?)\1""", tag, re.I | re.S)
                if m and m.group(2).strip():
                    return m.group(2)
    return ""


def summary(url: str) -> str:
    if not _public(url):
        return ""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; LinkPreview/1.0)"})
        with urllib.request.build_opener(_Safe).open(req, timeout=6) as r:
            if "html" not in r.headers.get("Content-Type", ""):
                return ""
            page = r.read(300_000).decode(r.headers.get_content_charset() or "utf-8", "replace")
    except Exception:
        return ""
    t = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
    title = _meta(page, "og:title") or (t.group(1) if t else "")
    desc = _meta(page, "og:description", "description")
    return " ".join(html.unescape(f"{title} {desc}").split())[:300]


def enrich(text: str) -> str:
    """回傳加上網頁摘要的文字；沒有網址、抓過了或抓不到就原樣回傳。"""
    if MARK in text:
        return text
    found = [s for s in (summary(u) for u in URL.findall(text)[:3]) if s]
    return text + "".join(f"\n{MARK}{s}〕" for s in found)
