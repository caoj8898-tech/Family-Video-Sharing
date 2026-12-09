#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
视频分享 v1.4 - 自拍视频家庭分享
DD 部署, 端口 8090, PWA, 双密码, 迁移菜单
只依赖 Flask, 无数据库, 视频+配置都在 data/ 目录里, 方便整包迁移.
"""
import os, io, json, hashlib, tarfile, shutil, subprocess, time, uuid, re
from datetime import datetime
from flask import Flask, request, session, redirect, url_for, send_file, send_from_directory, jsonify, render_template_string, abort

BASE = os.path.dirname(os.path.abspath(__file__))
HOME = os.environ.get("VIDEO_SHARE_HOME", BASE)
DATA = os.path.join(HOME, "data")
VIDEOS_DIR = os.path.join(DATA, "videos")
THUMBS_DIR = os.path.join(DATA, "thumbs")
CONFIG_PATH = os.path.join(DATA, "config.json")
VIDEOS_JSON = os.path.join(DATA, "videos.json")
os.makedirs(VIDEOS_DIR, exist_ok=True)
os.makedirs(THUMBS_DIR, exist_ok=True)

VERSION = "v1.4"
PORT = 8090
ALLOWED_EXT = {".mp4", ".mov", ".webm", ".m4v", ".mkv"}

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
    c.setdefault("allow_download", True)
    c.setdefault("port", PORT)
    c.setdefault("domain", "")
    c.setdefault("setup_done", False)
    c.setdefault("path_uuid", "")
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
            return [ensure_tag(v) for v in vs]
        except Exception:
            return []
    return []

def save_videos(v):
    tmp = VIDEOS_JSON + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(v, f, ensure_ascii=False, indent=2)
    os.replace(tmp, VIDEOS_JSON)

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

def make_thumb(path, thumb):
    try:
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", "1", "-i", path,
                        "-vframes", "1", "-vf", "scale=640:-1", thumb], timeout=30, check=False)
        return os.path.exists(thumb) and os.path.getsize(thumb) > 0
    except Exception:
        return False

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

# ---------- templates ----------
BASE_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#111827" id="themeColor">
<link rel="manifest" href="/manifest.json">
<link rel="apple-touch-icon" href="/static/icon-192.png">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>{{ title }} - {{ site_name }}</title>
<script>(function(){try{var q=new URLSearchParams(location.search).get('theme');var s=q||localStorage.getItem('fv-theme');var h=new Date().getHours();var t=(s==='light'||s==='dark')?s:((h>=6&&h<18)?'light':'dark');document.documentElement.setAttribute('data-theme',t);if(q){localStorage.setItem('fv-theme',q);}}catch(e){document.documentElement.setAttribute('data-theme','dark');}})();</script>
<link rel="stylesheet" href="/static/style.css"></head>
<body><header class="top"><a class="brand" href="/">▶ {{ site_name }}</a>
<nav>{% if is_admin %}<a href="/upload">上传视频</a><a href="/admin">管理</a><a href="/admin/migrate">迁移备份</a>{% elif is_login %}<a href="/admin">管理</a>{% endif %}
{% if is_login %}<a href="/logout">退出</a>{% endif %}<button class="theme-btn" id="themeBtn" type="button" onclick="toggleTheme()" aria-label="切换深色/浅色">☽</button></nav></header>
<main class="wrap">{{ body|safe }}</main>
<footer>{{ site_name }} {{ version }} · 仅家人可见 · 视频存在个人服务器上</footer>
<script>
function applyThemeLabel(){var b=document.getElementById('themeBtn');if(!b)return;var t=document.documentElement.getAttribute('data-theme');b.textContent=(t==='light')?'\u263d':'\u2600';b.title=(t==='light')?'切到晚上模式':'切到白天模式';b.setAttribute('aria-label',b.title);var m=document.getElementById('themeColor');if(m)m.setAttribute('content',t==='light'?'#f3f4f6':'#111827');}
function toggleTheme(){var t=document.documentElement.getAttribute('data-theme')==='light'?'dark':'light';document.documentElement.setAttribute('data-theme',t);try{localStorage.setItem('fv-theme',t);}catch(e){}applyThemeLabel();}
function autoTheme(){try{if(localStorage.getItem('fv-theme'))return;var h=new Date().getHours();document.documentElement.setAttribute('data-theme',(h>=6&&h<18)?'light':'dark');applyThemeLabel();}catch(e){}}
applyThemeLabel();setInterval(autoTheme,600000);
if('serviceWorker' in navigator){navigator.serviceWorker.register('sw.js').catch(()=>{});}</script>
</body></html>"""

def page(title, body, **kw):
    cfg = load_config()
    return render_template_string(BASE_HTML, title=title, site_name=cfg.get("site_name", "视频分享"), version=VERSION,
                                  body=body, is_admin=(role() == "admin"), is_login=bool(role()), **kw)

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
            return page("需要管理员", '<div class="card"><h2>需要管理员密码</h2><p>这个页面只有管理员能进。家人密码只能看视频、下载，不能上传、删除和改设置。</p><p><a class="btn" href="/login?next=/admin">用管理员密码登录</a> <a class="btn ghost" href="/">回首页</a></p></div>'), 403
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
        fam = request.form.get("family_password", "").strip()
        adm = request.form.get("admin_password", "").strip()
        pu = normalize_uuid(request.form.get("path_uuid", ""))
        if len(fam) < 4 or len(adm) < 4:
            msg = "两个密码都至少 4 位。"
        elif fam == adm:
            msg = "家人密码和管理密码不能相同，不然家人也能删视频、改设置。"
        elif not pu:
            msg = "UUID 格式不对，点“随机生成”一个，或粘贴一个标准 UUID。"
        else:
            cfg.update({"site_name": site, "family_hash": sha(fam), "admin_hash": sha(adm), "path_uuid": pu, "setup_done": True})
            save_config(cfg)
            session["role"] = "admin"
            return redirect("/" + pu + "/")
    body = f"""
    <div class="card narrow"><h1>第一次设置</h1><p class="muted">只设一次，设完家里人凭家人密码进来看视频，你凭管理密码上传、删除、迁移。</p>
    {'<p class="err">' + msg + '</p>' if msg else ''}
    <form method="post"><label>网站名字<input name="site_name" value="视频分享"></label>
    <label>家人密码 <span class="muted">家里人用这个进来看、下载</span><input type="password" name="family_password" placeholder="至少4位" required></label>
    <label>管理密码 <span class="muted">只有你知道，能上传、删除、改设置、迁移</span><input type="password" name="admin_password" placeholder="至少4位，和家人密码不同" required></label>
    <label>登录地址 UUID <span class="muted">登录地址是 IP:端口/UUID/，不知道 UUID 连登录页都看不到，只发给家里人</span><input name="path_uuid" placeholder="比如 550e8400-e29b-41d4-a716-446655440000" required></label>
    <button type="button" class="btn ghost" onclick="document.querySelector('input[name=path_uuid]').value=crypto.randomUUID()">随机生成 UUID</button>
    <button class="btn big">保存并进入</button></form></div>"""
    return page("第一次设置", body)

@app.route("/login", methods=["GET", "POST"])
def login():
    if need_setup():
        return redirect("/setup")
    cfg = load_config()
    msg = ""
    if request.method == "POST":
        pw = request.form.get("password", "")
        h = sha(pw)
        nxt = request.form.get("next") or request.args.get("next") or "/"
        if h == cfg.get("admin_hash"):
            session["role"] = "admin"
            return redirect(nxt)
        if h == cfg.get("family_hash"):
            session["role"] = "viewer"
            return redirect(nxt)
        msg = "密码不对，再试一次。"
    nxt = request.args.get("next", "/")
    body = f"""
    <div class="card narrow"><h1>{cfg.get('site_name','视频分享')}</h1><p class="muted">仅家人可见，请输入家人密码进入。</p>
    {'<p class="err">' + msg + '</p>' if msg else ''}
    <form method="post"><input type="hidden" name="next" value="{nxt}">
    <label>密码<input type="password" name="password" placeholder="家人密码" autofocus required></label>
    <button class="btn big">进入</button></form>
    <p class="muted small">手机上点浏览器菜单 → 添加到主屏幕，以后桌面点图标直接进，像 App 一样。</p></div>"""
    return page("登录", body)

@app.route("/logout")
def logout():
    session.clear()
    return redirect("/login")

# ---------- home / play ----------
@app.route("/")
@login_required
def home():
    q = request.args.get("q", "").strip()
    tag = request.args.get("tag", "").strip()
    all_videos = load_videos()
    videos = sorted(all_videos, key=lambda x: x.get("created", ""), reverse=True)
    if q:
        videos = [v for v in videos if q.lower() in v.get("title", "").lower()]
    if tag:
        videos = [v for v in videos if v.get("tag", "") == tag]
    search = f"""<form class="search" method="get"><input name="q" value="{q}" placeholder="搜视频名字…"><button class="btn">搜索</button></form>"""
    def grid_card(v):
        thumb = f"/thumb/{v['id']}" if v.get("thumb") else "/static/icon-192.png"
        return f"""<a class="vcard" href="/play/{v['id']}"><img src="{thumb}" alt="">
        <div class="vinfo"><b>{v['title']}</b><span>{fmt_dur(v.get('duration'))} · {fmt_size(v.get('size',0))} · {v.get('created','')[:10]}</span></div></a>"""
    def row_card(v):
        thumb = f"/thumb/{v['id']}" if v.get("thumb") else "/static/icon-192.png"
        return f"""<a class="scard" href="/play/{v['id']}"><img src="{thumb}" alt="">
        <b>{v['title']}</b><span>{fmt_dur(v.get('duration'))} · {fmt_size(v.get('size',0))}</span></a>"""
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
        body = search + ('<div class="empty">还没有视频。管理员点右上角“上传视频”，把手机里拍的视频传上来，家里人就能看了。</div>' if role() == "admin" else '<div class="empty">还没有视频，等管理员上传。</div>')
        return page("首页", body)
    secs = ""
    for c in order:
        vs = [v for v in videos if v.get("tag", GENERAL_TAG) == c]
        if not vs:
            continue
        row = "".join(row_card(v) for v in vs)
        secs += f"""<div class="sec"><div class="sec-h"><h2>{c}</h2><a href="/?tag={c}">更多 ›</a></div><div class="srow">{row}</div></div>"""
    body = search + secs
    return page("首页", body)

@app.route("/thumb/<vid>")
@login_required
def thumb(vid):
    for v in load_videos():
        if v["id"] == vid and v.get("thumb"):
            return send_from_directory(THUMBS_DIR, v["thumb"])
    return send_from_directory(os.path.join(BASE, "static"), "icon-192.png")

def find_video(vid):
    for v in load_videos():
        if v["id"] == vid:
            return v
    return None

@app.route("/play/<vid>")
@login_required
def play(vid):
    v = find_video(vid)
    if not v:
        abort(404)
    cfg = load_config()
    dl = f'<a class="btn" href="/download/{vid}">保存到本地</a>' if cfg.get("allow_download") else '<span class="muted">下载已关闭</span>'
    body = f"""<a class="back" href="/">← 回列表</a>
    <div class="card"><span class="tag">{v.get('tag', GENERAL_TAG)}</span><h1>{v['title']}</h1><p class="muted">{fmt_dur(v.get('duration'))} · {fmt_size(v.get('size',0))} · {v.get('created','')[:10]}</p>
    <video controls playsinline preload="metadata" poster="/thumb/{vid}" src="/stream/{vid}"></video>
    <div class="row">{dl}
    {'<a class="btn ghost" href="/admin/videos">管理这个视频</a>' if role()=='admin' else ''}</div>
    <p class="muted small">在线播是边下边播，拖进度条不用等下完；保存到本地后，没网也能看。</p></div>"""
    return page(v["title"], body)

@app.route("/stream/<vid>")
@login_required
def stream(vid):
    v = find_video(vid)
    if not v:
        abort(404)
    path = os.path.join(VIDEOS_DIR, v["filename"])
    if not os.path.exists(path):
        abort(404)
    size = os.path.getsize(path)
    range_h = request.headers.get("Range")
    mime = "video/mp4"
    if v["filename"].lower().endswith(".webm"):
        mime = "video/webm"
    elif v["filename"].lower().endswith(".mov"):
        mime = "video/quicktime"
    if range_h:
        m = re.match(r"bytes=(\d*)-(\d*)", range_h)
        if m:
            start = int(m.group(1) or 0)
            end = int(m.group(2) or size - 1)
            end = min(end, size - 1)
            length = end - start + 1
            with open(path, "rb") as f:
                f.seek(start)
                data = f.read(length)
            resp = app.response_class(io.BytesIO(data), status=206, mimetype=mime, direct_passthrough=True)
            resp.headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            resp.headers["Accept-Ranges"] = "bytes"
            resp.headers["Content-Length"] = str(length)
            return resp
    return send_file(path, mimetype=mime, conditional=True)

@app.route("/download/<vid>")
@login_required
def download(vid):
    cfg = load_config()
    if not cfg.get("allow_download"):
        abort(403)
    v = find_video(vid)
    if not v:
        abort(404)
    path = os.path.join(VIDEOS_DIR, v["filename"])
    return send_file(path, as_attachment=True, download_name=v["filename"])

# ---------- upload / manage (admin) ----------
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
                msg = f"不支持 {ext}，请传 MP4 / MOV / WebM / M4V。"
            else:
                vid = uuid.uuid4().hex[:12]
                fname = vid + ext
                path = os.path.join(VIDEOS_DIR, fname)
                f.save(path)
                thumb_name = vid + ".jpg"
                has_thumb = make_thumb(path, os.path.join(THUMBS_DIR, thumb_name))
                _title = title or os.path.splitext(f.filename)[0]
                _tag = request.form.get("tag", "").strip() or GENERAL_TAG
                if _tag != GENERAL_TAG:
                    _cfg = load_config()
                    _tags = _cfg.get("tags", [])
                    if _tag not in _tags:
                        _tags.append(_tag)
                        _cfg["tags"] = _tags
                        save_config(_cfg)
                v = {"id": vid, "title": _title, "tag": _tag, "filename": fname,
                     "size": os.path.getsize(path), "duration": probe(path),
                     "created": datetime.now().strftime("%Y-%m-%d %H:%M"), "thumb": thumb_name if has_thumb else ""}
                vs = load_videos()
                vs.append(v)
                save_videos(vs)
                return redirect(f"/play/{vid}")
    tag_opts = "".join(f'<option value="{x}">' for x in load_tags())
    body = f"""<div class="card narrow"><h1>上传视频</h1><p class="muted">手机拍的 MP4 / MOV 直接传，不转码，传完家里人就能看。单个文件建议 2GB 以内。</p>
    {'<p class="err">' + msg + '</p>' if msg else ''}
    <form method="post" enctype="multipart/form-data"><label>视频文件<input type="file" name="video" accept="video/*" required></label>
    <label>标题（不填就用文件名）<input name="title" placeholder="比如：2026 春节家庭聚会"></label>
    <label>分类标签 <span class="muted small">输入已有的标签名，或写个新名字就新建一个；不填就归到大类</span><input name="tag" list="taglist" placeholder="不填就归到大类"><datalist id="taglist">{tag_opts}</datalist></label>
    <button class="btn big">开始上传</button></form>
    <p class="muted small">上传时别关页面，大文件要等一会儿；传完自动跳到播放页。</p></div>"""
    return page("上传视频", body)

@app.route("/admin")
@admin_required
def admin_home():
    vs = load_videos()
    total = sum(v.get("size", 0) for v in vs)
    d = disk_info()
    body = f"""<h1>管理</h1><div class="stat"><span>视频 {len(vs)} 个</span><span>共 {fmt_size(total)}</span><span>磁盘剩余 {d['free']}</span></div>
    <div class="menu">
    <a class="mitem" href="/upload"><b>上传视频</b><span>把新拍的视频传上来</span></a>
    <a class="mitem" href="/admin/videos"><b>视频管理</b><span>改名、删除视频</span></a>
    <a class="mitem" href="/admin/tags"><b>标签管理</b><span>自己建标签，没填标签的视频都归到大类</span></a>
    <a class="mitem" href="/admin/settings"><b>系统设置</b><span>改名字、改密码、改域名端口、开关下载</span></a>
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
    rows = ""
    for tg in tags:
        rows += f"""<div class="vrow"><div><b>{tg}</b><br><span class="muted">{counts.get(tg, 0)} 个视频</span></div>
        <form method="post"><input type="hidden" name="action" value="del"><input type="hidden" name="name" value="{tg}">
        <button class="btn small danger">删除</button></form></div>"""
    if not rows:
        rows = '<div class="empty">还没有自己建的标签，在下面输入名字建一个。</div>'
    body = f"""<a class="back" href="/admin">← 回管理</a><h1>标签管理</h1>
    <p class="muted">标签是你自己建的，上传时填标签名字就能归到这个分类；没填标签的视频都归到“大类”，显示在首页最上面。</p>
    {'<p class="err">' + msg + '</p>' if msg else ''}
    <p class="muted">大类：{counts.get(GENERAL_TAG, 0)} 个视频</p>
    {rows}
    <div class="card"><form method="post"><input type="hidden" name="action" value="add">
    <label>新建标签<input name="name" placeholder="比如：2026 春节" maxlength="20"></label>
    <button class="btn big">建立标签</button></form></div>"""
    return page("标签管理", body)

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
        return redirect("/admin/videos")
    rows = ""
    for v in load_videos():
        rows += f"""<div class="vrow"><img src="/thumb/{v['id']}"><div><span class="tag">{v.get('tag', GENERAL_TAG)}</span><b>{v['title']}</b><br><span class="muted">{fmt_dur(v.get('duration'))} · {fmt_size(v.get('size',0))}</span>
        <form method="post" class="inline"><input type="hidden" name="action" value="rename"><input type="hidden" name="id" value="{v['id']}">
        <input name="title" value="{v['title']}"><input name="tag" list="taglist" value="{v.get('tag', GENERAL_TAG)}" style="width:110px"><button class="btn small">改名/改标签</button></form></div>
        <div class="vrow-act"><a class="btn small ghost" href="/play/{v['id']}">播放</a>
        <form method="post" class="inline" onsubmit="return confirm('确定删除这个视频吗？家里人就看不到了。')"><input type="hidden" name="action" value="delete"><input type="hidden" name="id" value="{v['id']}"><button class="btn small danger">删除</button></form></div></div>"""
    _opts = "".join(f'<option value="{x}">' for x in load_tags())
    body = f"<h1>视频管理</h1>{rows or '<p class=\"muted\">还没有视频。</p>'}<datalist id=\"taglist\">{_opts}</datalist><p><a class=\"btn\" href=\"/upload\">上传视频</a></p>"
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
        fam = request.form.get("family_password", "").strip()
        adm = request.form.get("admin_password", "").strip()
        pu_raw = request.form.get("path_uuid", "").strip()
        pu = normalize_uuid(pu_raw) if pu_raw else cfg.get("path_uuid", "")
        old_pu = cfg.get("path_uuid", "")
        if fam and len(fam) < 4:
            msg = "家人密码至少 4 位，没改就留空。"
        elif adm and len(adm) < 4:
            msg = "管理密码至少 4 位，没改就留空。"
        elif pu_raw and not pu:
            msg = "UUID 格式不对，点“随机生成”一个，或粘贴一个标准 UUID。"
        elif (fam and sha(fam) == cfg.get("admin_hash")) or (adm and sha(adm) == cfg.get("family_hash")):
            msg = "两个密码不能相同。"
        else:
            if fam:
                cfg["family_hash"] = sha(fam)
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
    body = f"""<div class="card"><h1>系统设置</h1><p class="muted">这里改的都是随时能改的东西，改完立即生效（端口除外）。</p>
    <p>当前登录地址：<code>{login_url}</code></p>
    <p class="muted small">不知道 UUID 连登录页都看不到，只把这个地址发给家里人。</p>
    {'<p class="ok">' + msg + '</p>' if msg else ''}
    <form method="post">
    <label>网站名字<input name="site_name" value="{cfg.get('site_name','')}"></label>
    <label>域名（没有就留空，用 IP+端口访问）<input name="domain" value="{cfg.get('domain','')}" placeholder="比如 shipin.corg.cc.cd"></label>
    <label>端口<input name="port" value="{cfg.get('port',PORT)}"><span class="muted small">改端口后要重启：systemctl restart video-share，并在 port-guard 里放行新端口</span></label>
    <label class="check"><input type="checkbox" name="allow_download" {'checked' if cfg.get('allow_download') else ''}> 允许家人保存到本地（不勾就只能在线看）</label>
    <label>登录地址 UUID <span class="muted small">改了旧地址立即失效，密码不变</span><input name="path_uuid" value="{cfg.get('path_uuid','')}"></label>
    <button type="button" class="btn ghost" onclick="document.querySelector('input[name=path_uuid]').value=crypto.randomUUID()">随机生成新 UUID</button>
    <label>家人密码（不改留空）<input type="password" name="family_password" placeholder="留空 = 不改"></label>
    <label>管理密码（不改留空）<input type="password" name="admin_password" placeholder="留空 = 不改"></label>
    <button class="btn big">保存设置</button></form>
    <hr><h2>一键卸载</h2><p class="muted">不想用了，在服务器上跑 <code>bash uninstall.sh</code>（在安装目录里），会停掉服务、删掉程序；视频默认保留在 /opt/video-share/data/videos 里，确认不要了再手动删。</p>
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
    body = f"""<div class="card"><h1>迁移备份</h1>
    <div class="stat"><span>视频 {len(vs)} 个 · {fmt_size(total)}</span><span>磁盘剩余 {d['free']}</span></div>
    <h2>备份</h2><p class="muted">含全部视频、密码、设置。</p>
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
    with tarfile.open(path, "w:gz") as tar:
        for name in ["config.json", "videos.json"]:
            p = os.path.join(DATA, name)
            if os.path.exists(p):
                tar.add(p, arcname=name)
        tar.add(VIDEOS_DIR, arcname="videos")
        tar.add(THUMBS_DIR, arcname="thumbs")
    return send_file(path, as_attachment=True, download_name=f"video-share-backup-{datetime.now().strftime('%Y%m%d')}.tar.gz")

@app.route("/admin/export-config")
@admin_required
def export_config():
    cfg = load_config()
    safe = {k: v for k, v in cfg.items() if "hash" not in k and k != "path_uuid"}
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
    app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024 * 1024
    app.run(host="0.0.0.0", port=int(cfg.get("port", PORT)), threaded=True)
