#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
视频分享 v1.39 - 自拍视频家庭分享
DD 部署, 端口 8090, PWA, 成员制, 迁移菜单
只依赖 Flask, 无数据库, 视频+配置都在 data/ 目录里, 方便整包迁移.
新视频提醒: Web Push + 角标, 要 HTTPS (Cloudflare Tunnel) 才能用.
"""
import os, io, json, hashlib, tarfile, shutil, subprocess, time, uuid, re, threading, base64
from datetime import datetime, timedelta, timezone
from urllib.parse import quote as urlquote
from flask import Flask, request, session, redirect, url_for, send_file, send_from_directory, jsonify, render_template_string, abort

BASE = os.path.dirname(os.path.abspath(__file__))
HOME = os.environ.get("VIDEO_SHARE_HOME", BASE)
DATA = os.path.join(HOME, "data")
VIDEOS_DIR = os.path.join(DATA, "videos")
THUMBS_DIR = os.path.join(DATA, "thumbs")
CONFIG_PATH = os.path.join(DATA, "config.json")
VIDEOS_JSON = os.path.join(DATA, "videos.json")
WATCHLOG_JSON = os.path.join(DATA, "watchlog.json")
os.makedirs(VIDEOS_DIR, exist_ok=True)
os.makedirs(THUMBS_DIR, exist_ok=True)

# 网页上显示的版本号从 VERSION 文件读, 跟菜单/升级用的同一个文件, 不会再出现网页版和菜单版不一致
def _app_version():
    try:
        with open(os.path.join(BASE, "VERSION"), encoding="utf-8") as f:
            v = f.read().strip()
            if v:
                return v
    except Exception:
        pass
    return "v1.39"

VERSION = _app_version()
PORT = 8090
ALLOWED_EXT = {".mp4", ".mov", ".webm", ".m4v", ".mkv", ".heic", ".heif"}
# 图片 (HEIC 转出来的 JPEG) 在播放页按照片显示, 不走视频播放器
IMAGE_EXT = {".jpg", ".jpeg"}
# 分片上传: 每片 5MB (隧道单请求 100MB 上限碰不到, 大文件也能传)
CHUNK_SIZE = 5 * 1024 * 1024
TMP_DIR = os.path.join(DATA, "tmp")

app = Flask(__name__, static_folder=os.path.join(BASE, "static"))

# UUID 前缀: 登录地址是 /<uuid>/... , 没有正确 UUID 的访问一律返回空白 404, 不暴露登录页.
class SecretMiddleware:
    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app
    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "/") or "/"
        cfg = load_config()
        if not cfg.get("setup_done") or not cfg.get("path_uuid"):
            return self.wsgi_app(environ, start_response)
        secret = cfg["path_uuid"]
        prefix = "/" + secret
        if path == prefix:
            start_response("302 Found", [("Location", prefix + "/"), ("Content-Type", "text/plain")])
            return [b""]
        if path.startswith(prefix + "/"):
            environ["PATH_INFO"] = path[len(prefix):] or "/"
            environ["SCRIPT_NAME"] = (environ.get("SCRIPT_NAME", "") or "") + prefix
            environ["FAMILY_SECRET"] = secret
            return self.wsgi_app(environ, start_response)
        start_response("404 Not Found", [("Content-Type", "text/plain; charset=utf-8")])
        return [b"404 Not Found"]

app.wsgi_app = SecretMiddleware(app.wsgi_app)

@app.after_request
def _rewrite_secret_prefix(resp):
    try:
        secret = request.environ.get("FAMILY_SECRET", "")
        if not secret:
            return resp
        prefix = "/" + secret
        loc = resp.headers.get("Location")
        if loc and loc.startswith("/") and not loc.startswith(prefix + "/") and loc != prefix:
            _m = UUID_RE.match(loc[1:].split("/")[0]) if len(loc) > 1 else None
            if not _m:
                resp.headers["Location"] = prefix + loc
        if resp.mimetype == "text/html" and resp.status_code == 200:
            data = resp.get_data()
            import re as _re
            def _add(m):
                attr, path = m.group(1), m.group(2)
                first = path.decode("utf-8", "ignore").lstrip("/").split("/")[0]
                if UUID_RE.match(first):
                    return m.group(0)
                return attr + b'="' + prefix.encode() + path + b'"'
            data = _re.sub(rb'(href|src|action)="([^"]*)"', lambda m: _add(m) if m.group(2).startswith(b"/") and not m.group(2).startswith(prefix.encode() + b"/") else m.group(0), data)
            data = data.replace(b"'/sw.js'", ("'" + prefix + "/sw.js'").encode())
            resp.set_data(data)
    except Exception:
        pass
    return resp

def sha(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()

def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                c = json.load(f)
        except Exception:
            c = {}
    else:
        c = {}
    c.setdefault("site_name", "视频分享")
    c.setdefault("family_hash", "")
    c.setdefault("admin_hash", "")
    c.setdefault("members", [])
    c.setdefault("members_enabled", False)
    c.setdefault("allow_download", True)
    c.setdefault("port", PORT)
    c.setdefault("domain", "")
    c.setdefault("setup_done", False)
    c.setdefault("path_uuid", "")
    c.setdefault("vapid_public", "")
    c.setdefault("vapid_private", "")
    c.setdefault("push_subs", {})
    c.setdefault("seen", {})
    return c

def save_config(c):
    os.makedirs(DATA, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except Exception:
        pass

def load_videos():
    if os.path.exists(VIDEOS_JSON):
        try:
            with open(VIDEOS_JSON, "r", encoding="utf-8") as f:
                vs = json.load(f)
            return [ensure_visible_to(ensure_tag(v)) for v in vs]
        except Exception:
            return []
    return []

def save_videos(v):
    tmp = VIDEOS_JSON + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(v, f, ensure_ascii=False, indent=2)
    os.replace(tmp, VIDEOS_JSON)

def load_watchlog():
    # 观看日志: {成员名: {视频 id: {watched 累计看的秒数, position 看到的最远秒数,
    # duration 视频总秒数, finished 是否看完, last 最后看的时间 "YYYY-MM-DD HH:MM"}}}
    # 删人不删记录, 重建同名自动恢复; 改名跟着走 (见 admin_members 的 rename).
    if os.path.exists(WATCHLOG_JSON):
        try:
            with open(WATCHLOG_JSON, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_watchlog(w):
    # 防呆: 正在存的是空字典、但磁盘上已有非空日志时, 不覆盖 (防止一次读坏就把整本日志清空).
    # 应用里从来没有“清空日志”的操作, 日志只增不减; 真要清空只能走卸载时删 data/.
    try:
        if not w and os.path.exists(WATCHLOG_JSON) and os.path.getsize(WATCHLOG_JSON) > 2:
            return
    except Exception:
        pass
    tmp = WATCHLOG_JSON + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(w, f, ensure_ascii=False, indent=2)
    os.replace(tmp, WATCHLOG_JSON)

# 所有显示给用户看的时间都固定用北京时间 (UTC+8), 不管服务器在哪个时区.
# DD 服务器是 UTC, 直接用 datetime.now() 会比北京时间慢 8 小时, 看着像美国时间.
BEIJING_TZ = timezone(timedelta(hours=8))
def beijing_now():
    return datetime.now(timezone.utc).astimezone(BEIJING_TZ)

def migrate_tz_once():
    # 一次性迁移: v1.28 之前存的时间都是服务器本地时间 (DD 是 UTC),
    # 升到 v1.28 后统一改成北京时间, 已存的 +8 小时转过去, 只转一次 (config 里记个旗).
    # 新存的时间直接就是北京时间, 不用再转.
    try:
        cfg = load_config()
    except Exception:
        return
    if cfg.get("tz_beijing_migrated"):
        return
    def shift(ts):
        try:
            d = datetime.strptime(ts, "%Y-%m-%d %H:%M")
        except Exception:
            return ts
        return (d + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")
    try:
        vs = load_videos()
        for v in vs:
            if v.get("created"):
                v["created"] = shift(v["created"])
        save_videos(vs)
    except Exception:
        pass
    try:
        wl = load_watchlog()
        for _m, recs in wl.items():
            for _vid, rec in recs.items():
                if rec.get("last"):
                    rec["last"] = shift(rec["last"])
        save_watchlog(wl)
    except Exception:
        pass
    try:
        cfg["tz_beijing_migrated"] = True
        save_config(cfg)
    except Exception:
        pass

def _fmt_watch(s):
    # 累计观看秒数 -> "1小时5分" / "2分钟" / "30秒"
    s = int(s)
    if s < 60:
        return f"{s}秒"
    m, sec = divmod(s, 60)
    if m < 60:
        return f"{m}分钟" if sec == 0 else f"{m}分{sec}秒"
    h, m = divmod(m, 60)
    return f"{h}小时{m}分" if m else f"{h}小时"

def newest_first(vs):
    # 按上传时间倒序 (最新在前); 同一分钟内按原来顺序的后者 (后传的) 在前.
    # created 是 "YYYY-MM-DD HH:MM" 字符串, 字典序就是时间序.
    return [v for _, v in sorted(enumerate(vs), key=lambda p: (p[1].get("created", ""), p[0]), reverse=True)]

# 连续播放 (v1.34): 上下集检测与排序. (v1.37: 再加字母 ABC / 数字 123 序号)
# 序号标记只认这几种, 避免把普通词误认成序号:
# 裸标记 (没括号) 一般只在末尾: 旅游A、旅游1、旅游上 (前面是中文/空格/横线/下划线/括号/开头, 后面就是结尾).
# 括号里的标记 (任何位置都认): 旅游（A）北京、（上）旅游、旅游（1）.
# 放在文件名中间的, 大多数会加（ ）, 所以中间不加括号的裸标记不认 (如“旅游A北京”“旅游1北京”不算序号).
# 上集/中集/下集、第 N 集 (任何位置都认, 结构清楚不会误认).
# 上/中/下在末尾时, 后面不能是常见词的续字 (上午/下午/上下/上面/下面/上海/中国/中间/中心/中文/中央/下载/下棋/下雨/上车/下车/上课/下课/上班/下班/上网/上学/上台),
# 前面也不能是上/中/下 (如“上下”不算); “NBA”“ABC”这种字母连着字母的不算.
_PART_RE = re.compile(
    r'[（(]\s*([上中下])\s*[)）]|([上中下])集'
    r'|(?<=[\u4e00-\u9fff\s\-_（(])(?<![上中下])([上中下])(?![午下面海车课班网学台国间心文央载棋雨])\s*$'
)
_PART_RANK = {"上": 0, "中": 1, "下": 2}
_LETTER_RE = re.compile(
    r'[（(]\s*([A-Za-z])\s*[)）]'
    r'|(?<=[\u4e00-\u9fff\s\-_（(])([A-Za-z])\s*$'
    r'|^([A-Za-z])\s*$'
)
_NUM_RE = re.compile(
    r'[（(]\s*(\d+)\s*[)）]|第(\d+)集'
    r'|(?<=[\u4e00-\u9fff\s\-_（(])(\d+)\s*$'
    r'|^(\d+)\s*$'
)
def _seq_key(title):
    """同一视频各集的排序键. 返回 (类型, 值), 类型越小越先; 没标记的排最前 (-1).
    类型: 0=上/中/下, 1=字母 A-Z, 2=数字; 同组里一般只有一种标记, 混用时按这个顺序排."""
    t = title or ""
    m = _PART_RE.search(t)
    if m:
        ch = next((g for g in m.groups() if g), None)
        return (0, _PART_RANK.get(ch, 0))
    m = _LETTER_RE.search(t)
    if m:
        ch = next((g for g in m.groups() if g), None)
        return (1, ord(ch.upper()) - ord("A"))
    m = _NUM_RE.search(t)
    if m:
        num = next((g for g in m.groups() if g), None)
        return (2, int(num))
    return (-1, 0)
def _part_rank(title):
    r = _seq_key(title)
    return r[1] if r[0] == 0 else None
def _base_title(title):
    # 去掉序号标记 (上/中/下、字母、数字), 得到同一视频的“底名”, 用来把各集归成一组.
    t = title or ""
    t = _PART_RE.sub("", t)
    t = _LETTER_RE.sub("", t)
    t = _NUM_RE.sub("", t)
    t = re.sub(r'[（(]\s*[)）]', "", t)
    return t.strip()
def _order_playlist(videos, sel_order=None):
    """连续播放排序, 返回排好序的视频列表.
    videos: 已按可见性过滤的视频 (只要视频, 不要照片).
    sel_order: {vid: 勾选序号} (手动选片时传, 先勾的序号小); 不传则组间按最新在前.
    规则 (用户确认): 先按底名把同名视频归成一组; 组和组之间按勾选顺序 (没传 sel_order 就按最新在前);
    组内按序号排: 上->中->下, 或字母 A->B->C (不分大小写), 或数字 1->2->3 (勾选顺序在组里不算数);
    没序号标记的视频自己一组.
    """
    from collections import OrderedDict
    groups = OrderedDict()
    for v in videos:
        groups.setdefault(_base_title(v.get("title", "")), []).append(v)
    def group_key(item):
        _, vs = item
        if sel_order is not None:
            return min(sel_order.get(v["id"], 1 << 30) for v in vs)
        return max(v.get("created", "") for v in vs)
    ordered = sorted(groups.items(), key=group_key, reverse=(sel_order is None))
    out = []
    for _, vs in ordered:
        out.extend(sorted(vs, key=lambda v: _seq_key(v.get("title", ""))))
    return out

def fmt_size(n):
    n = int(n)
    for u in ["B", "KB", "MB", "GB"]:
        if n < 1024 or u == "GB":
            return f"{n:.1f} {u}" if u != "B" else f"{n} B"
        n /= 1024.0
    return f"{n:.1f} GB"

def fmt_dur(s):
    if not s:
        return ""
    s = int(s)
    m, sec = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"

def dur_label(v):
    # 照片没有时长, 列表里显示"照片"而不是空的时长
    return "照片" if v.get("kind") == "photo" else fmt_dur(v.get("duration"))

GENERAL_TAG = "大类"

def load_tags():
    return load_config().get("tags", [])

def ensure_tag(v):
    if not v.get("tag"):
        v["tag"] = GENERAL_TAG
    return v

def disk_info():
    try:
        st = shutil.disk_usage(DATA)
        return {"total": fmt_size(st.total), "free": fmt_size(st.free), "used": fmt_size(st.used)}
    except Exception:
        return {"total": "-", "free": "-", "used": "-"}

def probe(path):
    dur = 0
    try:
        r = subprocess.run(["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                            "-of", "csv=p=0", path], capture_output=True, text=True, timeout=20)
        dur = int(float(r.stdout.strip() or 0))
    except Exception:
        dur = 0
    return dur

def _probe_seconds(path):
    # 读视频总时长 (秒, 浮点); 读不出返回 None (文件损坏/格式不对). 供上传验时长用.
    try:
        r = subprocess.run(["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                            "-of", "csv=p=0", path], capture_output=True, text=True, timeout=20)
        v = float(r.stdout.strip() or 0)
        return v if v > 0 else None
    except Exception:
        return None

def make_thumb(path, thumb):
    try:
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", "1", "-i", path,
                        "-vframes", "1", "-vf", "scale=640:-1", thumb], timeout=30, check=False)
        return os.path.exists(thumb) and os.path.getsize(thumb) > 0
    except Exception:
        return False

def convert_mov_to_mp4(path):
    """MOV 转 MP4 (H.264 + AAC, faststart, 浏览器都能播). 成功返回新路径, 失败返回 None (保留原 MOV)."""
    out = os.path.splitext(path)[0] + ".mp4"
    try:
        r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", path,
                            "-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart", out],
                           timeout=600, check=False)
        if r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0:
            try:
                os.remove(path)
            except Exception:
                pass
            return out
    except Exception:
        pass
    return None

def ensure_faststart(path):
    """MP4 加 faststart (moov 移到文件头, 不重新编码, 只是重混).
    手机直出的 MP4 的 moov 在文件尾, 浏览器要下完大半个文件才能读到时长/开始播,
    在慢线路上就是"半天打不开". 加了 faststart 后浏览器读完文件头就能开播.
    成功返回 True (已就地替换), 失败返回 False (保留原文件)."""
    if not path.lower().endswith(".mp4"):
        return False
    out = os.path.splitext(path)[0] + ".faststart.mp4"
    try:
        r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", path,
                            "-c", "copy", "-movflags", "+faststart", out],
                           timeout=600, check=False)
        if r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0:
            os.replace(out, path)
            return True
    except Exception:
        pass
    try:
        if os.path.exists(out):
            os.remove(out)
    except Exception:
        pass
    return False

def convert_heic_to_jpg(path):
    """HEIC/HEIF 转 JPEG (Pillow + pillow-heif). 成功返回新路径, 失败返回 None."""
    out = os.path.splitext(path)[0] + ".jpg"
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
        from PIL import Image
        im = Image.open(path)
        im = im.convert("RGB")
        im.save(out, "JPEG", quality=90)
        if os.path.exists(out) and os.path.getsize(out) > 0:
            try:
                os.remove(path)
            except Exception:
                pass
            return out
    except Exception:
        pass
    return None

def make_photo_thumb(jpg_path, thumb):
    """照片缩略图: 用 Pillow 缩到 640 宽; Pillow 不可用就直接复制原图当封面."""
    try:
        from PIL import Image
        im = Image.open(jpg_path)
        im = im.convert("RGB")
        w, h = im.size
        if w > 640:
            im = im.resize((640, int(h * 640 / w)), Image.LANCZOS)
        im.save(thumb, "JPEG", quality=85)
        return os.path.exists(thumb) and os.path.getsize(thumb) > 0
    except Exception:
        try:
            shutil.copyfile(jpg_path, thumb)
            return os.path.exists(thumb) and os.path.getsize(thumb) > 0
        except Exception:
            return False

def process_upload_file(path, orig_filename, title, tag, vis_list):
    """上传后的统一处理: 转码 (MOV->MP4 / HEIC->JPEG) -> 封面 -> 建视频记录 -> 推送提醒.
    返回 (vid, error); 成功时 error 为空."""
    ext = os.path.splitext(orig_filename)[1].lower()
    kind = "photo" if ext in (".heic", ".heif") else "video"
    if ext == ".mov":
        new_path = convert_mov_to_mp4(path)
        if new_path:
            path = new_path
            ext = ".mp4"
    elif ext in (".heic", ".heif"):
        new_path = convert_heic_to_jpg(path)
        if not new_path:
            try:
                os.remove(path)
            except Exception:
                pass
            return None, "HEIC 转 JPEG 失败 (服务器缺 Pillow/pillow-heif), 先在手机相册里把这张照片导出成 JPEG 再传。"
        path = new_path
        ext = ".jpg"
    elif ext == ".mp4":
        # 手机直出的 MP4 的 moov 在文件尾, 浏览器要下完大半个文件才能开播;
        # MOV 转出来的已经带 faststart, 这里只处理直接传的 MP4
        ensure_faststart(path)
    vid = uuid.uuid4().hex[:12]
    fname = vid + ext
    final = os.path.join(VIDEOS_DIR, fname)
    try:
        os.rename(path, final)
    except Exception:
        try:
            shutil.move(path, final)
        except Exception as e:
            return None, f"保存文件失败: {e}"
    path = final
    thumb_name = vid + ".jpg"
    if kind == "photo":
        has_thumb = make_photo_thumb(path, os.path.join(THUMBS_DIR, thumb_name))
        duration = 0
    else:
        has_thumb = make_thumb(path, os.path.join(THUMBS_DIR, thumb_name))
        duration = probe(path)
    _title = title or os.path.splitext(orig_filename)[0]
    _tag = tag or GENERAL_TAG
    if _tag != GENERAL_TAG:
        _cfg = load_config()
        _tags = _cfg.get("tags", [])
        if _tag not in _tags:
            _tags.append(_tag)
            _cfg["tags"] = _tags
            save_config(_cfg)
    v = {"id": vid, "title": _title, "tag": _tag, "filename": fname,
         "size": os.path.getsize(path), "duration": duration,
         "created": beijing_now().strftime("%Y-%m-%d %H:%M"), "thumb": thumb_name if has_thumb else "",
         "visible_to": [x for x in (vis_list or []) if x in member_names()],
         "kind": kind}
    vs = load_videos()
    vs.append(v)
    save_videos(vs)
    _vt = v.get("visible_to") or []
    if _vt:
        notify_new_video(vid, _title, _vt)
    return vid, ""

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

def normalize_uuid(s):
    s = (s or "").strip().lower()
    if len(s) == 32 and all(ch in "0123456789abcdef" for ch in s):
        s = f"{s[:8]}-{s[8:12]}-{s[12:16]}-{s[16:20]}-{s[20:]}"
    return s if UUID_RE.match(s or "") else None

def secret_prefix():
    cfg = load_config()
    if cfg.get("setup_done") and cfg.get("path_uuid"):
        return "/" + cfg["path_uuid"]
    return ""

def _cast_sig(vid, exp):
    # 投屏签名: HMAC(secret, vid|exp), 电视/Chromecast 那头不用登录也能拉视频, 10 分钟有效.
    # secret 只在服务端, 链接猜不出来, 过期就失效, 风险只限一个视频、十分钟.
    import hmac as _hmac
    key = (load_config().get("secret") or "").encode()
    return _hmac.new(key, f"{vid}|{exp}".encode(), hashlib.sha256).hexdigest()

def need_setup():
    return not load_config().get("setup_done")

def role():
    return session.get("role", "")

def require_login():
    if need_setup():
        return "setup"
    if not role():
        return "login"
    return ""

def _tok(kind, key):
    return sha(kind + ":" + key)

def valid_session():
    # 每次请求都拿磁盘上的最新配置验一次: 管理员删人、改密码后, 旧登录立刻失效.
    cfg = load_config()
    r = session.get("role", "")
    if r == "admin":
        return session.get("tok") == _tok("admin", cfg.get("admin_hash", ""))
    if r == "member":
        name = session.get("user", "")
        for m in cfg.get("members", []):
            if m.get("name") == name:
                return session.get("tok") == _tok(name, m.get("pass_hash", ""))
        return False
    if r == "viewer":
        # 旧的家人密码: 只要建过成员就永久停用, 防止踢完人之后通用密码又活过来.
        if cfg.get("members_enabled"):
            return False
        return session.get("tok") == _tok("family", cfg.get("family_hash", ""))
    return False

@app.before_request
def _check_session():
    if not session.get("role"):
        return None
    p = request.path
    if p in ("/login", "/login/admin", "/logout", "/setup", "/health", "/manifest.json", "/sw.js") or p.startswith("/static/"):
        return None
    if not valid_session():
        session.clear()
        if p.startswith("/api/"):
            return jsonify({"ok": False, "error": "login"}), 401
        return redirect("/login?next=" + p)
    # 登录一次管 180 天: 老的登录还是浏览器一关就掉, 这里顺手把它升成长期, 不用再登一次
    if not session.permanent:
        session.permanent = True
    return None

def can_view(v):
    # 管理员和旧家人密码(过渡期)能看全部; 成员只能看明确指定给自己的, 没勾谁都看不见.
    r = role()
    if r in ("admin", "viewer"):
        return True
    if r == "member":
        return session.get("user") in (v.get("visible_to") or [])
    return False

def ensure_visible_to(v):
    if not isinstance(v.get("visible_to"), list):
        v["visible_to"] = []
    return v

def member_names():
    return [m.get("name", "") for m in load_config().get("members", []) if m.get("name")]

def vis_label(v):
    vt = v.get("visible_to") or []
    return "仅管理员可见" if not vt else "仅：" + "、".join(vt)

# ---------- 新视频提醒 (Web Push + 角标) ----------
# 流程: 成员在首页点"开启提醒" -> 浏览器要通知权限 -> 订阅存到 config.push_subs.
# 管理员上传视频后, 后台线程给每个能看这视频的成员推一条, Service Worker 收到后
# 把角标设成"还没看的视频数", 并弹一条通知. 角标和推送都要 HTTPS 才能用, 所以
# 视频站要走 Cloudflare Tunnel (https 域名), 纯 http://IP:8090 上跑不起来.
def ensure_vapid():
    cfg = load_config()
    if cfg.get("vapid_private") and cfg.get("vapid_public"):
        return cfg
    try:
        from py_vapid import Vapid
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    except Exception:
        return cfg
    v = Vapid()
    v.generate_keys()
    pem = v.private_pem()
    if isinstance(pem, bytes):
        pem = pem.decode()
    raw = v.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    cfg["vapid_private"] = pem
    cfg["vapid_public"] = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    save_config(cfg)
    return cfg

def mark_seen(member, vid):
    if not member:
        return
    cfg = load_config()
    seen = cfg.get("seen") or {}
    lst = seen.get(member, [])
    if vid not in lst:
        lst.append(vid)
        seen[member] = lst[-500:]
        cfg["seen"] = seen
        save_config(cfg)

def unseen_count(member):
    if not member:
        return 0
    cfg = load_config()
    seen = set((cfg.get("seen") or {}).get(member, []))
    return sum(1 for v in load_videos() if member in (v.get("visible_to") or []) and v["id"] not in seen)

def _push_to_member(member, payload):
    cfg = load_config()
    subs = (cfg.get("push_subs") or {}).get(member, [])
    if not subs or not cfg.get("vapid_private"):
        return
    try:
        from pywebpush import webpush, WebPushException
        from py_vapid import Vapid
        _pem = cfg["vapid_private"]
        vapid = Vapid.from_pem(_pem.encode() if isinstance(_pem, str) else _pem)
    except Exception:
        return
    # 注意: claims 字典每次调用都要新建 —— pywebpush 会往里面写 aud (推送端点),
    # 同一个 dict 复用会让第二个设备拿到第一个设备的 aud, 推送服务会拒收.
    dead = []
    for sub in subs:
        try:
            webpush(subscription_info=sub, data=json.dumps(payload, ensure_ascii=False),
                    vapid_private_key=vapid,
                    vapid_claims={"sub": "mailto:admin@" + (cfg.get("domain") or "localhost")})
        except WebPushException as e:
            if e.response is not None and e.response.status_code in (404, 410):
                dead.append(sub)
        except Exception:
            pass
    if dead:
        cfg2 = load_config()
        ps = cfg2.get("push_subs") or {}
        ps[member] = [s for s in ps.get(member, []) if s not in dead]
        cfg2["push_subs"] = ps
        save_config(cfg2)

def notify_new_video(vid, title, members):
    for m in members:
        payload = {"title": "新视频", "body": title, "count": unseen_count(m),
                   "url": secret_prefix() + f"/play/{vid}"}
        threading.Thread(target=_push_to_member, args=(m, payload), daemon=True).start()

def ex_badge(v):
    # 仅对一个人可见, 且这个人已经被删了: 标上那人的名字 + 独享, 比如 张三独享.
    vt = v.get("visible_to") or []
    if len(vt) == 1 and vt[0] not in member_names():
        return f' <span class="tag ex">{vt[0]}独享</span>'
    return ""

# ---------- templates ----------
BASE_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#111827" id="themeColor">
<link rel="manifest" href="/manifest.json">
<link rel="apple-touch-icon" href="/static/icon-192.png">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>{{ title }} - {{ site_name }}</title>
<script>(function(){try{var q=new URLSearchParams(location.search).get('theme');var s=q||localStorage.getItem('fv-theme');var h=new Date().getHours();var t=(s==='light'||s==='dark')?s:((h>=7&&h<18)?'light':'dark');document.documentElement.setAttribute('data-theme',t);if(q){localStorage.setItem('fv-theme',q);}}catch(e){document.documentElement.setAttribute('data-theme','dark');}})();</script>
<link rel="stylesheet" href="/static/style.css?v={{ version }}"></head>
<body><header class="top"><button class="menu-btn" id="menuBtn" type="button" onclick="toggleMenu(event)" aria-label="菜单">☰</button><a class="brand" href="/">▶ {{ site_name }}</a><button class="theme-btn" id="themeBtn" type="button" onclick="toggleTheme()" aria-label="切换深色/浅色">☽</button>
<nav class="navmenu" id="navMenu" style="display:none">{% if is_admin %}<a href="/upload">上传视频</a><a href="/admin">管理</a><a href="/admin/migrate">迁移备份</a>{% endif %}{% if is_login %}<a href="/logout">退出</a>{% endif %}</nav></header>
<main class="wrap">{{ body|safe }}</main>
<footer>{{ site_name }} {{ version }} · 仅家人可见 · 视频存在个人服务器上</footer>
<script>
function applyThemeLabel(){var b=document.getElementById('themeBtn');if(!b)return;var t=document.documentElement.getAttribute('data-theme');b.textContent=(t==='light')?'\u263d':'\u2600';b.title=(t==='light')?'切到晚上模式':'切到白天模式';b.setAttribute('aria-label',b.title);var m=document.getElementById('themeColor');if(m)m.setAttribute('content',t==='light'?'#f3f4f6':'#111827');}
function toggleMenu(e){if(e)e.stopPropagation();var m=document.getElementById('navMenu');if(!m)return;m.style.display=(m.style.display==='block')?'none':'block';}
document.addEventListener('click',function(e){var m=document.getElementById('navMenu');var b=document.getElementById('menuBtn');if(m&&m.style.display==='block'&&e.target!==m&&!m.contains(e.target)&&e.target!==b&&!(b&&b.contains(e.target))){m.style.display='none';}});
function toggleTheme(){var t=document.documentElement.getAttribute('data-theme')==='light'?'dark':'light';document.documentElement.setAttribute('data-theme',t);try{localStorage.setItem('fv-theme',t);}catch(e){}applyThemeLabel();}
function autoTheme(){try{if(localStorage.getItem('fv-theme'))return;var h=new Date().getHours();document.documentElement.setAttribute('data-theme',(h>=7&&h<18)?'light':'dark');applyThemeLabel();}catch(e){}}
applyThemeLabel();setInterval(autoTheme,600000);
if('serviceWorker' in navigator){navigator.serviceWorker.register('sw.js').catch(()=>{});}</script>
{% if is_login %}<script>setInterval(function(){fetch("{{ prefix }}/api/me").then(function(r){if(r.status===401){location.reload();}}).catch(function(){});},10000);</script>{% endif %}
{% if is_member %}<script>
function syncBadge(){if(!('setAppBadge' in navigator))return;fetch("{{ prefix }}/api/unseen").then(function(r){return r.json();}).then(function(d){var n=d.count||0;if(n>0){navigator.setAppBadge(n).catch(function(){});}else if('clearAppBadge' in navigator){navigator.clearAppBadge().catch(function(){});}}).catch(function(){});}
syncBadge();
</script>{% endif %}
</body></html>"""

# 成员首页的"新视频提醒"卡片: 只在成员首页显示. __PREFIX__ 由 home() 换成实际的 UUID 前缀.
# 浏览器不支持 Push 就不显示卡片; 点开启会先要通知权限, 再订阅并把订阅发给服务器.
PUSH_CARD_HTML = """<div class="card" id="pushCard"><div style="display:flex;justify-content:space-between;align-items:center"><b id="pushLabel" style="cursor:pointer">新视频提醒</b><div class="tswitch" id="pushSwitch"><div class="tknob" id="pushKnob"></div></div></div>
<p class="muted small" id="pushState" style="display:none;margin:10px 0 0">管理员上传新视频后，主屏幕图标上会出现数字提醒。</p></div>
<script>(function(){
var card=document.getElementById('pushCard');
if(!card) return;
var state=document.getElementById('pushState'),
    sw=document.getElementById('pushSwitch'), knob=document.getElementById('pushKnob'),
    label=document.getElementById('pushLabel');
var on=false, busy=false, collapseTimer=null;
// 苹果拨动开关就是开/关: 拨开变绿是开提醒, 拨回来变灰是关提醒; 原来“开启提醒 / 关闭提醒”两个按钮没了.
// 平时只留一行 (标题 + 开关), 说明藏着; 点标题展开/收起, 拨开关自动展开显示状态,
// 成功 3 秒自己缩回去, 失败多留一会儿 (6 秒) 再缩.
function setSwitch(v){
  on=v;
  sw.classList.toggle('on', !!v);
  knob.style.left = v ? '22px' : '2px';
}
function expand(){ state.style.display=''; }
function collapse(){ state.style.display='none'; }
function scheduleCollapse(ms){ clearTimeout(collapseTimer); collapseTimer=setTimeout(collapse, ms); }
function say(t){if(state)state.textContent=t;}
// 通知被拒后浏览器不会再弹窗, 只能去系统设置里改回来; iPhone 和 Chrome 的入口不一样, 按系统给提示.
function isIOS(){ return /iPhone|iPad|iPod/.test(navigator.userAgent || ''); }
function deniedMsg(){
  if(isIOS()) return '通知被拒了：去 iPhone 设置 → 通知 → 视频分享，打开“允许通知”，再回来点开关。列表里没有“视频分享”，就删掉主屏幕图标，用 Safari 重新添加到主屏幕，再点开关选允许。';
  return '通知被拒了：去 Chrome 设置 → 网站设置 → 通知，把本站改成允许，再回来开提醒。';
}
label.addEventListener('click', function(){
  clearTimeout(collapseTimer);
  if(state.style.display==='none'){ expand(); }
  else { collapse(); }
});
function b64(s){s=s.replace(/-/g,'+').replace(/_/g,'/');while(s.length%4)s+='=';var r=atob(s),a=new Uint8Array(r.length);for(var i=0;i<r.length;i++)a[i]=r.charCodeAt(i);return a;}
function withTimeout(p,ms,msg){return Promise.race([p,new Promise(function(_,rej){setTimeout(function(){rej(new Error(msg));},ms);})]);}
// 拿 Service Worker 注册: 有现成的就用, 没有就注册一个; 10 秒没结果就报错, 别静悄悄卡住.
// 以前直接等 navigator.serviceWorker.ready, 注册失败时它永远不 resolve, 点了按钮就跟没点一样.
function getReg(){
  var p;
  try{
    p=Promise.resolve(navigator.serviceWorker.getRegistration()).then(function(reg){
      if(reg) return reg;
      return navigator.serviceWorker.register("__PREFIX__/sw.js");
    }).then(function(){return navigator.serviceWorker.ready;});
  }catch(e){p=Promise.reject(e);}
  return withTimeout(p,10000,'等 Service Worker 超时');
}
// 浏览器缺了推送要用的东西: 开关拨不动 (灰的), 原因写在下面, 点标题能看到.
var missing=[];
if(!('serviceWorker' in navigator)) missing.push('Service Worker');
if(!('PushManager' in window)) missing.push('推送');
if(!('Notification' in window)) missing.push('通知');
if(missing.length){
  sw.style.opacity='0.5';
  sw.style.pointerEvents='none';
  say('这台手机的浏览器不支持推送提醒（缺：'+missing.join('、')+'），所以桌面角标也不会出现。试试用 Chrome 打开这个地址，登录你的账号，再来这里开提醒。');
  return;
}
function refresh(){getReg().then(function(reg){return reg.pushManager.getSubscription();}).then(function(sub){if(sub){setSwitch(true);say('提醒已开启：上传新视频后图标上会出现数字。');}else{setSwitch(false);say((Notification.permission==='denied')?deniedMsg():'管理员上传新视频后，主屏幕图标上会出现数字提醒。');}}).catch(function(){});}
function enable(){
  if(busy) return; busy=true;
  expand();
  say('正在开启…');
  if(Notification.permission==='denied'){say(deniedMsg());setSwitch(false);busy=false;scheduleCollapse(6000);return;}
  var done=false;
  function fail(msg){if(!done){done=true;say(msg);setSwitch(false);busy=false;scheduleCollapse(6000);}}
  // 整个流程 15 秒没完成就报超时: 有些安卓 Chrome 上 requestPermission() 弹不出窗口也不返回, 不能一直卡在“正在开启…”
  var timer=setTimeout(function(){fail('开启超时：浏览器没弹出允许通知的窗口。点 Chrome 地址栏左边的锁图标 → 网站设置 → 通知，改成允许，再回来开提醒。');},15000);
  var p;
  try{p=Notification.requestPermission();}catch(e){clearTimeout(timer);say('开启失败：'+e);setSwitch(false);busy=false;scheduleCollapse(6000);return;}
  // 允许通知这一步也加 8 秒超时, 弹不出窗口就别死等
  Promise.race([Promise.resolve(p),new Promise(function(_,rej){setTimeout(function(){rej(new Error('等允许通知超时'));},8000);})]).then(function(perm){
    if(done)return;
    if(perm!=='granted'){clearTimeout(timer);say('没允许通知，开不了提醒。');setSwitch(false);busy=false;scheduleCollapse(6000);return;}
    return fetch("__PREFIX__/push/key").then(function(r){return r.json();}).then(function(d){
      if(!d.publicKey){clearTimeout(timer);say('服务器还没生成推送密钥，稍后再试。');setSwitch(false);busy=false;scheduleCollapse(6000);return;}
      return getReg().then(function(reg){return reg.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:b64(d.publicKey)});}).then(function(sub){
        return fetch("__PREFIX__/push/subscribe",{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({subscription:sub})});
      }).then(function(){clearTimeout(timer);say('提醒已开启。');busy=false;refresh();scheduleCollapse(3000);});
    });
  }).catch(function(e){clearTimeout(timer);var m=(e&&e.message?e.message:String(e));if(/push service|Registration failed/i.test(m)){fail('这台手机连不上 Google 推送服务（华为手机没有谷歌服务），推送开不了，刷新也没用。家里人打开 APP 就能看到新视频，不用等推送。');}else{fail('开启失败：'+m+'。试试刷新页面再点一次。');}});
}
function disable(){
  if(busy) return; busy=true;
  expand();
  getReg().then(function(reg){return reg.pushManager.getSubscription();}).then(function(sub){if(sub)return sub.unsubscribe();}).then(function(){return fetch("__PREFIX__/push/unsubscribe",{method:'POST'});}).then(function(){busy=false;if('clearAppBadge' in navigator)navigator.clearAppBadge().catch(function(){});say('提醒已关闭。');refresh();scheduleCollapse(3000);}).catch(function(){busy=false;say('关闭失败，刷新页面再试。');refresh();scheduleCollapse(6000);});
}
// 开关: 点按切换; 拖动圆钮滑到哪边算哪边
// iOS Safari: pointerdown 里调 preventDefault() 会让它把这次触摸取消掉 (走 pointercancel 而不是 pointerup),
// 开关就拨不动. CSS 里已有 touch-action:none 防滚动, 不用 preventDefault.
// 再加一个 click 兜底: 万一 pointerup 没触发, 点按也能切换; 刚被 pointer 处理过的不重复.
var dragging=false, startX=0, startLeft=2, moved=0, lastPointerEnd=0;
function px(e){ return e.touches ? e.touches[0].clientX : e.clientX; }
sw.addEventListener('pointerdown', function(e){
  if(busy) return;
  dragging=true; moved=0; startX=px(e);
  startLeft=parseInt(knob.style.left||'2',10);
  knob.style.transition='none';
  if(sw.setPointerCapture) sw.setPointerCapture(e.pointerId);
});
sw.addEventListener('pointermove', function(e){
  if(!dragging) return;
  var dx=px(e)-startX; moved=Math.max(moved,Math.abs(dx));
  knob.style.left=Math.max(2,Math.min(22,startLeft+dx))+'px';
});
function endDrag(){
  if(!dragging) return; dragging=false; knob.style.transition='left .18s';
  lastPointerEnd=Date.now();
  var cur=parseInt(knob.style.left||'2',10);
  var wantOn;
  if(moved<5){ wantOn=!on; }
  else { wantOn=cur>=12; }
  if(wantOn===on){ knob.style.left=(on?'22px':'2px'); return; }
  if(wantOn){ setSwitch(true); enable(); }
  else { setSwitch(false); disable(); }
}
sw.addEventListener('pointerup', endDrag);
sw.addEventListener('pointercancel', function(){ dragging=false; knob.style.transition='left .18s'; knob.style.left=(on?'22px':'2px'); });
sw.addEventListener('click', function(){
  if(Date.now()-lastPointerEnd<500) return;
  if(busy) return;
  if(on){ setSwitch(false); disable(); }
  else { setSwitch(true); enable(); }
});
refresh();
})();</script>"""

# 连续播放 (v1.34): 首页选片模式 + 按标签/全部播. 底部选片栏 + 脚本, 只在首页用.
PLAYLIST_HTML = """<div class="pickbar" id="pickBar" style="display:none"><span id="pickCount">已选 0 个</span><button class="btn" id="pickPlayBtn">▶ 播选中的 0 个</button><button class="btn ghost" id="pickCancelBtn">取消</button></div>
<script>(function(){
  // 连续播放: 按标签播 / 播全部 / 选片播. 选中的顺序就是勾选顺序 (数组顺序), 发给服务器排上下集.
  var parts = window.location.pathname.split('/').filter(Boolean);
  var prefix = parts.length ? '/' + parts[0] : '';
  function startPlaylist(body){
    fetch(prefix + '/api/playlist/start', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body), credentials:'same-origin'})
      .then(function(r){ return r.json(); })
      .then(function(d){
        if(d.ok && d.first){ window.location.href = prefix + '/play/' + d.first + '?pl=1'; }
        else { alert((d && d.msg) || '没有能播的视频。'); }
      }).catch(function(){ alert('连续播放没启动，刷新页面再试一次。'); });
  }
  document.querySelectorAll('[data-play-tag]').forEach(function(b){
    b.addEventListener('click', function(e){ e.preventDefault(); startPlaylist({mode:'tag', tag: b.dataset.playTag}); });
  });
  var playAll = document.getElementById('playAllBtn');
  if(playAll) playAll.addEventListener('click', function(e){ e.preventDefault(); startPlaylist({mode:'all'}); });
  var pickBtn = document.getElementById('pickBtn');
  var pickBar = document.getElementById('pickBar');
  var pickCount = document.getElementById('pickCount');
  var pickPlay = document.getElementById('pickPlayBtn');
  var pickCancel = document.getElementById('pickCancelBtn');
  var selected = [];
  if(!pickBtn) return;
  function refreshBar(){
    pickCount.textContent = '已选 ' + selected.length + ' 个';
    pickPlay.textContent = '▶ 播选中的 ' + selected.length + ' 个';
    pickBar.style.display = selected.length ? 'flex' : 'none';
  }
  function setPicking(on){
    document.body.classList.toggle('picking', on);
    pickBtn.textContent = on ? '完成' : '选片';
    if(!on){ selected = []; document.querySelectorAll('.vcard.sel,.scard.sel').forEach(function(c){ c.classList.remove('sel'); }); pickBar.style.display = 'none'; }
  }
  pickBtn.addEventListener('click', function(){ setPicking(!document.body.classList.contains('picking')); });
  document.querySelectorAll('.vcard,.scard').forEach(function(card){
    card.addEventListener('click', function(e){
      if(!document.body.classList.contains('picking')) return;
      e.preventDefault();
      var vid = card.dataset.vid;
      var i = selected.indexOf(vid);
      if(i >= 0){ selected.splice(i, 1); card.classList.remove('sel'); }
      else { selected.push(vid); card.classList.add('sel'); }
      refreshBar();
    });
  });
  pickPlay.addEventListener('click', function(){
    if(!selected.length) return;
    startPlaylist({mode:'sel', vids: selected.slice()});
  });
  pickCancel.addEventListener('click', function(){ setPicking(false); });
})();</script>"""

def page(title, body, **kw):
    cfg = load_config()
    return render_template_string(BASE_HTML, title=title, site_name=cfg.get("site_name", "视频分享"), version=VERSION,
                                  body=body, is_admin=(role() == "admin"), is_login=bool(role()),
                                  is_member=(role() == "member"),
                                  prefix=secret_prefix(), **kw)

def login_required(fn):
    from functools import wraps
    @wraps(fn)
    def w(*a, **k):
        s = require_login()
        if s == "setup":
            return redirect("/setup")
        if s == "login":
            return redirect("/login?next=" + request.path)
        return fn(*a, **k)
    return w

def admin_required(fn):
    from functools import wraps
    @wraps(fn)
    def w(*a, **k):
        s = require_login()
        if s == "setup":
            return redirect("/setup")
        if s == "login":
            return redirect("/login?next=" + request.path)
        if role() != "admin":
            return page("需要管理员", '<div class="card"><h2>需要管理员密码</h2><p>这个页面只有管理员能进。家里人用自己的名字和密码登录，只能看分给他们的视频，不能上传、删除和改设置。</p><p><a class="btn" href="/login?next=/admin">用管理员密码登录</a> <a class="btn ghost" href="/">回首页</a></p></div>'), 403
        return fn(*a, **k)
    return w

# ---------- auth / setup ----------
@app.route("/setup", methods=["GET", "POST"])
def setup():
    cfg = load_config()
    if cfg.get("setup_done"):
        return redirect("/login")
    msg = ""
    if request.method == "POST":
        site = request.form.get("site_name", "视频分享").strip() or "视频分享"
        adm = request.form.get("admin_password", "").strip()
        pu = normalize_uuid(request.form.get("path_uuid", ""))
        if len(adm) < 4:
            msg = "管理密码至少 4 位。"
        elif not pu:
            msg = "UUID 格式不对，点“随机生成”一个，或粘贴一个标准 UUID。"
        else:
            cfg.update({"site_name": site, "admin_hash": sha(adm), "path_uuid": pu, "setup_done": True})
            save_config(cfg)
            session.permanent = True
            session["role"] = "admin"
            return redirect("/" + pu + "/")
    body = f"""
    <div class="card narrow"><h1>第一次设置</h1><p class="muted">只设一次。设完你凭管理密码进 管理 → 成员管理，给家里人每人建一个名字和密码，他们用自己的名字和密码进来，看你分给他们的视频。</p>
    {'<p class="err">' + msg + '</p>' if msg else ''}
    <form method="post"><label>网站名字<input name="site_name" value="视频分享"></label>
    <label>管理密码 <span class="muted">只有你知道，能上传、删除、改设置、迁移</span><input type="password" name="admin_password" placeholder="至少4位" required></label>
    <label>登录地址 UUID <span class="muted">登录地址是 IP:端口/UUID/，不知道 UUID 连登录页都看不到，只发给家里人</span><input name="path_uuid" placeholder="比如 550e8400-e29b-41d4-a716-446655440000" required></label>
    <button type="button" class="btn ghost" onclick="newUUID()">随机生成 UUID</button>
    <button class="btn big">保存并进入</button></form></div>""" + """
    <script>function newUUID(){var i=document.querySelector('input[name=path_uuid]');if(window.crypto&&crypto.randomUUID){i.value=crypto.randomUUID();return;}i.value='xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g,function(c){var r=Math.random()*16|0,v=c=='x'?r:(r&0x3|0x8);return v.toString(16);});}</script>"""
    return page("第一次设置", body)

@app.route("/login", methods=["GET", "POST"])
def login():
    if need_setup():
        return redirect("/setup")
    cfg = load_config()
    msg = ""
    members = cfg.get("members", [])
    member_mode = bool(cfg.get("members_enabled") or members)
    if request.method == "POST":
        kind = request.form.get("kind", "")
        pw = request.form.get("password", "")
        h = sha(pw)
        nxt = request.form.get("next") or request.args.get("next") or "/"
        if kind == "admin":
            if h == cfg.get("admin_hash"):
                session.permanent = True
                session["role"] = "admin"
                session["tok"] = _tok("admin", cfg.get("admin_hash", ""))
                return redirect(nxt)
            msg = "管理密码不对，再试一次。"
        elif kind == "member":
            name = request.form.get("member", "")
            m = next((x for x in members if x.get("name") == name), None)
            if m and h == m.get("pass_hash"):
                session.permanent = True
                session["role"] = "member"
                session["user"] = name
                session["tok"] = _tok(name, m.get("pass_hash", ""))
                return redirect(nxt)
            msg = "名字或密码不对，再试一次。"
        else:
            msg = "密码不对，再试一次。"
    nxt = request.args.get("next", "/")
    if member_mode:
        fam_form = f"""<h2>家人登录</h2>
        <form method="post"><input type="hidden" name="kind" value="member"><input type="hidden" name="next" value="{nxt}">
        <label>你的名字<input name="member" placeholder="管理员给你起的名字" autofocus required></label>
        <label>密码<input type="password" name="password" placeholder="管理员给你设的密码" required></label>
        <button class="btn big">进入</button></form>"""
    else:
        fam_form = """<h2>家人登录</h2><p class="muted">还没加成员。管理员先用管理密码进 管理 → 成员管理 里加人，家里人再用自己的名字和密码进来。</p>"""
    body = f"""
    <div class="card narrow"><h1>{cfg.get('site_name','视频分享')}</h1><p class="muted">仅家人可见。</p>
    {'<p class="err">' + msg + '</p>' if msg else ''}
    {fam_form}
    <p class="muted small"><a href="{secret_prefix()}/login/admin">管理员登录 →</a></p>
    <p class="muted small">手机上点浏览器菜单 → 添加到主屏幕，以后桌面点图标直接进，像 App 一样。</p></div>"""
    return page("登录", body)

@app.route("/login/admin", methods=["GET"])
def login_admin():
    # 管理员登录单独一页: 家人登录页不显示管理员入口和成员名单 (隐私)
    if need_setup():
        return redirect("/setup")
    cfg = load_config()
    nxt = request.args.get("next", "/")
    body = f"""
    <div class="card narrow"><h1>{cfg.get('site_name','视频分享')}</h1><p class="muted">管理员登录。</p>
    <form method="post" action="{secret_prefix()}/login"><input type="hidden" name="kind" value="admin"><input type="hidden" name="next" value="{nxt}">
    <label>管理密码<input type="password" name="password" placeholder="管理密码" autofocus required></label>
    <button class="btn big">管理员进入</button></form>
    <p class="muted small"><a href="{secret_prefix()}/login">← 家人登录</a></p></div>"""
    return page("管理员登录", body)

@app.route("/logout")
def logout():
    session.clear()
    return redirect("/login")

@app.route("/api/me")
def api_me():
    # 给页面里 10 秒一次的心跳用: 登录失效(被管理员删人、改密码)就返回 401, 页面自动退回登录页.
    if need_setup():
        return jsonify({"ok": False, "error": "setup"}), 401
    if not role() or not valid_session():
        session.clear()
        return jsonify({"ok": False, "error": "login"}), 401
    return jsonify({"ok": True, "role": role(), "user": session.get("user", "")})

# ---------- 新视频提醒: 推送订阅 + 未看数 ----------
@app.route("/push/key")
@login_required
def push_key():
    cfg = ensure_vapid()
    return jsonify({"publicKey": cfg.get("vapid_public", "")})

@app.route("/push/subscribe", methods=["POST"])
@login_required
def push_subscribe():
    if role() != "member":
        return jsonify({"ok": False, "error": "只有成员能开提醒"}), 403
    try:
        sub = request.get_json(force=True).get("subscription")
    except Exception:
        return jsonify({"ok": False}), 400
    if not isinstance(sub, dict) or not sub.get("endpoint"):
        return jsonify({"ok": False}), 400
    _me = session.get("user", "")
    cfg = load_config()
    ps = cfg.get("push_subs") or {}
    lst = [s for s in ps.get(_me, []) if s.get("endpoint") != sub.get("endpoint")]
    lst.append(sub)
    ps[_me] = lst[-5:]
    cfg["push_subs"] = ps
    save_config(cfg)
    return jsonify({"ok": True})

@app.route("/push/unsubscribe", methods=["POST"])
@login_required
def push_unsubscribe():
    if role() != "member":
        return jsonify({"ok": False}), 403
    cfg = load_config()
    ps = cfg.get("push_subs") or {}
    ps.pop(session.get("user", ""), None)
    cfg["push_subs"] = ps
    save_config(cfg)
    return jsonify({"ok": True})

@app.route("/api/disk")
@admin_required
def api_disk():
    # 管理员页面实时显示可用硬盘: 前端每 5 秒轮询这个接口
    d = disk_info()
    return jsonify({"ok": True, "total": d["total"], "free": d["free"], "used": d["used"]})

@app.route("/api/unseen")
@login_required
def api_unseen():
    if role() != "member":
        return jsonify({"count": 0})
    return jsonify({"count": unseen_count(session.get("user", ""))})

@app.route("/api/watch", methods=["POST"])
@login_required
def api_watch():
    # 观看日志: 成员看视频时, 播放器每 10 秒报一次看到哪 + 这段时间实际播了多久;
    # 暂停、播完、切后台、关页面时再补报一次. 只记成员, 管理员不记.
    # position 记最远看到哪 (倒回去重看不扣); watched 累计实际播的秒数;
    # 看到 95% 以上算看完. 照片没播放器, 不记.
    if role() != "member":
        return jsonify({"ok": True})
    try:
        d = request.get_json(force=True)
    except Exception:
        return jsonify({"ok": False}), 400
    if not isinstance(d, dict):
        return jsonify({"ok": False}), 400
    vid = (d.get("vid") or "").strip()
    try:
        pos = float(d.get("position") or 0)
        dur = float(d.get("duration") or 0)
        delta = float(d.get("delta") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False}), 400
    if pos < 0:
        pos = 0
    if dur < 0:
        dur = 0
    if delta < 0:
        delta = 0
    if delta > 60:
        delta = 60  # 单次最多记 60 秒, 防止切后台后一次报个大数
    v = find_video(vid) if vid else None
    if not v or not can_view(v):
        return jsonify({"ok": False, "error": "not found"}), 404
    if v.get("kind") == "photo" or dur <= 0:
        return jsonify({"ok": True})
    me = session.get("user", "")
    if not me:
        return jsonify({"ok": True})
    wl = load_watchlog()
    mine = wl.get(me, {})
    rec = mine.get(vid, {"watched": 0, "position": 0, "duration": dur, "finished": False, "last": ""})
    rec["position"] = max(float(rec.get("position", 0)), pos)
    rec["watched"] = float(rec.get("watched", 0)) + delta
    rec["duration"] = dur
    rec["finished"] = rec["position"] >= dur * 0.95
    rec["last"] = beijing_now().strftime("%Y-%m-%d %H:%M")
    mine[vid] = rec
    wl[me] = mine
    save_watchlog(wl)
    return jsonify({"ok": True})

# ---------- home / play ----------
# 连续播放 (v1.34): 开始/退出. 播放列表存在 session 里 (视频 id 的有序列表 + 显示名),
# 播放页带 ?pl=1 进来时按它算“下一个”和“第 N / M 个”.
@app.route("/api/playlist/start", methods=["POST"])
@login_required
def api_playlist_start():
    d = request.get_json(silent=True) or {}
    mode = (d.get("mode") or "").strip()
    all_videos = [v for v in load_videos() if can_view(v) and v.get("kind") != "photo"]
    if mode == "tag":
        tag = (d.get("tag") or "").strip()
        vs = [v for v in all_videos if v.get("tag", GENERAL_TAG) == tag]
        ordered = _order_playlist(newest_first(vs))
        label = tag
    elif mode == "sel":
        ids = [x for x in (d.get("vids") or []) if isinstance(x, str)]
        sel_order = {vid: i for i, vid in enumerate(ids)}
        by_id = {v["id"]: v for v in all_videos}
        vs = [by_id[i] for i in ids if i in by_id]
        ordered = _order_playlist(vs, sel_order=sel_order)
        label = "已选"
    else:
        ordered = _order_playlist(newest_first(all_videos))
        label = "全部"
    if not ordered:
        return jsonify({"ok": False, "msg": "没有能播的视频。"}), 400
    session["cont_play"] = {"vids": [v["id"] for v in ordered], "label": label}
    return jsonify({"ok": True, "first": ordered[0]["id"], "total": len(ordered)})

@app.route("/api/playlist/clear", methods=["POST"])
@login_required
def api_playlist_clear():
    session.pop("cont_play", None)
    return jsonify({"ok": True})

@app.route("/")
@login_required
def home():
    q = request.args.get("q", "").strip()
    tag = request.args.get("tag", "").strip()
    all_videos = [v for v in load_videos() if can_view(v)]
    videos = sorted(all_videos, key=lambda x: x.get("created", ""), reverse=True)
    if q:
        videos = [v for v in videos if q.lower() in v.get("title", "").lower()]
    if tag:
        videos = [v for v in videos if v.get("tag", "") == tag]
    search = f"""<form class="search" method="get"><input name="q" value="{q}" placeholder="搜视频名字…"><button class="btn">搜索</button></form>"""
    _push_card = PUSH_CARD_HTML.replace("__PREFIX__", secret_prefix()) if role() == "member" else ""
    def grid_card(v):
        thumb = f"/thumb/{v['id']}" if v.get("thumb") else "/static/icon-192.png"
        return f"""<a class="vcard" href="/play/{v['id']}" data-vid="{v['id']}"><span class="pickbox"></span><img src="{thumb}" alt="">
        <div class="vinfo"><b>{v['title']}</b>{ex_badge(v)}<span>{dur_label(v)} · {fmt_size(v.get('size',0))} · {v.get('created','')[:10]}</span></div></a>"""
    def row_card(v):
        thumb = f"/thumb/{v['id']}" if v.get("thumb") else "/static/icon-192.png"
        return f"""<a class="scard" href="/play/{v['id']}" data-vid="{v['id']}"><span class="pickbox"></span><img src="{thumb}" alt="">
        <b>{v['title']}</b>{ex_badge(v)}<span>{dur_label(v)} · {fmt_size(v.get('size',0))}</span></a>"""
    if q or tag:
        # 搜索或点进某个分类: 网格列表
        cards = "".join(grid_card(v) for v in videos) or '<div class="empty">没有找到视频。</div>'
        title = f"搜索：{q}" if q else tag
        body = search + f"""<a class="back" href="/">← 回首页</a><h1>{title}</h1><div class="grid">{cards}</div>"""
        return page(title, body)
    # 首页: 按标签分段, 每段一个标题 + 横向一排视频, 像视频网站那样
    from collections import Counter
    counts = Counter(v.get("tag", GENERAL_TAG) for v in all_videos)
    _tags = load_tags()
    order = [GENERAL_TAG] if counts.get(GENERAL_TAG) else []
    order += [c for c in _tags if c != GENERAL_TAG and counts.get(c)]
    order += [c for c in sorted(counts) if c not in order]
    if not all_videos:
        body = _push_card + search + ('<div class="empty">还没有视频。管理员点右上角“上传视频”，把手机里拍的视频传上来，家里人就能看了。</div>' if role() == "admin" else '<div class="empty">还没有视频，等管理员上传。</div>')
        return page("首页", body)
    # 只有一个标签有视频时 (比如只有大类, 其他标签是 0 个视频):
    # 首页不分组、不截断、不显示"更多", 全部视频用网格全量显示, 每行 2 个.
    # 两个以上标签有视频时: 恢复按标签分段, 每段只露两个视频、其余放"更多".
    if len(order) <= 1:
        cards = "".join(grid_card(v) for v in videos)
        body = _push_card + search + f"""<div class="toolbar"><button class="btn small" id="playAllBtn">▶ 连续播放</button><button class="btn small" id="pickBtn">选片</button></div><div class="grid">{cards}</div>""" + PLAYLIST_HTML.replace("__PREFIX__", secret_prefix())
        return page("首页", body)
    secs = ""
    for c in order:
        vs = [v for v in videos if v.get("tag", GENERAL_TAG) == c]
        if not vs:
            continue
        row = "".join(row_card(v) for v in vs)
        c_esc = c.replace('"', '&quot;')
        secs += f"""<div class="sec"><div class="sec-h"><h2>{c}</h2><span><button class="btn small" data-play-tag="{c_esc}">▶ 连续播放</button> <a href="/?tag={c}">更多 ›</a></span></div><div class="srow">{row}</div></div>"""
    body = _push_card + search + f"""<div class="toolbar"><button class="btn small" id="pickBtn">选片</button></div>""" + secs + PLAYLIST_HTML.replace("__PREFIX__", secret_prefix())
    return page("首页", body)

@app.route("/thumb/<vid>")
@login_required
def thumb(vid):
    for v in load_videos():
        if v["id"] == vid and v.get("thumb"):
            if not can_view(v):
                abort(404)
            return send_from_directory(THUMBS_DIR, v["thumb"])
    return send_from_directory(os.path.join(BASE, "static"), "icon-192.png")

def find_video(vid):
    for v in load_videos():
        if v["id"] == vid:
            return v
    return None

# 自定义播放器 JS (普通字符串, 不是 f-string, 花括号不用转义):
# 静音左上 / 全屏右上; 全屏尽量锁横屏, 竖屏手机上把播放器旋转 90 度强制当横屏
PLAYER_JS = """
<script>
(function(){
  var v = document.getElementById('pv'), p = document.getElementById('player');
  if(!v || !p) return;
  var btnPlay = document.getElementById('btnPlay'), btnMute = document.getElementById('btnMute'),
      btnFs = document.getElementById('btnFs'), btnBack = document.getElementById('btnBack'),
      btnFwd = document.getElementById('btnFwd'), btnCast = document.getElementById('btnCast'),
      btnPip = document.getElementById('btnPip'),
      seek = document.getElementById('seek'),
      tCur = document.getElementById('tCur'), tDur = document.getElementById('tDur');
  function fmt(s){ if(!isFinite(s)) return '--:--'; s = Math.max(0, Math.floor(s)); var h = Math.floor(s/3600), m = Math.floor(s%3600/60), x = s%60; return (h ? (h+':'+String(m).padStart(2,'0')) : String(m).padStart(2,'0')) + ':' + String(x).padStart(2,'0'); }
  var ICON_VOL = '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5" fill="#fff" stroke="none"></polygon><path d="M15.5 8.5a5 5 0 0 1 0 7"></path><path d="M18.5 5.5a9 9 0 0 1 0 13"></path></svg>';
  var ICON_MUTE = '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5" fill="#fff" stroke="none"></polygon><line x1="23" y1="9" x2="17" y2="15"></line><line x1="17" y1="9" x2="23" y2="15"></line></svg>';
  var ICON_PLAY = '<svg viewBox="0 0 24 24" width="30" height="30" fill="#fff"><path d="M8 5.5v13l11-6.5z"/></svg>';
  var ICON_PAUSE = '<svg viewBox="0 0 24 24" width="30" height="30" fill="#fff"><rect x="6" y="5" width="4" height="14" rx="1"/><rect x="14" y="5" width="4" height="14" rx="1"/></svg>';
  function syncPlay(){ btnPlay.innerHTML = v.paused ? ICON_PLAY : ICON_PAUSE; }
  function syncMute(){ btnMute.innerHTML = v.muted ? ICON_MUTE : ICON_VOL; }
  function syncTime(){ if(v.duration){ seek.value = Math.round(v.currentTime / v.duration * 1000); } tCur.textContent = fmt(v.currentTime); tDur.textContent = fmt(v.duration); }
  v.addEventListener('play', syncPlay); v.addEventListener('pause', syncPlay);
  v.addEventListener('volumechange', syncMute);
  v.addEventListener('loadedmetadata', syncTime); v.addEventListener('timeupdate', syncTime);
  btnPlay.addEventListener('click', function(e){ e.stopPropagation(); if(v.paused) v.play(); else v.pause(); });
  btnBack.addEventListener('click', function(e){ e.stopPropagation(); v.currentTime = Math.max(0, v.currentTime - 10); });
  btnFwd.addEventListener('click', function(e){ e.stopPropagation(); v.currentTime = Math.min(v.duration || 0, v.currentTime + 10); });
  btnMute.addEventListener('click', function(e){ e.stopPropagation(); v.muted = !v.muted; syncMute(); });
  // 投屏 (右下角小电视图标): 点了真投, 不是摆设.
  // iPhone Safari 调系统 AirPlay 选单; Chrome/Edge/华为浏览器调浏览器原生远程播放 (Chromecast), 先拿签名链接再调选单.
  // 只用标准网页接口, 鸿蒙 4.3 和以后的鸿蒙 NEXT (6/7) 都能用; 调不到系统投屏时给手机控制中心的步骤.
  if(btnCast){
    btnCast.addEventListener('click', function(e){
      e.stopPropagation();
      if(v.webkitShowPlaybackTargetPicker){ v.webkitShowPlaybackTargetPicker(); return; }
      if(v.remote && v.remote.prompt){
        var parts = window.location.pathname.split('/').filter(Boolean);
        var prefix = parts.length ? '/' + parts[0] : '';
        var vid = parts.length > 2 ? parts[2] : '';
        if(!vid){ alert('投屏没打开：拿不到视频地址。'); return; }
        var origSrc = v.src, t = v.currentTime, wasPaused = v.paused;
        fetch(prefix + '/api/cast_url/' + vid, {credentials: 'same-origin'})
          .then(function(r){ if(!r.ok) throw new Error('cast url'); return r.json(); })
          .then(function(j){
            if(!j || !j.url) throw new Error('cast url');
            v.src = j.url;
            v.load();
            v.addEventListener('loadedmetadata', function h(){
              v.removeEventListener('loadedmetadata', h);
              v.currentTime = t;
              if(!wasPaused) v.play();
              v.remote.prompt().catch(function(){
                v.src = origSrc; v.load();
                v.addEventListener('loadedmetadata', function h2(){ v.removeEventListener('loadedmetadata', h2); v.currentTime = t; if(!wasPaused) v.play(); });
              });
            });
          })
          .catch(function(){ castHint(); });
        return;
      }
      castHint();
    });
  }
  function castHint(){
    // 华为/鸿蒙手机: 网页调不到系统无线投屏 (没这个接口), 用手机控制中心里的无线投屏, 那个是真投.
    // 鸿蒙 4.3 和以后的鸿蒙 NEXT (6/7) 都是这样: 下拉控制中心 → 无线投屏 → 选电视.
    if(/HuaweiBrowser|HarmonyOS/i.test(navigator.userAgent)){
      alert('华为/鸿蒙手机这样投：从屏幕顶部往下拉出控制中心 → 点“无线投屏”→ 选家里的电视。鸿蒙 4.3 和以后的鸿蒙 NEXT (6/7) 都是这个步骤。先把视频全屏再投，电视上只显示视频。');
    } else {
      alert('用手机自带的投屏：iPhone 控制中心 → 屏幕镜像；华为/安卓下拉控制中心 → 无线投屏；Chrome 菜单 → 投放。先把视频全屏再投，电视上只显示视频。');
    }
  }
  // 画中画 (底部右端): iOS Safari 优先用 webkit 接口, 其他浏览器用标准接口.
  // 新版 iOS Safari 上标准接口 requestPictureInPicture 常挂起不返回也不报错,
  // v1.24 先试标准接口就卡在那, webkit fallback 永远走不到, 按钮像死了一样;
  // 所以 iOS 直接走 webkit, 跳过标准接口. 进画中画前先保证视频在播 (iOS 要求).
  // 鸿蒙 4.3 和以后的鸿蒙 NEXT (6/7) 浏览器也是 Chromium 内核, 走标准接口. 不支持就提示一句.
  if(btnPip){
    btnPip.addEventListener('click', function(e){
      e.stopPropagation();
      // 已在画中画 -> 退出 (标准接口 + iOS webkit 接口都认)
      if(document.pictureInPictureElement){
        document.exitPictureInPicture().catch(function(){});
        return;
      }
      if(v.webkitPresentationMode === 'picture-in-picture'){
        v.webkitSetPresentationMode('inline');
        return;
      }
      function enterPip(){
        var isIOS = /iPhone|iPad|iPod/i.test(navigator.userAgent);
        // iOS: 直接用 webkit 接口 (标准接口在 iOS 上会挂起, 按钮没反应)
        if(isIOS && v.webkitSetPresentationMode){
          try { v.webkitSetPresentationMode('picture-in-picture'); return; }
          catch(err){ /* 往下试标准接口 */ }
        }
        if(v.requestPictureInPicture){
          v.requestPictureInPicture().catch(function(){
            if(v.webkitSetPresentationMode){
              try { v.webkitSetPresentationMode('picture-in-picture'); } catch(err2){ alert('画中画没打开：这个浏览器不支持，或者视频还没开始播。'); }
            } else {
              alert('画中画没打开：这个浏览器不支持，或者视频还没开始播。');
            }
          });
          return;
        }
        if(v.webkitSetPresentationMode){
          try { v.webkitSetPresentationMode('picture-in-picture'); } catch(err){ alert('这个浏览器不支持画中画。'); }
          return;
        }
        alert('这个浏览器不支持画中画。');
      }
      // iOS 要求视频在播才能进画中画: 暂停着就先播起来, 播起来了再进
      if(v.paused){
        var pr = v.play();
        if(pr && pr.then){
          pr.then(function(){ enterPip(); }).catch(function(){ alert('画中画没打开：视频播不起来，先点播放再试。'); });
        } else {
          enterPip();
        }
      } else {
        enterPip();
      }
    });
  }
  seek.addEventListener('input', function(){ if(v.duration) v.currentTime = seek.value / 1000 * v.duration; });
  // 只有点播放钮才播/停; 点视频空白处是显示/隐藏全部按钮 (不播不停)
  var hideT = null, uiHidden = false;
  function showUI(){ uiHidden = false; p.classList.remove('hide-ui'); clearTimeout(hideT); if(!v.paused) hideT = setTimeout(function(){ uiHidden = true; p.classList.add('hide-ui'); }, 3000); }
  function toggleUI(){
    if(uiHidden){ showUI(); }
    else { uiHidden = true; clearTimeout(hideT); p.classList.add('hide-ui'); }
  }
  p.addEventListener('click', function(e){
    // 点到按钮/进度条就让按钮自己处理; 点到视频画面或播放器空白处才切换按钮显示/隐藏
    if(e.target === v || e.target === p){ toggleUI(); }
  });
  v.addEventListener('play', showUI);
  v.addEventListener('pause', function(){ clearTimeout(hideT); uiHidden = false; p.classList.remove('hide-ui'); });
  // 全屏: 手机上原生全屏 API 经常没反应 (iPhone 进系统播放器竖屏锁死、华为/鸿蒙上点了没动静),
  // 所以手机/平板一律直接用 CSS 假全屏 + 旋转 90 度强制横屏满屏; 只有桌面才用真全屏 + 锁横屏
  function isMobile(){ return /Mobi|Android|iPhone|iPad|iPod|HarmonyOS/i.test(navigator.userAgent); }
  function isPortrait(){ return window.innerHeight > window.innerWidth; }
  function applyRot(){
    if(isPortrait()) p.classList.add('fs-rot'); else p.classList.remove('fs-rot');
  }
  function exitFs(){
    if(document.exitFullscreen) document.exitFullscreen();
    if(document.webkitExitFullscreen) document.webkitExitFullscreen();
    p.classList.remove('fs-fake','fs-rot');
    if(screen.orientation && screen.orientation.unlock) screen.orientation.unlock();
  }
  btnFs.addEventListener('click', function(e){
    e.stopPropagation();
    var isFs = document.fullscreenElement === p || document.webkitFullscreenElement === p || p.classList.contains('fs-fake');
    if(isFs){ exitFs(); return; }
    if(isMobile()){
      // 手机/平板: 不走系统全屏 API, 直接 CSS 全屏 + 横屏
      p.classList.add('fs-fake'); applyRot();
      return;
    }
    if(screen.orientation && screen.orientation.lock) screen.orientation.lock('landscape').catch(function(){});
    var req = p.requestFullscreen || p.webkitRequestFullscreen;
    if(req){
      var pr = req.call(p);
      if(pr && pr.catch) pr.catch(function(){ p.classList.add('fs-fake'); applyRot(); });
    } else {
      p.classList.add('fs-fake'); applyRot();
    }
  });
  function onFsChange(){
    var isFs = document.fullscreenElement === p || document.webkitFullscreenElement === p;
    if(isFs) applyRot(); else p.classList.remove('fs-rot');
    if(!isFs && screen.orientation && screen.orientation.unlock) screen.orientation.unlock();
  }
  document.addEventListener('fullscreenchange', onFsChange);
  document.addEventListener('webkitfullscreenchange', onFsChange);
  window.addEventListener('resize', function(){
    if(document.fullscreenElement === p || document.webkitFullscreenElement === p || p.classList.contains('fs-fake')) applyRot();
  });
  // 锁屏/通知栏媒体卡片 (Media Session): 熄屏后锁屏上显示视频名、缩略图、进度条,
  // 播放/暂停和前后跳按钮都能用. 这张卡是 iOS 系统画的, App 能控制的就是这里的标题、封面和按钮动作.
  // iOS: Safari 支持 Media Session, 用 Safari 播就能出这张卡; 主屏幕图标进来的独立容器
  // 切后台就挂起, 锁屏上不会出现这张卡, 想后台听就用 Safari 打开. 这是 iOS 的限制, 代码改不了.
  // 华为手机: 鸿蒙 4.3 的华为浏览器和以后的鸿蒙 NEXT (6/7) ArkWeb 都是 Chromium 内核,
  // 都支持 Media Session, 后台播的时候通知栏里会出现媒体卡片, 标题、封面、播放/暂停、前后跳都能用;
  // 不依赖 GMS, NEXT 上也没问题. 华为省电策略可能杀后台, 播一会停了就去电池设置里放行浏览器.
  (function(){
    if(!('mediaSession' in navigator)) return;
    var h1 = document.querySelector('h1');
    var vTitle = h1 ? h1.textContent.trim() : document.title;
    var dt = document.title;
    var artist = '视频分享';
    if(dt.indexOf(' - ') >= 0) artist = dt.slice(dt.lastIndexOf(' - ') + 3).trim() || artist;
    var tagEl = document.querySelector('.tag');
    var album = tagEl ? tagEl.textContent.trim() : '';
    var art = [];
    if(v.poster){
      art.push({src: v.poster, sizes: '512x512', type: 'image/jpeg'});
    }
    try {
      navigator.mediaSession.metadata = new MediaMetadata({title: vTitle, artist: artist, album: album, artwork: art});
    } catch(e){ /* 旧浏览器不支持 MediaMetadata */ }
    function seekBy(d){ if(!v.duration) return; v.currentTime = Math.max(0, Math.min(v.duration, v.currentTime + d)); }
    function setH(action, fn){
      try { navigator.mediaSession.setActionHandler(action, fn); } catch(e){}
    }
    setH('play', function(){ v.play(); });
    setH('pause', function(){ v.pause(); });
    setH('previoustrack', function(){ seekBy(-10); });
    setH('nexttrack', function(){ seekBy(10); });
    setH('seekbackward', function(d){ seekBy(-((d && d.seekOffset) || 10)); });
    setH('seekforward', function(d){ seekBy(((d && d.seekOffset) || 10)); });
    setH('seekto', function(d){ if(d && isFinite(d.seekTime) && v.duration) v.currentTime = Math.max(0, Math.min(v.duration, d.seekTime)); });
    // 锁屏进度条跟上: 有时长就报位置
    function updPos(){
      if(!('setPositionState' in navigator.mediaSession)) return;
      if(!isFinite(v.duration) || !v.duration) return;
      try {
        navigator.mediaSession.setPositionState({duration: v.duration, playbackRate: v.playbackRate || 1, position: Math.max(0, Math.min(v.duration, v.currentTime))});
      } catch(e){}
    }
    v.addEventListener('loadedmetadata', updPos);
    v.addEventListener('timeupdate', updPos);
    v.addEventListener('play', updPos);
    v.addEventListener('pause', updPos);
  })();
  // 定时关闭 (v1.28, 方案二: 拨开直接开始, 默认 30 分钟, 以后按上次的时长; 点倒计时弹卡片改时长).
  // 所有人都能用 (管理员和家里人同一个播放页, 纯前端, 不分身份).
  // 前台和熄屏/后台都有效: 用结束时间戳 (Date.now) 验, 每秒查一次 + 播的时候 timeupdate 也查 +
  // 切回前台再查一次, 后台定时器被节流也漏不掉; 到时间只暂停视频 (声音和画面同时停),
  // 不退出页面, 点播放随时能接着放.
  (function(){
    var ctl = document.getElementById('timerCtl');
    if(!ctl) return;
    var sw = document.getElementById('tswitch'), knob = document.getElementById('tknob'),
        label = document.getElementById('timerLabel'),
        sheet = document.getElementById('tsheet'), mask = document.getElementById('tsheetMask'),
        sub = document.getElementById('tsheetSub'), picker = document.getElementById('tpicker'),
        stopRow = document.getElementById('tStop');
    var LS_KEY = 'fv_sleep_timer_min';
    var LS_END = 'fv_sleep_timer_end';
    var DEFAULT_MIN = 30;
    var endTime = 0, curMin = 0, checkId = null;
    function lastMin(){
      try { var n = parseInt(localStorage.getItem(LS_KEY), 10); if(n >= 1 && n <= 1439) return n; } catch(e){}
      return DEFAULT_MIN;
    }
    function saveMin(n){ try { localStorage.setItem(LS_KEY, String(n)); } catch(e){} }
    function saveEnd(t){ try { if(t) localStorage.setItem(LS_END, String(t)); else localStorage.removeItem(LS_END); } catch(e){} }
    function fmt(s){ s = Math.max(0, Math.floor(s)); var m = Math.floor(s/60), x = s%60; return String(m).padStart(2,'0') + ':' + String(x).padStart(2,'0'); }
    function showLeft(){
      if(!endTime) return;
      label.textContent = '⏱ ' + fmt((endTime - Date.now()) / 1000);
    }
    function setSwitch(on){
      sw.classList.toggle('on', !!on);
      knob.style.left = on ? '22px' : '2px';
    }
    function markSheet(min){
      sheet.querySelectorAll('.topt[data-min]').forEach(function(o){
        var c = o.querySelector('.tchk');
        if(c) c.textContent = (parseInt(o.dataset.min, 10) === min) ? '✓' : '';
      });
      stopRow.style.display = min ? 'block' : 'none';
      sub.textContent = min ? ('正在按 ' + min + ' 分钟倒计时，点一行换时长') : '点一行设时长';
    }
    function startTimer(min){
      curMin = min; saveMin(min);
      endTime = Date.now() + min * 60000;
      saveEnd(endTime);
      setSwitch(true);
      showLeft();
      if(checkId) clearInterval(checkId);
      checkId = setInterval(checkTimer, 1000);
      markSheet(min);
    }
    function stopTimer(expired){
      if(checkId){ clearInterval(checkId); checkId = null; }
      endTime = 0; curMin = 0;
      saveEnd(0);
      setSwitch(false);
      label.textContent = '⏱ 定时关闭';
      markSheet(null);
      if(expired){
        // 到时间: 只暂停, 声音和画面同时停; 不退出页面, 点播放随时能接着放
        v.pause();
      }
    }
    function checkTimer(){
      if(!endTime) return;
      if(Date.now() >= endTime){ stopTimer(true); return; }
      showLeft();
    }
    // 开关: 点按切换; 拖动圆钮滑到哪边算哪边
    // iOS Safari: pointerdown 里调 preventDefault() 会让它把这次触摸取消掉 (走 pointercancel 而不是 pointerup),
    // 开关就拨不动. CSS 里已有 touch-action:none 防滚动, 不用 preventDefault.
    // 再加一个 click 兜底: 万一 pointerup 没触发, 点按也能切换; 刚被 pointer 处理过的不重复.
    var dragging = false, startX = 0, startLeft = 2, moved = 0, lastPointerEnd = 0;
    function px(e){ return e.touches ? e.touches[0].clientX : e.clientX; }
    sw.addEventListener('pointerdown', function(e){
      dragging = true; moved = 0; startX = px(e);
      startLeft = parseInt(knob.style.left || '2', 10);
      knob.style.transition = 'none';
      if(sw.setPointerCapture) sw.setPointerCapture(e.pointerId);
    });
    sw.addEventListener('pointermove', function(e){
      if(!dragging) return;
      var dx = px(e) - startX; moved = Math.max(moved, Math.abs(dx));
      knob.style.left = Math.max(2, Math.min(22, startLeft + dx)) + 'px';
    });
    function endDrag(){
      if(!dragging) return; dragging = false; knob.style.transition = 'left .18s';
      lastPointerEnd = Date.now();
      var cur = parseInt(knob.style.left || '2', 10);
      if(moved < 5){ toggleTimer(); }
      else if(cur >= 12){ if(!endTime) startTimer(lastMin()); }
      else { if(endTime) stopTimer(false); }
    }
    sw.addEventListener('pointerup', endDrag);
    sw.addEventListener('pointercancel', function(){ dragging = false; knob.style.transition = 'left .18s'; knob.style.left = (endTime ? '22px' : '2px'); });
    sw.addEventListener('click', function(){
      if(Date.now() - lastPointerEnd < 500) return;
      toggleTimer();
    });
    function toggleTimer(){
      if(endTime){ stopTimer(false); }
      else { startTimer(lastMin()); }
    }
    // 点倒计时数字 (已定时时) 打开卡片改时长; 点按钮其他地方 (未定时时) 直接开始
    ctl.addEventListener('click', function(e){
      if(e.target.closest && e.target.closest('#tswitch')) return; // 点开关的走开关自己的拖/点逻辑
      if(endTime) openSheet();
      else startTimer(lastMin());
    });
    function openSheet(){
      markSheet(curMin);
      picker.style.display = 'none';
      sheet.style.display = 'block'; mask.style.display = 'block';
    }
    function closeSheet(){
      sheet.style.display = 'none'; mask.style.display = 'none'; picker.style.display = 'none';
    }
    mask.addEventListener('click', closeSheet);
    document.getElementById('tsheetCancel').addEventListener('click', closeSheet);
    stopRow.addEventListener('click', function(){ stopTimer(false); closeSheet(); });
    sheet.querySelectorAll('.topt[data-min]').forEach(function(o){
      o.addEventListener('click', function(){
        startTimer(parseInt(o.dataset.min, 10));
        closeSheet();
      });
    });
    // 自定义滚轮: 小时 0-23, 分钟 0-59
    var wheelH = document.getElementById('twheelH'), wheelM = document.getElementById('twheelM');
    function buildWheel(el, n, def){
      var html = '<div style="height:57px"></div>';
      for(var i = 0; i < n; i++) html += '<div class="twitem" data-v="' + i + '">' + i + '</div>';
      html += '<div style="height:57px"></div>';
      el.innerHTML = html;
      el.scrollTop = def * 36;
      el.addEventListener('scroll', function(){
        var idx = Math.round(el.scrollTop / 36);
        el.querySelectorAll('.twitem').forEach(function(it){
          it.classList.toggle('sel', parseInt(it.dataset.v, 10) === idx);
        });
        el._val = idx;
      });
      el._val = def;
      setTimeout(function(){ el.dispatchEvent(new Event('scroll')); }, 50);
    }
    buildWheel(wheelH, 24, 0);
    buildWheel(wheelM, 60, 30);
    document.getElementById('tCustomRow').addEventListener('click', function(){
      picker.style.display = picker.style.display === 'none' ? 'block' : 'none';
    });
    document.getElementById('tpickerOk').addEventListener('click', function(){
      var h = wheelH._val || 0, m = wheelM._val || 0;
      var total = h * 60 + m;
      if(total < 1) return;
      startTimer(total);
      closeSheet();
    });
    // 后台/熄屏也有效: 播的时候 timeupdate 也验; 切回前台再验一次
    v.addEventListener('timeupdate', function(){
      if(endTime && Date.now() >= endTime) stopTimer(true);
    });
    document.addEventListener('visibilitychange', function(){
      if(!document.hidden) checkTimer();
    });
    // 跨页续跑 (连续播放跳到下一个是新页面): 进页面时把上次存的结束时间读回来接着倒计时;
    // 已过期的就清掉, 不再恢复.
    try {
      var savedEnd = parseInt(localStorage.getItem(LS_END), 10);
      if(savedEnd && savedEnd > Date.now()){
        endTime = savedEnd;
        curMin = Math.max(1, Math.round((savedEnd - Date.now()) / 60000));
        setSwitch(true);
        showLeft();
        if(checkId) clearInterval(checkId);
        checkId = setInterval(checkTimer, 1000);
        markSheet(curMin);
      } else if(savedEnd){
        localStorage.removeItem(LS_END);
      }
    } catch(e){}
  })();
  // 观看日志: 成员看视频时, 每 10 秒往服务器报一次看到哪 + 这 10 秒实际播了多久;
  // 暂停、播完、切后台、关页面时再补报一次. 只记成员, 管理员不记 (服务器那边也拦一道).
  // played 只累计真正播的时间: 快进跳过的部分不算 (一次最多记 2 秒), 倒回去重看不扣.
  // 用 sendBeacon 发 (关页面也能发出去), 没有 sendBeacon 就用 fetch + keepalive.
  (function(){
    var parts = window.location.pathname.split('/').filter(Boolean);
    var prefix = parts.length ? '/' + parts[0] : '';
    var vid = parts.length > 2 ? parts[2] : '';
    if(!vid) return;
    var played = 0, lastT = -1;
    function send(){
      if(!v.duration) return;
      var body = JSON.stringify({vid: vid, position: v.currentTime, duration: v.duration, delta: played});
      played = 0;
      if(navigator.sendBeacon){
        navigator.sendBeacon(prefix + '/api/watch', new Blob([body], {type: 'application/json'}));
      } else {
        fetch(prefix + '/api/watch', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: body, credentials: 'same-origin', keepalive: true}).catch(function(){});
      }
    }
    v.addEventListener('timeupdate', function(){
      if(!v.paused && isFinite(v.currentTime)){
        if(lastT >= 0 && v.currentTime > lastT) played += Math.min(v.currentTime - lastT, 2);
        lastT = v.currentTime;
      }
    });
    v.addEventListener('play', function(){ lastT = v.currentTime; });
    v.addEventListener('pause', function(){ send(); });
    v.addEventListener('ended', function(){ send(); });
    document.addEventListener('visibilitychange', function(){ if(document.hidden) send(); });
    window.addEventListener('pagehide', function(){ send(); });
    setInterval(function(){ if(!v.paused) send(); }, 10000);
  })();
  // 连续播放 (v1.34): 播完自动跳下一个. 开关默认开, 状态记在 localStorage;
  // 下一个地址是播放页写在 #player 的 data-next 里 (服务器按播放列表算好);
  // 没下一个 (最后一个) 就停住. “退出连续播放”清掉服务器的播放列表, 回到只播当前这一个.
  (function(){
    var ctl = document.getElementById('contCtl');
    if(!ctl) return;
    var sw = document.getElementById('contSwitch'), knob = document.getElementById('contKnob'),
        exit = document.getElementById('exitCont');
    var nextUrl = (p.dataset && p.dataset.next) || '';
    var KEY = 'fv_cont_play';
    var on = true;
    try { on = localStorage.getItem(KEY) !== '0'; } catch(e){}
    function setSwitch(v){
      on = v;
      sw.classList.toggle('on', !!v);
      knob.style.left = v ? '22px' : '2px';
      try { localStorage.setItem(KEY, v ? '1' : '0'); } catch(e){}
    }
    function goNext(){
      if(!on || !nextUrl) return;
      window.location.href = nextUrl;
    }
    v.addEventListener('ended', goNext);
    // 开关: 点按切换; 拖动圆钮滑到哪边算哪边 (和定时开关同一套, iOS Safari 不用 preventDefault)
    var dragging = false, startX = 0, startLeft = 2, moved = 0, lastPointerEnd = 0;
    function px(e){ return e.touches ? e.touches[0].clientX : e.clientX; }
    sw.addEventListener('pointerdown', function(e){
      dragging = true; moved = 0; startX = px(e);
      startLeft = parseInt(knob.style.left || '2', 10);
      knob.style.transition = 'none';
      if(sw.setPointerCapture) sw.setPointerCapture(e.pointerId);
    });
    sw.addEventListener('pointermove', function(e){
      if(!dragging) return;
      var dx = px(e) - startX; moved = Math.max(moved, Math.abs(dx));
      knob.style.left = Math.max(2, Math.min(22, startLeft + dx)) + 'px';
    });
    function endDrag(){
      if(!dragging) return; dragging = false; knob.style.transition = 'left .18s';
      lastPointerEnd = Date.now();
      var cur = parseInt(knob.style.left || '2', 10);
      if(moved < 5){ setSwitch(!on); }
      else if(cur >= 12){ setSwitch(true); }
      else { setSwitch(false); }
    }
    sw.addEventListener('pointerup', endDrag);
    sw.addEventListener('pointercancel', function(){ dragging = false; knob.style.transition = 'left .18s'; knob.style.left = (on ? '22px' : '2px'); });
    sw.addEventListener('click', function(){
      if(Date.now() - lastPointerEnd < 500) return;
      setSwitch(!on);
    });
    // 整个按钮点文字也切换 (开关本身除外, 免得重复)
    ctl.addEventListener('click', function(e){
      if(e.target.closest('#contSwitch')) return;
      setSwitch(!on);
    });
    if(exit){
      exit.addEventListener('click', function(e){
        e.preventDefault();
        var parts = window.location.pathname.split('/').filter(Boolean);
        var prefix = parts.length ? '/' + parts[0] : '';
        fetch(prefix + '/api/playlist/clear', {method:'POST', credentials:'same-origin'}).catch(function(){});
        window.location.href = window.location.pathname.split('?')[0];
      });
    }
    setSwitch(on);
  })();
  syncPlay(); syncMute(); syncTime();
})();
</script>"""

@app.route("/play/<vid>")
@login_required
def play(vid):
    v = find_video(vid)
    if not v or not can_view(v):
        abort(404)
    if role() == "member":
        mark_seen(session.get("user", ""), vid)
    cfg = load_config()
    # 连续播放 (v1.34): 带 ?pl=1 进来且 session 里有播放列表、当前视频在列表里, 才算在连续播放中
    cont = None
    if request.args.get("pl", "") == "1":
        cp = session.get("cont_play") or {}
        vids = cp.get("vids") or []
        if vid in vids:
            idx = vids.index(vid)
            nxt = vids[idx + 1] if idx + 1 < len(vids) else None
            cont = {"label": cp.get("label", ""), "idx": idx, "total": len(vids),
                    "next": (secret_prefix() + f"/play/{nxt}?pl=1") if nxt else None}
    dl = f'<a class="btn" href="/download/{vid}">保存到本地</a>' if cfg.get("allow_download") else '<span class="muted">下载已关闭</span>'
    if v.get("kind") == "photo":
        _media = f'<img src="/stream/{vid}" style="width:100%;border-radius:12px" alt="{v["title"]}">'
        timer_ctl = ""
        timer_sheet = ""
        cont_ctl = ""
        cont_bar = ""
        cont_next_btn = ""
    else:
        # 自定义播放器: 静音左上, 全屏右上 (和原来系统播放器对换); 全屏强制横屏
        _media = f'''<div class="player" id="player" data-next="{(cont or {}).get("next") or ""}"><video id="pv" playsinline preload="metadata" poster="/thumb/{vid}" src="/stream/{vid}"></video>
        <button class="pbtn mute" id="btnMute" aria-label="静音"><svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5" fill="#fff" stroke="none"></polygon><path d="M15.5 8.5a5 5 0 0 1 0 7"></path><path d="M18.5 5.5a9 9 0 0 1 0 13"></path></svg></button>
        <button class="pbtn fs" id="btnFs" aria-label="全屏">⤢</button>
        <div class="pcenter" id="pcenter"><button id="btnBack" aria-label="后退10秒"><svg viewBox="0 0 24 24" width="30" height="30" fill="none" stroke="#fff" stroke-width="1.8"><path d="M12 4.5a7.5 7.5 0 1 1-7 4.6" stroke-linecap="round"/><path d="M4.5 3.5v5h5" stroke-linecap="round" stroke-linejoin="round"/><text x="12" y="15.5" text-anchor="middle" font-size="7.5" fill="#fff" stroke="none">10</text></svg></button><button class="pplay" id="btnPlay" aria-label="播放"><svg viewBox="0 0 24 24" width="30" height="30" fill="#fff"><path d="M8 5.5v13l11-6.5z"/></svg></button><button id="btnFwd" aria-label="前进10秒"><svg viewBox="0 0 24 24" width="30" height="30" fill="none" stroke="#fff" stroke-width="1.8"><path d="M12 4.5a7.5 7.5 0 1 0 7 4.6" stroke-linecap="round"/><path d="M19.5 3.5v5h-5" stroke-linecap="round" stroke-linejoin="round"/><text x="12" y="15.5" text-anchor="middle" font-size="7.5" fill="#fff" stroke="none">10</text></svg></button></div>
        <div class="pbar"><button class="pcast" id="btnCast" aria-label="投屏"><svg viewBox="0 0 24 24" width="20" height="20" fill="#fff"><path d="M21 3H3c-1.1 0-2 .9-2 2v3h2V5h18v14h-7v2h7c1.1 0 2-.9 2-2V5c0-1.1-.9-2-2-2zM1 18v3h3c0-1.66-1.34-3-3-3zm0-4v2c2.76 0 5 2.24 5 5h2c0-3.87-3.13-7-7-7zm0-4v2c4.97 0 9 4.03 9 9h2c0-6.08-4.92-11-11-11z"/></svg></button><span class="ptime" id="tCur">00:00</span><input type="range" id="seek" min="0" max="1000" value="0" step="1" aria-label="进度"><span class="ptime" id="tDur">--:--</span><button class="pcast" id="btnPip" aria-label="画中画"><svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="#fff" stroke-width="2"><rect x="3" y="5" width="18" height="14" rx="2"/><rect x="12" y="12" width="7" height="5" rx="1" fill="#fff" stroke="none"/></svg></button></div></div>'''
        # 定时关闭 (v1.28): 苹果拨动开关 + 底部卡片 + 滚轮; 所有人都能用 (管理员和家里人同一个播放页)
        timer_ctl = '''<div class="timer-btn" id="timerCtl"><span id="timerLabel">⏱ 定时关闭</span><div class="tswitch" id="tswitch"><div class="tknob" id="tknob"></div></div></div>'''
        timer_sheet = '''<div class="tsheet-mask" id="tsheetMask" style="display:none"></div>
<div class="tsheet" id="tsheet" style="display:none">
  <div class="tsheet-handle"></div>
  <div class="tsheet-title">定时关闭</div>
  <div class="tsheet-sub" id="tsheetSub">点一行设时长</div>
  <div class="tsheet-opts">
    <div class="topt" data-min="10">10分钟 <span class="tchk"></span></div>
    <div class="topt" data-min="30">30分钟 <span class="tchk"></span></div>
    <div class="topt" data-min="60">60分钟 <span class="tchk"></span></div>
    <div class="topt" id="tCustomRow">自定义… <span class="tarrow">›</span></div>
  </div>
  <div class="tpicker" id="tpicker" style="display:none">
    <div class="twheels">
      <div class="twheel" id="twheelH"></div><span class="twunit">小时</span>
      <div class="twheel" id="twheelM"></div><span class="twunit">分钟</span>
    </div>
    <button class="tbtn-primary" id="tpickerOk">确定</button>
  </div>
  <div class="tstop" id="tStop" style="display:none">取消定时</div>
  <button class="tbtn-cancel" id="tsheetCancel">取消</button>
</div>'''
        # 连续播放开关 + 状态条 (只在连续播放中出现): 开关复用定时那个苹果开关样式
        cont_ctl = ""
        cont_bar = ""
        cont_next_btn = ""
        if cont:
            cont_ctl = '''<div class="timer-btn" id="contCtl"><span>▶ 连续播放</span><div class="tswitch" id="contSwitch"><div class="tknob" id="contKnob"></div></div></div>'''
            if cont["next"]:
                cont_next_btn = f'<a class="btn ghost" id="nextBtn" href="{cont["next"]}">下一个 ›</a>'
            cont_bar = f'''<p class="cont-bar">正在连续播放：{cont["label"]}（第 {cont["idx"] + 1} / {cont["total"]} 个） <a href="#" id="exitCont">退出连续播放</a></p>'''
    body = f"""<a class="back" href="/">← 回列表</a>
    <div class="card"><span class="tag">{v.get('tag', GENERAL_TAG)}</span> {f'<span class="tag">{vis_label(v)}</span>' if role()=='admin' else ''}{ex_badge(v)}<h1>{v['title']}</h1><p class="muted">{dur_label(v)} · {fmt_size(v.get('size',0))} · {v.get('created','')[:10]}</p>
    {cont_bar}
    {_media}
    <div class="row">{dl}
    {timer_ctl}
    {cont_ctl}
    {cont_next_btn}
    {'<a class="btn ghost" href="/admin/videos">管理这个视频</a>' if role()=='admin' else ''}</div>
    <p class="muted small">在线播是边下边播，拖进度条不用等下完；保存到本地后，没网也能看。</p></div>
    {timer_sheet}""" + PLAYER_JS
    return page(v["title"], body)

@app.route("/stream/<vid>")
@login_required
def stream(vid):
    v = find_video(vid)
    if not v or not can_view(v):
        abort(404)
    path = os.path.join(VIDEOS_DIR, v["filename"])
    if not os.path.exists(path):
        abort(404)
    size = os.path.getsize(path)
    mime = "video/mp4"
    if v["filename"].lower().endswith(".webm"):
        mime = "video/webm"
    elif v["filename"].lower().endswith(".mov"):
        mime = "video/quicktime"
    elif v["filename"].lower().endswith((".jpg", ".jpeg")):
        mime = "image/jpeg"
    # send_file + conditional=True 让 Werkzeug 原生处理 Range (断点续播/拖进度条),
    # 流式读盘, 不把整段读进内存; 拖动时响应更快
    return send_file(path, mimetype=mime, conditional=True)

@app.route("/api/cast_url/<vid>")
@login_required
def api_cast_url(vid):
    # 播放页投屏按钮用: 返回一个 10 分钟有效的签名链接, 电视/Chromecast 直接拉这个链接播, 不用登录.
    v = find_video(vid)
    if not v or not can_view(v):
        abort(404)
    exp = int(time.time()) + 600
    sig = _cast_sig(vid, exp)
    url = request.host_url.rstrip("/") + secret_prefix() + f"/cast/{vid}?exp={exp}&sig={sig}"
    return jsonify({"url": url})

@app.route("/cast/<vid>")
def cast_stream(vid):
    # 电视/Chromecast 拉视频用的签名链接, 不用登录; 签名不对或过期就 403.
    v = find_video(vid)
    if not v:
        abort(404)
    exp = request.args.get("exp", "")
    sig = request.args.get("sig", "")
    try:
        exp_i = int(exp)
    except Exception:
        abort(403)
    if exp_i < int(time.time()):
        abort(403)
    if not sig or sig != _cast_sig(vid, exp):
        abort(403)
    path = os.path.join(VIDEOS_DIR, v["filename"])
    if not os.path.exists(path):
        abort(404)
    mime = "video/mp4"
    if v["filename"].lower().endswith(".webm"):
        mime = "video/webm"
    elif v["filename"].lower().endswith(".mov"):
        mime = "video/quicktime"
    return send_file(path, mimetype=mime, conditional=True)

@app.route("/download/<vid>")
@login_required
def download(vid):
    cfg = load_config()
    if not cfg.get("allow_download"):
        abort(403)
    v = find_video(vid)
    if not v or not can_view(v):
        abort(404)
    path = os.path.join(VIDEOS_DIR, v["filename"])
    return send_file(path, as_attachment=True, download_name=v["filename"])

# ---------- upload / manage (admin) ----------
# 断点续传 (上传页 JS, 单独放避免 f-string 花括号转义): 会话在服务端, 任何已登录设备都能看到;
# 传一半断了, 打开上传页在“未完成的上传”里点继续、选同一个文件就能接着传 (已传分片不重传);
# 回到前台自动续 (页面没被关掉时); 传的时候离开页面会提醒
UPLOAD_JS = """
<script>
(function(){
  var form = document.getElementById('upform');
  if(!form || !window.fetch || !window.FormData) return;
  var btn = document.getElementById('upbtn'), prog = document.getElementById('upprog'),
      bar = document.getElementById('upbar'), txt = document.getElementById('uptext'),
      pendingBox = document.getElementById('pending'), pendingList = document.getElementById('pendingList'),
      resumeFile = document.getElementById('resumeFile');
  var prefix = location.pathname;
  while(prefix.length > 1 && prefix.charAt(prefix.length-1) === '/'){ prefix = prefix.slice(0, -1); }
  if(prefix.slice(-7) === '/upload'){ prefix = prefix.slice(0, -7); }
  var CHUNK = 5*1024*1024;
  var activeUpload = null; // {file, uid, total, title, tag, vis, paused, done}
  var resumeSession = null;

  function fmtSize(n){ if(n>=1073741824) return (n/1073741824).toFixed(1)+' GB'; if(n>=1048576) return (n/1048576).toFixed(1)+' MB'; if(n>=1024) return Math.round(n/1024)+' KB'; return n+' B'; }
  function newUid(){ return (window.crypto && crypto.randomUUID) ? crypto.randomUUID() : (Date.now() + '-' + Math.random().toString(36).slice(2)); }
  function sleep(ms){ return new Promise(function(res){ setTimeout(res, ms); }); }
  function postForm(url, fd){ return fetch(url, {method:'POST', body:fd}).then(function(r){ return r.json().then(function(j){ return {r:r, j:j}; }); }); }

  // 读视频原时长 (浏览器读 metadata, 读不到就返回 0, 表示不校验; 照片读不到, 也是 0)
  function getDuration(file){
    return new Promise(function(res){
      var done = false;
      function fin(d){ if(done) return; done = true; res(d); }
      try{
        var v = document.createElement('video');
        v.preload = 'metadata';
        v.onloadedmetadata = function(){
          var d = v.duration;
          try{ URL.revokeObjectURL(v.src); }catch(e){}
          fin((typeof d === 'number' && isFinite(d) && d > 0) ? d : 0);
        };
        v.onerror = function(){ try{ URL.revokeObjectURL(v.src); }catch(e){} fin(0); };
        v.src = URL.createObjectURL(file);
        setTimeout(function(){ fin(0); }, 15000);
      }catch(e){ fin(0); }
    });
  }

  // 传一个文件 (新建或续传): 先问服务端哪些片已传, 只传缺的; 一片失败重试 3 次, 再失败就暂停, 回到页面自动续
  // forceFrom: 从第几片起强制重发 (时长对不上时用, 片大小对也可能是内容坏了, 得重发可疑的尾部片)
  // autoTries: 已经自动续传过几次 (时长对不上最多自动续 2 次, 再不行就停住等人手动点继续)
  function uploadFile(file, session, label, forceFrom, autoTries){
    var uid = session.uid, total = session.total;
    activeUpload = {file:file, uid:uid, total:total, title:session.title, tag:session.tag, vis:session.vis, duration:session.duration||0, paused:false, done:false};
    function setProg(i){
      var pct = total ? Math.round(i/total*100) : 0;
      bar.style.width = pct + '%';
      txt.textContent = (label||'') + file.name + ' ' + pct + '% (' + i + '/' + total + ' 片)';
    }
    prog.style.display = 'block';
    return fetch(prefix + '/upload/status?uid=' + encodeURIComponent(uid)).then(function(r){ return r.json(); }).then(function(st){
      var have = {};
      if(st && st.ok && st.uploaded){ st.uploaded.forEach(function(i){ have[i]=1; }); }
      if(typeof forceFrom === 'number'){
        for(var k=forceFrom;k<total;k++){ delete have[k]; }
      }
      var uploadedNow = Object.keys(have).length;
      setProg(uploadedNow);
      var chain = Promise.resolve();
      for(var i=0;i<total;i++){
        if(have[i]) continue;
        (function(i){
          chain = chain.then(function(){
            var attempt = 0;
            function tryOnce(){
              var fd = new FormData();
              fd.append('uid', uid); fd.append('idx', i); fd.append('total', total);
              fd.append('filename', file.name);
              fd.append('chunk', file.slice(i*CHUNK, (i+1)*CHUNK), 'chunk');
              return fetch(prefix + '/upload/chunk', {method:'POST', body:fd}).then(function(r){
                if(!r.ok) throw new Error('HTTP ' + r.status);
                return r.json();
              }).then(function(j){
                if(!j || !j.ok) throw new Error((j && j.error) || '分片失败');
                uploadedNow++; setProg(uploadedNow);
              }).catch(function(e){
                attempt++;
                if(attempt < 3){ return sleep(1000*attempt).then(tryOnce); }
                throw e;
              });
            }
            return tryOnce();
          });
        })(i);
      }
      return chain.then(function(){
        txt.textContent = '正在拼 ' + file.name + '…';
        var fd = new FormData();
        fd.append('uid', uid); fd.append('filename', file.name); fd.append('total', total);
        fd.append('duration', session.duration || 0);
        fd.append('title', session.title || '');
        fd.append('tag', session.tag || '');
        (session.vis||[]).forEach(function(v){ fd.append('vis', v); });
        return fetch(prefix + '/upload/complete', {method:'POST', body:fd});
      }).then(function(r){ return r.json().then(function(j){ return {r:r, j:j}; }); }).then(function(o){
        if(o.j && o.j.ok){ activeUpload.done = true; return {ok:true, url:o.j.url}; }
        // 拼出来的时长对不上原视频: 不报错停住, 自动续传 (最多 2 次).
        // 估算断点: 实测时长 / 原时长 ≈ 好数据的比例, 从断点前一片起强制重发尾部片.
        if(o.j && (o.j.code === 'duration_short' || o.j.code === 'duration_unreadable')){
          var tries = (autoTries || 0) + 1;
          if(tries <= 2){
            var from = 0;
            if(o.j.code === 'duration_short' && o.j.expected > 0 && o.j.got >= 0){
              from = Math.max(0, Math.floor(total * o.j.got / o.j.expected) - 1);
            }
            txt.textContent = '视频不完整（传上来的只有 ' + Math.round(o.j.got || 0) + ' 秒，原视频 ' + Math.round(o.j.expected || 0) + ' 秒），正在自动续传第 ' + tries + ' 次…';
            return sleep(1000).then(function(){
              return uploadFile(file, session, '自动续传：', from, tries);
            });
          }
        }
        throw new Error((o.j && o.j.error) || ('HTTP ' + o.r.status));
      });
    }).catch(function(e){
      if(activeUpload){ activeUpload.paused = true; }
      txt.textContent = '已暂停：' + file.name + '（' + e.message + '）。回到这个页面会自动接着传，也可以去“未完成的上传”里点继续。';
      throw e;
    });
  }

  // 新建上传: 先建会话, 再传 (把浏览器读到的原视频时长也带上, 服务端拼完验总时长用)
  function startNewUpload(file, idx, totalFiles, titleOne, tag, vis, duration){
    var total = Math.max(1, Math.ceil(file.size / CHUNK));
    var uid = newUid();
    var fd = new FormData();
    fd.append('uid', uid); fd.append('filename', file.name);
    fd.append('size', file.size); fd.append('total', total);
    fd.append('duration', duration || 0);
    fd.append('title', (totalFiles===1) ? titleOne : '');
    fd.append('tag', tag);
    vis.forEach(function(v){ fd.append('vis', v); });
    return postForm(prefix + '/upload/start', fd).then(function(o){
      if(!o.j || !o.j.ok) throw new Error((o.j && o.j.error) || '建上传失败');
      return uploadFile(file, {uid:uid, total:total, title:(totalFiles===1)?titleOne:'', tag:tag, vis:vis, duration:duration||0}, '正在传第 '+(idx+1)+'/'+totalFiles+' 个：');
    });
  }

  // 未完成列表 (打开上传页自动查; 电脑和手机上都能看到)
  function loadPending(){
    if(!pendingBox || !pendingList) return;
    fetch(prefix + '/upload/sessions').then(function(r){ return r.json(); }).then(function(j){
      var list = (j && j.ok && j.sessions) ? j.sessions : [];
      if(!list.length){ pendingBox.style.display='none'; return; }
      pendingBox.style.display='block';
      pendingList.innerHTML = '';
      list.forEach(function(s){
        var pct = s.total ? Math.round(s.uploaded/s.total*100) : 0;
        var div = document.createElement('div');
        div.style.cssText = 'border:1px solid #334;padding:10px;border-radius:8px;margin:8px 0';
        var b = document.createElement('b'); b.textContent = s.filename;
        var s1 = document.createElement('span'); s1.className='muted small'; s1.textContent = ' ' + fmtSize(s.size);
        var s2 = document.createElement('span'); s2.className='muted small'; s2.textContent = '已传 ' + s.uploaded + '/' + s.total + ' 片 (' + pct + '%)';
        var b1 = document.createElement('button'); b1.className='btn small'; b1.textContent='继续传'; b1.style.marginRight='8px';
        b1.onclick = function(){ resumeSession = s; resumeFile.click(); };
        var b2 = document.createElement('button'); b2.className='btn small ghost'; b2.textContent='取消';
        b2.onclick = function(){
          if(!confirm('取消这个没传完的上传？已传的分片会删掉。')) return;
          var fd = new FormData(); fd.append('uid', s.uid);
          postForm(prefix + '/upload/cancel', fd).then(function(){ loadPending(); });
        };
        div.appendChild(b); div.appendChild(s1);
        div.appendChild(document.createElement('br')); div.appendChild(s2);
        div.appendChild(document.createElement('br'));
        div.appendChild(b1); div.appendChild(b2);
        pendingList.appendChild(div);
      });
    }).catch(function(){});
  }

  // 续传: 选文件, 核对名字+大小, 只传缺的片
  if(resumeFile){
    resumeFile.addEventListener('change', function(){
      var file = resumeFile.files && resumeFile.files[0];
      var s = resumeSession;
      resumeSession = null; resumeFile.value = '';
      if(!file || !s) return;
      if(file.name !== s.filename || file.size !== s.size){
        alert('请选同一个文件：' + s.filename + '（' + fmtSize(s.size) + '）。你选的是 ' + file.name + '（' + fmtSize(file.size) + '）。');
        return;
      }
      btn.disabled = true; prog.style.display='block';
      uploadFile(file, {uid:s.uid, total:s.total, title:s.title||'', tag:s.tag||'', vis:s.vis||[], duration:s.duration||0}, '续传：').then(function(o){
        if(o && o.ok){ txt.textContent='传完了，正在跳到播放页…'; setTimeout(function(){ location.href=o.url; }, 600); }
      }).catch(function(){ btn.disabled=false; loadPending(); });
    });
  }

  // 回到前台自动续 (页面没被关掉、文件还在内存里时)
  document.addEventListener('visibilitychange', function(){
    if(document.visibilityState === 'visible' && activeUpload && activeUpload.paused && !activeUpload.done){
      var a = activeUpload;
      txt.textContent = '回到页面，自动接着传 ' + a.file.name + '…';
      activeUpload.paused = false;
      uploadFile(a.file, {uid:a.uid, total:a.total, title:a.title, tag:a.tag, vis:a.vis, duration:a.duration||0}, '续传：').then(function(o){
        if(o && o.ok){ txt.textContent='传完了，正在跳到播放页…'; setTimeout(function(){ location.href=o.url; }, 600); }
      }).catch(function(){});
    }
  });

  // 传的时候离开页面要提醒
  window.addEventListener('beforeunload', function(e){
    if(activeUpload && !activeUpload.done){ e.preventDefault(); e.returnValue=''; }
  });

  form.addEventListener('submit', function(ev){
    var files = document.getElementById('upfile').files;
    if(!files || !files.length) return;
    ev.preventDefault();
    btn.disabled = true; prog.style.display='block';
    txt.textContent = '正在读视频时长…';
    var tag = document.getElementById('uptag').value;
    var vis = [];
    document.querySelectorAll('input[name=vis]:checked').forEach(function(c){ vis.push(c.value); });
    var titleOne = document.getElementById('uptitle').value;
    // 先读每个文件的原时长 (用于服务端拼完验总时长), 再一个一个传
    var durs = [];
    for(var f=0; f<files.length; f++){ durs.push(getDuration(files[f])); }
    Promise.all(durs).then(function(durations){
      var done=0, failed=0, firstUrl=null;
      var seq = Promise.resolve();
      for(var f=0; f<files.length; f++){
        (function(f){ seq = seq.then(function(){
          return startNewUpload(files[f], f, files.length, titleOne, tag, vis, durations[f]||0).then(function(o){
            if(o && o.ok){ done++; if(!firstUrl) firstUrl=o.url; }
          }).catch(function(e){ failed++; });
        }); })(f);
      }
      seq.then(function(){
        loadPending();
        if(failed===0){
          if(files.length===1 && firstUrl){ location.href=firstUrl; }
          else { txt.textContent='全部传完：'+done+' 个成功。正在回首页…'; setTimeout(function(){ location.href=prefix+'/'; }, 800); }
        } else {
          txt.textContent='传完：'+done+' 个成功，'+failed+' 个失败（失败的在“未完成的上传”里点继续就能接着传）。';
          btn.disabled=false;
          if(done>0) setTimeout(function(){ location.href=prefix+'/'; }, 2000);
        }
      });
    });
  });
  loadPending();
})();
</script>
"""

@app.route("/upload", methods=["GET", "POST"])
@admin_required
def upload():
    msg = ""
    if request.method == "POST":
        f = request.files.get("video")
        title = request.form.get("title", "").strip()
        if not f or not f.filename:
            msg = "先选一个视频文件。"
        else:
            ext = os.path.splitext(f.filename)[1].lower()
            if ext not in ALLOWED_EXT:
                msg = f"不支持 {ext}，请传 MP4 / MOV / WebM / M4V / HEIC。"
            else:
                vid = uuid.uuid4().hex[:12]
                tmp_path = os.path.join(VIDEOS_DIR, vid + ".upload" + ext)
                f.save(tmp_path)
                vid2, err = process_upload_file(tmp_path, f.filename, title,
                                                request.form.get("tag", "").strip(),
                                                request.form.getlist("vis"))
                if err:
                    msg = err
                else:
                    return redirect(f"/play/{vid2}")
    tag_opts = "".join(f'<option value="{x}">' for x in load_tags())
    _members = member_names()
    if _members:
        _boxes = "".join(f'<label class="check"><input type="checkbox" name="vis" value="{n}"> 仅 {n} 能看</label>' for n in _members)
        vis_html = f'<fieldset><legend>谁能看</legend><p class="muted small">勾了谁，就只有被勾的人能看；都不勾 = 谁都看不见（只有管理员能看）。</p><p><button type="button" class="btn small ghost" onclick="this.closest(\'fieldset\').querySelectorAll(\'input[name=vis]\').forEach(c=>c.checked=true)">全选</button></p>{_boxes}</fieldset>'
    else:
        vis_html = '<fieldset><legend>谁能看</legend><p class="muted small">还没加成员，现在传的视频只有管理员能看。先去成员管理加人，加好人再回来勾选谁能看。</p><p><a class="btn small ghost" href="/admin/members">去成员管理加人 →</a></p></fieldset>'
    body = f"""<a class="back" href="/">← 回首页</a><div class="card narrow"><h1>上传视频</h1><p class="muted">手机拍的 MP4 / MOV 直接传，MOV 自动转成 MP4；MP4 自动做 faststart（在线播秒开）；HEIC 照片自动转成 JPEG。大文件分片传，传完家里人就能看。</p>
    {'<p class="err">' + msg + '</p>' if msg else ''}
    <div id="pending" style="display:none;margin:12px 0"><h3 style="margin:0 0 4px">未完成的上传</h3><p class="muted small">传一半断了（关页面、切后台、断网），点“继续传”，再选同一个文件，就能接着传，已传的分片不用重传。电脑和手机上都能看到，哪个设备上有这个文件就能在哪个设备上接着传。</p><div id="pendingList"></div></div>
    <input type="file" id="resumeFile" style="display:none">
    <form method="post" enctype="multipart/form-data" id="upform"><label>视频文件（可一次选多个，批量传）<input type="file" name="video" id="upfile" accept="video/*,image/heic,image/heif" multiple required></label>
    <label>标题（只传一个文件时用，不填就用文件名；传多个时每个文件都用自己的文件名）<input name="title" id="uptitle" placeholder="比如：2026 春节家庭聚会"></label>
    <label>分类标签 <span class="muted small">输入已有的标签名，或写个新名字就新建一个；不填就归到大类</span><input name="tag" id="uptag" list="taglist" placeholder="不填就归到大类"><datalist id="taglist">{tag_opts}</datalist></label>
    {vis_html}
    <button class="btn big" id="upbtn">开始上传</button></form>
    <div id="upprog" style="display:none;margin-top:12px"><div style="height:10px;background:#223;border-radius:5px;overflow:hidden"><div id="upbar" style="height:100%;width:0%;background:#2f7df6"></div></div><p class="muted small" id="uptext">准备上传…</p></div>
    <p class="muted small">大文件分片传；传一半断了不用怕，打开上传页就能在“未完成的上传”里接着传，已传的分片不用重传。传的时候别关页面，离开时会提醒。</p></div>"""
    body += UPLOAD_JS
    return page("上传视频", body)

# ---- 断点续传: 上传会话存在服务端 (data/tmp/<uid>/meta.json), 任何已登录的设备都能看到并续传 ----
SESSION_TTL = 7 * 24 * 3600  # 没传完的上传 7 天后过期清理

def _meta_path(uid):
    return os.path.join(TMP_DIR, uid, "meta.json")

def _save_meta(uid, meta):
    meta["updated_at"] = time.time()
    try:
        with open(_meta_path(uid), "w") as f:
            json.dump(meta, f, ensure_ascii=False)
    except Exception:
        pass

def _load_meta(uid):
    try:
        with open(_meta_path(uid)) as f:
            return json.load(f)
    except Exception:
        return None

def _part_idxs(uid):
    # 只认“大小对得上”的片: 传一半断了会留个半截 .part, 光认片号会把它当成已传,
    # 续传就跳过它、拼出来的文件就缺尾巴. 所以这里按 meta 里的 size/total 算每片应有的大小, 对不上就不算已传.
    d = os.path.join(TMP_DIR, uid)
    if not os.path.isdir(d):
        return []
    meta = _load_meta(uid)
    out = []
    for p in os.listdir(d):
        if p.endswith(".part"):
            try:
                idx = int(p.split(".")[0])
            except Exception:
                continue
            if meta and meta.get("size") and meta.get("total"):
                if os.path.getsize(os.path.join(d, p)) != _expected_chunk_size(meta, idx):
                    continue
            out.append(idx)
    return sorted(out)

def _expected_chunk_size(meta, idx):
    # 第 idx 片应有的字节数: 前面的片都是 5MB, 最后一片是剩下的
    total = int(meta.get("total", 1))
    size = int(meta.get("size", 0))
    if idx < total - 1:
        return CHUNK_SIZE
    return size - (total - 1) * CHUNK_SIZE

def _cleanup_old_sessions():
    # 删掉 7 天没动过的未完成上传 (meta 里的 updated_at, 没 meta 的按目录 mtime)
    if not os.path.isdir(TMP_DIR):
        return
    now = time.time()
    for name in os.listdir(TMP_DIR):
        d = os.path.join(TMP_DIR, name)
        if not os.path.isdir(d):
            continue
        meta = _load_meta(name)
        ts = meta.get("updated_at", 0) if meta else os.path.getmtime(d)
        if now - ts > SESSION_TTL:
            shutil.rmtree(d, ignore_errors=True)

@app.route("/upload/start", methods=["POST"])
@admin_required
def upload_start():
    # 建一个上传会话 (断点续传用): 客户端先调这个拿 uid, 再一片一片传; 断了以后凭 uid + 文件名/大小就能续
    uid = (request.form.get("uid") or "").strip()
    filename = (request.form.get("filename") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-_]{0,63}", uid) or not filename:
        return jsonify({"ok": False, "error": "参数不对"}), 400
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_EXT:
        return jsonify({"ok": False, "error": f"不支持 {ext}，请传 MP4 / MOV / WebM / M4V / HEIC。"}), 400
    try:
        size = int(request.form.get("size", "0"))
        total = int(request.form.get("total", "1"))
    except Exception:
        return jsonify({"ok": False, "error": "参数不对"}), 400
    if size <= 0 or total < 1 or total > 2000:
        return jsonify({"ok": False, "error": "参数不对"}), 400
    d = os.path.join(TMP_DIR, uid)
    os.makedirs(d, exist_ok=True)
    meta = _load_meta(uid) or {}
    try:
        _dur = float(request.form.get("duration", "0") or 0)
    except Exception:
        _dur = 0
    meta.update({
        "uid": uid, "filename": filename, "size": size, "total": total,
        "duration": _dur if _dur > 0 else 0,
        "title": request.form.get("title", "").strip(),
        "tag": request.form.get("tag", "").strip(),
        "vis": request.form.getlist("vis"),
        "created_at": meta.get("created_at", time.time()),
    })
    _save_meta(uid, meta)
    return jsonify({"ok": True, "uid": uid})

@app.route("/upload/sessions")
@admin_required
def upload_sessions():
    # 列出没传完的上传 (任何已登录设备都能看到, 哪个设备上有这个文件就能在哪个设备上续传)
    _cleanup_old_sessions()
    out = []
    if os.path.isdir(TMP_DIR):
        for name in sorted(os.listdir(TMP_DIR)):
            meta = _load_meta(name)
            if not meta:
                continue
            out.append({
                "uid": name, "filename": meta.get("filename", ""),
                "size": meta.get("size", 0), "total": meta.get("total", 0),
                "duration": meta.get("duration", 0),
                "uploaded": len(_part_idxs(name)),
                "title": meta.get("title", ""), "tag": meta.get("tag", ""),
                "vis": meta.get("vis", []),
                "created_at": meta.get("created_at", 0), "updated_at": meta.get("updated_at", 0),
            })
    out.sort(key=lambda s: s.get("updated_at", 0), reverse=True)
    return jsonify({"ok": True, "sessions": out})

@app.route("/upload/status")
@admin_required
def upload_status():
    # 续传时查哪些片已传, 只传缺的
    uid = (request.args.get("uid") or "").strip()
    meta = _load_meta(uid) if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-_]{0,63}", uid) else None
    if not meta:
        return jsonify({"ok": False, "error": "没有这个上传"}), 404
    return jsonify({"ok": True, "uid": uid, "total": meta.get("total", 0), "uploaded": _part_idxs(uid)})

@app.route("/upload/cancel", methods=["POST"])
@admin_required
def upload_cancel():
    uid = (request.form.get("uid") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-_]{0,63}", uid):
        return jsonify({"ok": False, "error": "参数不对"}), 400
    shutil.rmtree(os.path.join(TMP_DIR, uid), ignore_errors=True)
    return jsonify({"ok": True})

@app.route("/upload/chunk", methods=["POST"])
@admin_required
def upload_chunk():
    # 分片上传: 一片 5MB, 存到 data/tmp/<uid>/<idx>.part, 拼完再处理
    uid = (request.form.get("uid") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-_]{0,63}", uid):
        return jsonify({"ok": False, "error": "bad uid"}), 400
    try:
        idx = int(request.form.get("idx", "0"))
        total = int(request.form.get("total", "1"))
    except Exception:
        return jsonify({"ok": False, "error": "bad idx"}), 400
    if idx < 0 or idx >= total or total < 1 or total > 2000:
        return jsonify({"ok": False, "error": "bad range"}), 400
    f = request.files.get("chunk")
    if not f:
        return jsonify({"ok": False, "error": "no chunk"}), 400
    d = os.path.join(TMP_DIR, uid)
    os.makedirs(d, exist_ok=True)
    part_path = os.path.join(d, f"{idx}.part")
    meta = _load_meta(uid)
    if meta and meta.get("size") and meta.get("total"):
        # 已传过的片不用重传 (断点续传): 比一下大小, 对得上就直接认
        if idx < meta["total"] - 1:
            expect = CHUNK_SIZE
        else:
            expect = meta["size"] - (meta["total"] - 1) * CHUNK_SIZE
        if os.path.exists(part_path) and os.path.getsize(part_path) == expect:
            _save_meta(uid, meta)  # 刷新 updated_at
            return jsonify({"ok": True, "received": idx, "dup": True})
    f.save(part_path)
    # 刚收到的片也要验大小: 传一半断了会留个半截 .part, 不验就把它当成已传, 拼出来的文件就缺尾巴.
    # 对不上就删掉、报失败, 让客户端重传这一片.
    if meta and meta.get("size") and meta.get("total"):
        if os.path.getsize(part_path) != _expected_chunk_size(meta, idx):
            try:
                os.remove(part_path)
            except Exception:
                pass
            return jsonify({"ok": False, "error": "分片没传全，请重试。"}), 400
    if meta:
        _save_meta(uid, meta)  # 刷新 updated_at
    else:
        # 没调 /upload/start 就直接传片 (老客户端): 顺手建个最小 meta, 让它也能出现在未完成列表里
        _save_meta(uid, {
            "uid": uid,
            "filename": (request.form.get("filename") or "").strip(),
            "size": 0, "total": total,
            "title": "", "tag": "", "vis": [],
            "created_at": time.time(),
        })
    return jsonify({"ok": True, "received": idx})

@app.route("/upload/complete", methods=["POST"])
@admin_required
def upload_complete():
    uid = (request.form.get("uid") or "").strip()
    filename = (request.form.get("filename") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-_]{0,63}", uid) or not filename:
        return jsonify({"ok": False, "error": "参数不对"}), 400
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_EXT:
        return jsonify({"ok": False, "error": f"不支持 {ext}，请传 MP4 / MOV / WebM / M4V / HEIC。"}), 400
    d = os.path.join(TMP_DIR, uid)
    if not os.path.isdir(d):
        return jsonify({"ok": False, "error": "还没收到任何分片，请重新上传。"}), 400
    meta = _load_meta(uid)
    total = 0
    if meta and meta.get("total"):
        total = int(meta["total"])
    else:
        try:
            total = int(request.form.get("total", "0"))
        except Exception:
            total = 0
    # 按序号拼起来, 缺片或有半截片就报错 (只认大小对得上的片, 不然缺了尾巴的片也会被当成完整文件拼出来).
    # 注意: 这里不删会话, 用户回上传页在“未完成的上传”里点继续, 只补传缺的片.
    idxs = _part_idxs(uid)
    if total > 0:
        if idxs != list(range(total)):
            return jsonify({"ok": False, "error": f"分片不完整，还差 {total - len(idxs)} 片，请把缺的片传完再点完成。"}), 400
    elif idxs != list(range(len(idxs))):
        return jsonify({"ok": False, "error": "分片不完整，请重新上传。"}), 400
    # 先拼到临时区的草稿文件 (在会话目录里, 不进视频目录), 验完时长、对上了才挪进视频目录.
    # 顺序就是: 核对时长 -> 时长不对不拼视频 -> 直到完整再拼. 验不过的草稿直接删掉, 分片会话留着续传.
    vid = uuid.uuid4().hex[:12]
    scratch = os.path.join(d, "assembled" + ext)
    try:
        with open(scratch, "wb") as out:
            for i in sorted(idxs):
                with open(os.path.join(d, f"{i}.part"), "rb") as pf:
                    shutil.copyfileobj(pf, out)
    except Exception as e:
        return jsonify({"ok": False, "error": f"拼文件失败: {e}"}), 500
    # 在草稿上验总时长 (v1.39): 浏览器报的原视频时长 vs 拼出来的文件实测时长.
    # 对不上就是没传全 -- 片大小对也可能是内容坏了, 光验大小拦不住.
    # 期望时长优先用这次 complete 请求里带的 (客户端最新读到的, 能纠正 start 时写错的值), 没有再用 meta 里的.
    expected = 0
    try:
        expected = float(request.form.get("duration", "0") or 0)
    except Exception:
        expected = 0
    if not expected and meta and meta.get("duration"):
        try:
            expected = float(meta["duration"])
        except Exception:
            expected = 0
    if expected > 0:
        got = _probe_seconds(scratch)
        if got is None:
            try:
                os.remove(scratch)
            except Exception:
                pass
            return jsonify({"ok": False, "code": "duration_unreadable", "expected": expected, "got": 0,
                            "error": "传上来的文件读不出时长，可能是没传全，正在自动续传。"}), 400
        tol = max(2.0, expected * 0.02)
        if got < expected - tol:
            try:
                os.remove(scratch)
            except Exception:
                pass
            return jsonify({"ok": False, "code": "duration_short", "expected": expected, "got": got,
                            "error": f"视频不完整：传上来的只有 {got:.0f} 秒，原视频 {expected:.0f} 秒，正在自动续传。"}), 400
    # 时长对上了, 才把草稿挪进视频目录、删会话, 再走转码/建记录
    tmp_path = os.path.join(VIDEOS_DIR, vid + ".upload" + ext)
    try:
        shutil.move(scratch, tmp_path)
    except Exception as e:
        return jsonify({"ok": False, "error": f"保存文件失败: {e}"}), 500
    shutil.rmtree(d, ignore_errors=True)
    vid2, err = process_upload_file(tmp_path, filename,
                                    request.form.get("title", "").strip(),
                                    request.form.get("tag", "").strip(),
                                    request.form.getlist("vis"))
    if err:
        return jsonify({"ok": False, "error": err}), 400
    return jsonify({"ok": True, "url": f"{secret_prefix()}/play/{vid2}"})

@app.route("/admin")
@admin_required
def admin_home():
    vs = load_videos()
    total = sum(v.get("size", 0) for v in vs)
    d = disk_info()
    body = f"""<a class="back" href="/">← 回首页</a><h1>管理</h1><div class="stat"><span>视频 {len(vs)} 个</span><span>共 {fmt_size(total)}</span><span id="diskfree">磁盘剩余 {d['free']}</span></div>
    <script>(function(){{var el=document.getElementById('diskfree');if(!el)return;function up(){{fetch('{secret_prefix()}/api/disk').then(function(r){{return r.json();}}).then(function(j){{if(j&&j.free)el.textContent='磁盘剩余 '+j.free+'（总 '+j.total+'，已用 '+j.used+'）';}}).catch(function(){{}});}}setInterval(up,5000);}})();</script>
    <div class="menu">
    <a class="mitem" href="/upload"><b>上传视频</b><span>把新拍的视频传上来</span></a>
    <a class="mitem" href="/admin/videos"><b>视频管理</b><span>改名、删除视频、改谁能看</span></a>
    <a class="mitem" href="/admin/visibility"><b>成员可见</b><span>看每个人能看哪些视频，随时调整</span></a>
    <a class="mitem" href="/admin/tags"><b>标签管理</b><span>自己建标签，没填标签的视频都归到大类</span></a>
    <a class="mitem" href="/admin/members"><b>成员管理</b><span>给家里人建名字和密码；删人、改密码后那人立刻进不来</span></a>
    <a class="mitem" href="/admin/watchlog"><b>观看日志</b><span>看每个人看了哪些视频、看到哪里、有没有看完</span></a>
    <a class="mitem" href="/admin/backup"><b>备份数据</b><span>下载到手机/电脑，或存在服务器指定目录</span></a>
    <a class="mitem" href="/admin/settings"><b>系统设置</b><span>改名字、改管理密码、改域名端口、开关下载</span></a>
    <a class="mitem" href="/admin/migrate"><b>迁移备份</b><span>导出整包、导入恢复、换服务器</span></a>
    </div>"""
    return page("管理", body)

@app.route("/admin/tags", methods=["GET", "POST"])
@admin_required
def admin_tags():
    cfg = load_config()
    tags = cfg.get("tags", [])
    msg = ""
    if request.method == "POST":
        act = request.form.get("action")
        name = request.form.get("name", "").strip()
        if act == "add":
            if not name:
                msg = "先输入标签名字。"
            elif name == GENERAL_TAG:
                msg = "“大类”是留给没填标签的视频的，不用建。"
            elif name in tags:
                msg = "这个标签已经有了。"
            elif len(name) > 20:
                msg = "标签名字最多 20 个字。"
            else:
                tags.append(name)
                cfg["tags"] = tags
                save_config(cfg)
                return redirect("/admin/tags")
        elif act == "del":
            if name in tags:
                tags.remove(name)
                cfg["tags"] = tags
                save_config(cfg)
                vs = load_videos()
                for v in vs:
                    if v.get("tag") == name:
                        v["tag"] = GENERAL_TAG
                save_videos(vs)
                return redirect("/admin/tags")
    from collections import Counter
    counts = Counter(v.get("tag", GENERAL_TAG) for v in load_videos())
    rows = f"""<div class="vrow"><div><b>大类</b><br><span class="muted">{counts.get(GENERAL_TAG, 0)} 个视频</span></div>
        <div class="vrow-act"><a href="/admin/tags/detail?tag={urlquote(GENERAL_TAG, safe='')}">管理视频 ›</a></div></div>"""
    for tg in tags:
        rows += f"""<div class="vrow"><div><b>{tg}</b><br><span class="muted">{counts.get(tg, 0)} 个视频</span></div>
        <div class="vrow-act"><a href="/admin/tags/detail?tag={urlquote(tg, safe='')}">管理视频 ›</a>
        <form method="post"><input type="hidden" name="action" value="del"><input type="hidden" name="name" value="{tg}">
        <button class="btn small danger">删除</button></form></div></div>"""
    if not tags:
        rows += '<div class="empty">还没有自己建的标签，在下面输入名字建一个。</div>'
    body = f"""<a class="back" href="/admin">← 回管理</a><h1>标签管理</h1>
    <p class="muted">标签是你自己建的，上传时填标签名字就能归到这个分类；没填标签的视频都归到“大类”，显示在首页最上面。点“管理视频”进去，勾选视频就能改分组。</p>
    {'<p class="err">' + msg + '</p>' if msg else ''}
    {rows}
    <div class="card"><form method="post"><input type="hidden" name="action" value="add">
    <label>新建标签<input name="name" placeholder="比如：2026 春节" maxlength="20"></label>
    <button class="btn big">建立标签</button></form></div>"""
    return page("标签管理", body)

@app.route("/admin/tags/detail", methods=["GET", "POST"])
@admin_required
def admin_tag_detail():
    # 点进一个标签, 勾选视频改分组: 大类没分组的勾进来, 别的标签的勾过来, 已在这个标签里的取消勾选就回大类.
    cfg = load_config()
    tags = cfg.get("tags", [])
    name = (request.args.get("tag") or "").strip()
    if name != GENERAL_TAG and name not in tags:
        return redirect("/admin/tags")
    vs = load_videos()
    if request.method == "POST":
        want = set(request.form.getlist("vid"))
        for v in vs:
            if v["id"] in want:
                v["tag"] = name
            elif v.get("tag", GENERAL_TAG) == name:
                v["tag"] = GENERAL_TAG
        save_videos(vs)
        return redirect("/admin/tags/detail?tag=" + urlquote(name, safe=""))
    vs = newest_first(vs)
    in_tag = [v for v in vs if v.get("tag", GENERAL_TAG) == name]
    ungrouped = [v for v in vs if v.get("tag", GENERAL_TAG) == GENERAL_TAG] if name != GENERAL_TAG else []
    other = [v for v in vs if v.get("tag", GENERAL_TAG) not in (GENERAL_TAG, name)]
    def row(v, label=None, checked=False, move=False):
        _mv = f'<div class="move"><span class="tag">{v.get("tag", GENERAL_TAG)}</span><span class="arr">→</span><span class="tag">{name}</span></div>' if move else ""
        _box = f'<label class="check"><input type="checkbox" name="vid" value="{v["id"]}" {"checked" if checked else ""}> {label}</label>' if label else '<span class="muted small">已在大类里</span>'
        return f"""<div class="vrow"><img src="/thumb/{v['id']}"><div><span class="tag">{v.get('tag', GENERAL_TAG)}</span><b>{v['title']}</b>{ex_badge(v)}<br><span class="muted">{fmt_dur(v.get('duration'))} · {fmt_size(v.get('size',0))}</span>{_mv}{_box}</div></div>"""
    secs = ""
    if name != GENERAL_TAG:
        if ungrouped:
            secs += "<h2>大类（未分组）</h2>" + "".join(row(v, f"加到“{name}”") for v in ungrouped)
        if other:
            secs += "<h2>已分组的视频，改分组</h2>" + "".join(row(v, f"移到“{name}”", move=True) for v in other)
        if in_tag:
            secs += f"<h2>已在“{name}”里</h2>" + "".join(row(v, f"留在“{name}”", checked=True) for v in in_tag)
    else:
        if other:
            secs += "<h2>已分组的视频</h2>" + "".join(row(v, "移到大类", move=True) for v in other)
        if in_tag:
            secs += "<h2>已在大类里</h2>" + "".join(row(v) for v in in_tag)
    if not secs:
        secs = '<div class="empty">还没有视频。</div>'
    body = f"""<a class="back" href="/admin/tags">← 回标签管理</a><h1>标签：{name}</h1>
    <p class="muted">勾选的视频归到“{name}”；取消勾选的回到大类。保存立即生效。</p>
    <form method="post">{secs}<p><button class="btn big">保存</button></p></form>"""
    return page(f"标签：{name}", body)

BAD_NAME_CHARS = set("\"'<>|")

def bad_member_name(name):
    if not name or len(name) > 20:
        return "名字 1-20 个字。"
    if any(c in BAD_NAME_CHARS or ord(c) < 32 for c in name):
        return "名字里不能有 \" ' < > | 这些符号。"
    return ""

@app.route("/admin/members", methods=["GET", "POST"])
@admin_required
def admin_members():
    cfg = load_config()
    members = cfg.get("members", [])
    msg = ""
    if request.method == "POST":
        act = request.form.get("action")
        name = request.form.get("name", "").strip()
        if act == "add":
            pw = request.form.get("password", "")
            err = bad_member_name(name)
            if err:
                msg = err
            elif any(m.get("name") == name for m in members):
                msg = "这个名字已经有了，换一个。"
            elif len(pw) < 4:
                msg = "密码至少 4 位。"
            else:
                members.append({"name": name, "pass_hash": sha(pw)})
                cfg["members"] = members
                cfg["members_enabled"] = True
                save_config(cfg)
                return redirect("/admin/members")
        elif act == "del":
            # 删人: 他名下的可见范围不用动, 名字对不上任何人, 视频不会因此变公开.
            members = [m for m in members if m.get("name") != name]
            cfg["members"] = members
            save_config(cfg)
            return redirect("/admin/members")
        elif act == "chpass":
            pw = request.form.get("password", "")
            if len(pw) < 4:
                msg = "新密码至少 4 位。"
            else:
                for m in members:
                    if m.get("name") == name:
                        m["pass_hash"] = sha(pw)
                cfg["members"] = members
                save_config(cfg)
                return redirect("/admin/members")
        elif act == "rename":
            new = request.form.get("new_name", "").strip()
            err = bad_member_name(new)
            if err:
                msg = err
            elif new == name:
                msg = "新名字和现在的一样。"
            elif any(m.get("name") == new for m in members):
                msg = "这个名字已经有了，换一个。"
            else:
                for m in members:
                    if m.get("name") == name:
                        m["name"] = new
                cfg["members"] = members
                # 改名跟着走: 视频可见名单、已看记录、观看日志、推送订阅里的旧名字换成新名字
                vs = load_videos()
                for v in vs:
                    vt = v.get("visible_to") or []
                    if name in vt:
                        v["visible_to"] = [new if x == name else x for x in vt]
                save_videos(vs)
                seen = cfg.get("seen", {})
                if name in seen:
                    seen[new] = list(dict.fromkeys(list(seen.get(new, [])) + list(seen.pop(name))))
                subs = cfg.get("push_subs", {})
                if name in subs:
                    subs[new] = subs.pop(name)
                wl = load_watchlog()
                if name in wl:
                    wl[new] = wl.pop(name)
                    save_watchlog(wl)
                cfg["seen"] = seen
                cfg["push_subs"] = subs
                save_config(cfg)
                return redirect("/admin/members")
    vs = load_videos()
    rows = ""
    for m in members:
        n = m["name"]
        cnt = sum(1 for v in vs if n in (v.get("visible_to") or []))
        rows += f"""<div class="vrow"><div><b>{n}</b><br><span class="muted">能看 {cnt} 个视频</span></div>
        <div class="vrow-act"><form method="post" class="inline"><input type="hidden" name="action" value="chpass"><input type="hidden" name="name" value="{n}">
        <input type="password" name="password" placeholder="新密码，至少4位" style="width:130px" required><button class="btn small">改密码</button></form>
        <form method="post" class="inline" onsubmit="return confirm('改名后 {n} 要用新名字重新登录，原来看的视频、观看记录和提醒都跟着新名字走。确定改名吗？')"><input type="hidden" name="action" value="rename"><input type="hidden" name="name" value="{n}">
        <input name="new_name" placeholder="新名字" maxlength="20" style="width:90px" required><button class="btn small">改名</button></form>
        <form method="post" class="inline" onsubmit="return confirm('确定删除 {n} 吗？他立刻进不来，正在看的页面 10 秒内自动退回登录页。')"><input type="hidden" name="action" value="del"><input type="hidden" name="name" value="{n}"><button class="btn small danger">删除</button></form></div></div>"""
    body = f"""<a class="back" href="/admin">← 回管理</a><h1>成员管理</h1>
    <p class="muted">家里人每人一个名字和密码，都由你在这里建，他们自己建不了。删掉一个人、改了他的密码或名字，他正在看的页面 10 秒内自动退回登录页，再用原来的名字密码也进不来了；改名后他原来能看的视频、观看记录和提醒都跟着新名字走。</p>
    <p><a class="btn ghost" href="/admin/visibility">去成员可见，调整每人能看哪些视频 →</a></p>
    {'<p class="err">' + msg + '</p>' if msg else ''}
    {rows or '<div class="empty">还没加成员。在下面加第一个，加好后旧的家人密码就停用了，大家改用自己的名字密码登录。</div>'}
    <div class="card"><form method="post"><input type="hidden" name="action" value="add">
    <label>名字<input name="name" placeholder="比如：张三" maxlength="20" required></label>
    <label>密码<input type="password" name="password" placeholder="至少4位" required></label>
    <button class="btn big">添加成员</button></form></div>"""
    return page("成员管理", body)

@app.route("/admin/visibility", methods=["GET", "POST"])
@admin_required
def admin_visibility():
    cfg = load_config()
    members = cfg.get("members", [])
    names = [m.get("name", "") for m in members]
    vs = load_videos()
    if request.method == "POST":
        name = request.form.get("member", "")
        want = set(request.form.getlist("vid"))
        if name in names:
            for v in vs:
                vt = v.get("visible_to") or []
                if v["id"] in want:
                    if name not in vt:
                        vt.append(name)
                elif name in vt:
                    vt.remove(name)
                v["visible_to"] = vt
            save_videos(vs)
        return redirect("/admin/visibility?user=" + name)
    cur = request.args.get("user", "")
    if cur not in names:
        cur = names[0] if names else ""
    if not names:
        return page("成员可见", """<a class="back" href="/admin">← 回管理</a><h1>成员可见</h1>
        <div class="empty">还没加成员。先去 <a href="/admin/members">成员管理</a> 加人，加好再回来调每人能看哪些视频。</div>""")
    tabs = "".join(f'<a class="mtab on" href="/admin/visibility?user={n}">{n}</a>' if n == cur else f'<a class="mtab" href="/admin/visibility?user={n}">{n}</a>' for n in names)
    mine = sum(1 for v in vs if cur in (v.get("visible_to") or []))
    rows = ""
    for v in vs:
        vt = v.get("visible_to") or []
        chk = "checked" if cur in vt else ""
        _who = "、".join(vt) if vt else "谁都看不见"
        rows += f"""<div class="vrow"><img src="/thumb/{v['id']}"><div><span class="tag">{v.get('tag', GENERAL_TAG)}</span><b>{v['title']}</b>{ex_badge(v)}<br><span class="muted">能看：{_who}</span></div><div class="vrow-act"><label class="check"><input type="checkbox" name="vid" value="{v['id']}" {chk}> 能看</label></div></div>"""
    body = f"""<a class="back" href="/admin">← 回管理</a><h1>成员可见</h1>
    <p class="muted">看每个人能看哪些视频，随时勾选调整，保存立即生效。不勾的视频谁都看不见；勾了谁，就只有被勾的人能看。</p>
    <div class="mtabs">{tabs}</div>
    <p class="muted">{cur} 现在能看 {mine} 个视频。</p>
    <form method="post"><input type="hidden" name="member" value="{cur}">
    <p><button type="button" class="btn small ghost" onclick="document.querySelectorAll('input[name=vid]').forEach(c=>c.checked=true)">全选</button></p>
    {rows or '<div class="empty">还没有视频。</div>'}
    <p><button class="btn big">保存 {cur} 的可见范围</button></p></form>"""
    return page("成员可见", body)

@app.route("/admin/watchlog")
@admin_required
def admin_watchlog():
    # 观看日志: 管理员看每个人看了哪些视频、看到哪里、累计看了多久、有没有看完.
    # 只有管理员能进; 家里人互相看不到. 只记视频, 照片不记; 下载到本地看的不计入.
    cfg = load_config()
    members = cfg.get("members", [])
    names = [m.get("name", "") for m in members]
    if not names:
        return page("观看日志", """<a class="back" href="/admin">← 回管理</a><h1>观看日志</h1>
        <div class="empty">还没加成员。先去 <a href="/admin/members">成员管理</a> 加人，有人看了视频，这里才有记录。</div>""")
    cur = request.args.get("user", "")
    if cur not in names:
        cur = names[0]
    tabs = "".join(f'<a class="mtab on" href="/admin/watchlog?user={n}">{n}</a>' if n == cur else f'<a class="mtab" href="/admin/watchlog?user={n}">{n}</a>' for n in names)
    log = load_watchlog().get(cur, {})
    vs = {v["id"]: v for v in load_videos()}
    items = []
    for vid, rec in log.items():
        v = vs.get(vid)
        if not v:
            continue  # 视频删了就不显示, 记录还留着 (删人不删记录, 同理)
        items.append((rec.get("last", ""), v, rec))
    items.sort(key=lambda x: x[0], reverse=True)
    total_watched = sum(int(float(r.get("watched", 0))) for _, _, r in items)
    finished = sum(1 for _, _, r in items if r.get("finished"))
    rows = ""
    for last, v, rec in items:
        pos = float(rec.get("position", 0))
        dur = float(rec.get("duration", 0)) or float(v.get("duration") or 0)
        pct = int(pos / dur * 100) if dur > 0 else 0
        pct = max(0, min(100, pct))
        fin = bool(rec.get("finished"))
        badge = '<span class="tag" style="background:#16a34a;color:#fff">已看完</span>' if fin else '<span class="tag" style="background:#d97706;color:#fff">未看完</span>'
        bar = '#22c55e' if fin else '#f59e0b'
        rows += f"""<div class="vrow"><img src="/thumb/{v['id']}"><div><b>{v['title']}</b> {badge}<br>
        <div style="height:6px;background:var(--border);border-radius:3px;margin:8px 0;overflow:hidden"><div style="height:100%;width:{pct}%;background:{bar};border-radius:3px"></div></div>
        <span class="muted">看到 {fmt_dur(pos)} / {fmt_dur(dur)} · 累计 {_fmt_watch(rec.get('watched', 0))} · 最后看 {(rec.get('last', '') or '')[5:]}</span></div></div>"""
    body = f"""<a class="back" href="/admin">← 回管理</a><h1>观看日志</h1>
    <p class="muted">看每个人看了哪些视频、看到哪里、累计看了多久、有没有看完。看到 95% 以上算看完；只记视频，下载到本地看的、照片不计入。</p>
    <div class="mtabs">{tabs}</div>
    <p class="muted">{cur} 共看了 {len(items)} 个视频 · {finished} 个已看完 · 累计 {_fmt_watch(total_watched)}</p>
    {rows or '<div class="empty">' + cur + ' 还没看过视频。</div>'}
    <p class="muted small">只有管理员能看到观看日志；家里人互相看不到。</p>"""
    return page("观看日志", body)

# 视频管理底部的“一键保存可见”: 把每行可见范围的勾选状态一次发给服务器, 全部保存.
# 每行自己的“保存可见范围”还在, 只保存那一个视频; 这个是全部一起保存. __PREFIX__ 由 admin_videos() 换成实际的 UUID 前缀.
SAVE_ALL_VIS_JS = """<script>
function saveAllVis(){
  var data = {};
  document.querySelectorAll('form').forEach(function(f){
    var act = f.querySelector('input[name="action"]');
    if(!act || act.value !== 'visibility') return;
    var idEl = f.querySelector('input[name="id"]');
    if(!idEl) return;
    var want = [];
    f.querySelectorAll('input[name="vis"]:checked').forEach(function(c){ want.push(c.value); });
    data[idEl.value] = want;
  });
  fetch('__PREFIX__/admin/videos/visibility-all', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(data), credentials:'same-origin'})
    .then(function(r){ return r.json(); })
    .then(function(j){ alert(j && j.ok ? '全部视频的可见范围已保存。' : '保存失败，再试一次。'); })
    .catch(function(){ alert('保存失败，再试一次。'); });
}
</script>"""

@app.route("/admin/videos/visibility-all", methods=["POST"])
@admin_required
def admin_videos_visibility_all():
    # 一键保存全部视频的可见范围: 前端把每行勾选状态一次发过来.
    # 不在 JSON 里的视频不动; 名字只认现有成员, 勾了已删的人不算.
    try:
        d = request.get_json(force=True)
    except Exception:
        return jsonify({"ok": False}), 400
    if not isinstance(d, dict):
        return jsonify({"ok": False}), 400
    names = set(member_names())
    vs = load_videos()
    by_id = {v["id"]: v for v in vs}
    for vid, want in d.items():
        v = by_id.get(vid)
        if v is None or not isinstance(want, list):
            continue
        v["visible_to"] = [x for x in want if x in names]
    save_videos(vs)
    return jsonify({"ok": True})

@app.route("/admin/videos", methods=["GET", "POST"])
@admin_required
def admin_videos():
    if request.method == "POST":
        act = request.form.get("action")
        vid = request.form.get("id")
        vs = load_videos()
        if act == "delete":
            vs2 = []
            for v in vs:
                if v["id"] == vid:
                    for p in [os.path.join(VIDEOS_DIR, v["filename"]), os.path.join(THUMBS_DIR, v.get("thumb", ""))]:
                        try:
                            if p and os.path.exists(p):
                                os.remove(p)
                        except Exception:
                            pass
                else:
                    vs2.append(v)
            save_videos(vs2)
        elif act == "rename":
            for v in vs:
                if v["id"] == vid:
                    v["title"] = request.form.get("title", "").strip() or v["title"]
                    _nt = request.form.get("tag", "").strip()
                    if _nt:
                        v["tag"] = _nt
                        if _nt != GENERAL_TAG:
                            _cfg = load_config()
                            _tags = _cfg.get("tags", [])
                            if _nt not in _tags:
                                _tags.append(_nt)
                                _cfg["tags"] = _tags
                                save_config(_cfg)
            save_videos(vs)
        elif act == "visibility":
            want = [x for x in request.form.getlist("vis") if x in member_names()]
            for v in vs:
                if v["id"] == vid:
                    v["visible_to"] = want
            save_videos(vs)
        return redirect("/admin/videos")
    _names = member_names()
    rows = ""
    for v in newest_first(load_videos()):
        _vt = v.get("visible_to") or []
        _up = (" · 上传 " + v["created"][5:]) if v.get("created") else ""
        _boxes = "".join(f'<label class="check"><input type="checkbox" name="vis" value="{n}" {"checked" if n in _vt else ""}> {n}</label>' for n in _names) or '<span class="muted small">还没加成员</span>'
        rows += f"""<div class="vrow"><img src="/thumb/{v['id']}"><div><span class="tag">{v.get('tag', GENERAL_TAG)}</span><b>{v['title']}</b>{ex_badge(v)}<br><span class="muted">{fmt_dur(v.get('duration'))} · {fmt_size(v.get('size',0))} · 能看：{vis_label(v)}{_up}</span>
        <form method="post" class="inline"><input type="hidden" name="action" value="rename"><input type="hidden" name="id" value="{v['id']}">
        <input name="title" value="{v['title']}"><input name="tag" list="taglist" value="{v.get('tag', GENERAL_TAG)}" style="width:110px"><button class="btn small">改名/改标签</button></form>
        <form method="post" class="inline"><input type="hidden" name="action" value="visibility"><input type="hidden" name="id" value="{v['id']}">
        <span class="muted small">谁能看（都不勾 = 谁都看不见）：</span>{_boxes}<button class="btn small">保存可见范围</button></form></div>
        <div class="vrow-act"><a class="btn small ghost" href="/play/{v['id']}">播放</a>
        <form method="post" class="inline" onsubmit="return confirm('确定删除这个视频吗？家里人就看不到了。')"><input type="hidden" name="action" value="delete"><input type="hidden" name="id" value="{v['id']}"><button class="btn small danger">删除</button></form></div></div>"""
    _opts = "".join(f'<option value="{x}">' for x in load_tags())
    body = f"<a class=\"back\" href=\"/admin\">← 回管理</a><h1>视频管理</h1>{rows or '<p class=\"muted\">还没有视频。</p>'}<datalist id=\"taglist\">{_opts}</datalist><p><button class=\"btn\" type=\"button\" onclick=\"saveAllVis()\">一键保存可见</button> <a class=\"btn\" href=\"/upload\">上传视频</a></p>" + SAVE_ALL_VIS_JS.replace("__PREFIX__", secret_prefix())
    return page("视频管理", body)

@app.route("/admin/settings", methods=["GET", "POST"])
@admin_required
def admin_settings():
    cfg = load_config()
    msg = ""
    if request.method == "POST":
        cfg["site_name"] = request.form.get("site_name", "").strip() or cfg["site_name"]
        cfg["domain"] = request.form.get("domain", "").strip()
        try:
            cfg["port"] = int(request.form.get("port", cfg.get("port", PORT)))
        except Exception:
            pass
        cfg["allow_download"] = request.form.get("allow_download") == "on"
        adm = request.form.get("admin_password", "").strip()
        pu_raw = request.form.get("path_uuid", "").strip()
        pu = normalize_uuid(pu_raw) if pu_raw else cfg.get("path_uuid", "")
        old_pu = cfg.get("path_uuid", "")
        if adm and len(adm) < 4:
            msg = "管理密码至少 4 位，没改就留空。"
        elif pu_raw and not pu:
            msg = "UUID 格式不对，请粘贴一个标准 UUID。"
        else:
            if adm:
                cfg["admin_hash"] = sha(adm)
            if pu:
                cfg["path_uuid"] = pu
            save_config(cfg)
            if pu and pu != old_pu:
                new_url = (request.host_url.rstrip("/") + "/" + pu + "/")
                return page("UUID 已改", f'<div class="card"><h1>UUID 已改</h1><p>旧地址立即失效，密码不变。</p><p>新登录地址：</p><p><code>{new_url}</code></p><p><a class="btn" href="/{pu}/">去新地址</a></p><p class="muted small">把新地址只发给家里人，别发到公开地方。</p></div>')
            msg = "已保存。改了端口要重启服务才生效，见下面说明。"
    login_url = (request.host_url.rstrip("/") + "/" + cfg.get("path_uuid", "") + "/") if cfg.get("path_uuid") else ""
    body = f"""<a class="back" href="/admin">← 回管理</a><div class="card"><h1>系统设置</h1><p class="muted">这里改的都是随时能改的东西，改完立即生效（端口除外）。</p>
    <p>当前登录地址：<code>{login_url}</code></p>
    <p class="muted small">不知道 UUID 连登录页都看不到，只把这个地址发给家里人。</p>
    {'<p class="ok">' + msg + '</p>' if msg else ''}
    <form method="post">
    <label>网站名字<input name="site_name" value="{cfg.get('site_name','')}"></label>
    <label>域名（没有就留空，用 IP+端口访问）<input name="domain" value="{cfg.get('domain','')}" placeholder="比如 shipin.corg.cc.cd"></label>
    <label>端口<input name="port" value="{cfg.get('port',PORT)}"><span class="muted small">改端口后要重启：systemctl restart video-share，并在 port-guard 里放行新端口</span></label>
    <label class="check"><input type="checkbox" name="allow_download" {'checked' if cfg.get('allow_download') else ''}> 允许家人保存到本地（不勾就只能在线看）</label>
    <label>登录地址 UUID <span class="muted small">改了旧地址立即失效，密码不变</span><input name="path_uuid" value="{cfg.get('path_uuid','')}"></label>
    <label>管理密码（不改留空）<span class="muted small">改完后要重新登录</span><input type="password" name="admin_password" placeholder="留空 = 不改"></label>
    <button class="btn big">保存设置</button></form>
    <hr><h2>一键卸载</h2><p class="muted">不想用了，在服务器上跑 <code>bash uninstall.sh</code>（在安装目录里）或菜单里选 6，会停掉服务、删掉程序，并分别问视频文件和用户设置（密码、成员、网站名字、UUID）要不要保留，都默认保留。</p>
    </div>"""
    return page("系统设置", body)

# ---------- migrate / backup ----------
@app.route("/admin/migrate")
@admin_required
def migrate():
    cfg = load_config()
    vs = load_videos()
    total = sum(v.get("size", 0) for v in vs)
    d = disk_info()
    body = f"""<a class="back" href="/admin">← 回管理</a><div class="card"><h1>迁移备份</h1>
    <div class="stat"><span>视频 {len(vs)} 个 · {fmt_size(total)}</span><span>磁盘剩余 {d['free']}</span></div>
    <h2>备份</h2><p class="muted">含全部视频、成员、密码、设置。</p>
    <p><a class="btn" href="/admin/export">下载备份</a></p>
    <h2>恢复</h2>
    <form method="post" action="/admin/import" enctype="multipart/form-data"><label>备份文件<input type="file" name="backup" accept=".gz,.tar.gz" required></label>
    <label class="check"><input type="checkbox" name="replace" checked> 导入前清空现有视频</label>
    <button class="btn">导入恢复</button></form>
    <h2>换服务器</h2><ol class="steps">
    <li>旧服务器：下载备份。</li>
    <li>新服务器：装好程序，导入备份。</li>
    <li>放行 {cfg.get('port',PORT)} 端口，能播后再停旧的。</li></ol>
    <p class="muted small">只改域名、端口，去 <a href="/admin/settings">系统设置</a>。</p>
    </div>"""
    return page("迁移备份", body)

@app.route("/admin/export")
@admin_required
def export_all():
    path = os.path.join(DATA, "video-share-backup.tar.gz")
    _build_backup(path)
    return send_file(path, as_attachment=True, download_name=f"video-share-backup-{beijing_now().strftime('%Y%m%d')}.tar.gz")

def _build_backup(path):
    with tarfile.open(path, "w:gz") as tar:
        for name in ["config.json", "videos.json"]:
            p = os.path.join(DATA, name)
            if os.path.exists(p):
                tar.add(p, arcname=name)
        tar.add(VIDEOS_DIR, arcname="videos")
        tar.add(THUMBS_DIR, arcname="thumbs")

@app.route("/admin/backup", methods=["GET", "POST"])
@admin_required
def admin_backup():
    vs = load_videos()
    total = sum(v.get("size", 0) for v in vs)
    msg = ""
    saved = ""
    if request.method == "POST":
        d = request.form.get("dir", "").strip() or "/root"
        if not d.startswith("/"):
            msg = "目录要写绝对路径, 比如 /root, 不能写相对路径。"
        else:
            d = os.path.abspath(d)
            try:
                os.makedirs(d, exist_ok=True)
                name = f"video-share-backup-{beijing_now().strftime('%Y%m%d-%H%M')}.tar.gz"
                path = os.path.join(d, name)
                _build_backup(path)
                saved = f"备份好了: {path} ({fmt_size(os.path.getsize(path))})"
            except Exception as e:
                msg = f"备份失败: {e}"
    body = f"""<a class="back" href="/admin">← 回管理</a><div class="card"><h1>备份数据</h1>
    <div class="stat"><span>视频 {len(vs)} 个 · {fmt_size(total)}</span></div>
    <h2>下载到手机/电脑</h2>
    <p class="muted">含全部视频、成员、密码、设置。点下载后, 文件存到手机/电脑的下载文件夹; 下载时浏览器会问存到哪个文件夹, 也可以在浏览器设置里改默认下载目录。网页不能直接写手机/电脑的任意文件夹。</p>
    <p><a class="btn" href="/admin/export">下载备份</a></p>
    <h2>保存在服务器上</h2>
    <p class="muted">和菜单里备份数据一样, 把整包存在服务器指定目录, 文件名带日期时间。</p>
    <form method="post"><label>服务器上的目录<input name="dir" value="/root"></label>
    <button class="btn">存在服务器上</button></form>
    {f'<p class="ok">{saved}</p>' if saved else ''}
    {f'<p class="err">{msg}</p>' if msg else ''}
    <p class="muted small">换服务器: 下载备份, 新服务器装好程序后在 <a href="/admin/migrate">迁移备份</a> 里导入恢复。</p>
    </div>"""
    return page("备份数据", body)

@app.route("/admin/export-config")
@admin_required
def export_config():
    cfg = load_config()
    safe = {k: v for k, v in cfg.items() if "hash" not in k and k not in ("path_uuid", "members", "secret", "vapid_private", "push_subs", "seen")}
    safe["note"] = "只导设置，不含密码和视频；整包迁移请用整包备份。"
    return send_file(io.BytesIO(json.dumps(safe, ensure_ascii=False, indent=2).encode("utf-8")),
                     as_attachment=True, download_name="video-share-config.json", mimetype="application/json")

@app.route("/admin/import", methods=["POST"])
@admin_required
def import_all():
    f = request.files.get("backup")
    if not f or not f.filename:
        return page("导入失败", '<div class="card"><p class="err">没选到备份文件。</p><p><a class="btn" href="/admin/migrate">回迁移备份</a></p></div>'), 400
    tmp = os.path.join(DATA, "import.tar.gz")
    f.save(tmp)
    try:
        with tarfile.open(tmp, "r:gz") as tar:
            members = [m for m in tar.getmembers() if not m.name.startswith("/") and ".." not in m.name]
            if request.form.get("replace") == "on":
                shutil.rmtree(VIDEOS_DIR, ignore_errors=True)
                shutil.rmtree(THUMBS_DIR, ignore_errors=True)
            os.makedirs(VIDEOS_DIR, exist_ok=True)
            os.makedirs(THUMBS_DIR, exist_ok=True)
            tar.extractall(path=DATA, members=members)
        return page("导入完成", '<div class="card"><h1>导入完成</h1><p>视频、标题、密码、设置都恢复了。去首页看看，确认能播，再停旧机器。</p><p><a class="btn" href="/">去首页</a></p></div>')
    except Exception as e:
        return page("导入失败", f'<div class="card"><p class="err">备份文件打不开：{e}</p><p><a class="btn" href="/admin/migrate">回迁移备份</a></p></div>'), 400

# ---------- PWA ----------
@app.route("/manifest.json")
def manifest():
    cfg = load_config()
    prefix = request.environ.get("SCRIPT_NAME", "") or secret_prefix()
    return jsonify({"name": cfg.get("site_name", "视频分享"), "short_name": cfg.get("site_name", "视频分享"),
                    "start_url": prefix + "/", "display": "standalone", "background_color": "#111827",
                    "theme_color": "#111827",
                    "icons": [{"src": prefix + "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
                              {"src": prefix + "/static/icon-512.png", "sizes": "512x512", "type": "image/png"}]})

@app.route("/sw.js")
def sw():
    return send_from_directory(os.path.join(BASE, "static"), "sw.js", mimetype="application/javascript")

@app.route("/health")
def health():
    return jsonify({"ok": True, "version": VERSION, "videos": len(load_videos())})

if __name__ == "__main__":
    cfg = load_config()
    app.secret_key = cfg.get("secret", "") or sha(str(uuid.uuid4()))
    if not cfg.get("secret"):
        cfg["secret"] = app.secret_key
        save_config(cfg)
    migrate_tz_once()
    app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024 * 1024
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=180)
    app.run(host="0.0.0.0", port=int(cfg.get("port", PORT)), threaded=True)
