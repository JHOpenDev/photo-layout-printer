#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""照片排版打印系统 - 本地打印服务（仅用 Python 标准库）

启动后浏览器打开 http://127.0.0.1:8791
功能：
  GET  /              排版界面
  GET  /api/printers  列出系统打印机（lpstat）
  GET  /api/options   列出某打印机支持的纸张规格/介质类型等选项（lpoptions）
  POST /api/print     把前端排版好的 PDF 用 lp 直接发给打印机
  POST /api/open      把 PDF 存到临时文件并用「预览」打开（手动打印备用）
"""
import base64
import hashlib
import json
import os
import re
import sys
import subprocess
import tempfile
import threading
import time as _time
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PORT = 8791   # 8787 已被本机「大模型用量」服务占用，改用 8791
ROOT = os.path.dirname(os.path.abspath(__file__))


def run(cmd, timeout=10):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout or "", p.stderr or ""
    except Exception as e:
        return -1, "", str(e)


def list_printers():
    # lpstat -e 输出与语言无关：每行一个打印机名
    _, out, _ = run(["lpstat", "-e"])
    names = [ln.strip() for ln in out.splitlines() if ln.strip()]
    # 设备 URI：过滤掉 pdfwriter 之类的虚拟打印机（如 BeiKe-Print）
    _, vout, _ = run(["lpstat", "-v"])
    devices = {}
    for line in vout.splitlines():
        m = re.match(r"device for (\S+):\s*(\S+)", line)
        if not m:
            m = re.match(r"用于(\S+)的设备[：:]\s*(\S+)", line)
        if m:
            devices[m.group(1)] = m.group(2)
    real = [n for n in names
            if not devices.get(n, "").lower().startswith("pdfwriter")]
    # 状态描述按中英文两种格式解析
    _, out, _ = run(["lpstat", "-p"])
    states = {}
    for line in out.splitlines():
        m = re.match(r"printer\s+(\S+)\s+(.*)", line)
        if not m:
            m = re.match(r"打印机\s*(\S+?)\s*(闲置|停用|正在.*|已暂停.*|拒绝.*)$", line)
        if m:
            states[m.group(1)] = m.group(2).strip()
    printers = [{"name": n, "state": states.get(n, "")} for n in real]
    _, out, _ = run(["lpstat", "-d"])
    default = None
    m = re.search(r"system default destination:\s*(\S+)", out)
    if not m:
        m = re.search(r"系统默认目的位置[：:]\s*(\S+)", out)
    if m:
        default = m.group(1)
    # 系统默认若是被过滤的虚拟打印机，回退到惠普（或第一台真打印机）
    if default not in real:
        hp = next((n for n in real if re.search(r"hp|惠普", n, re.I)), None)
        default = hp or (real[0] if real else None)
    return {"printers": printers, "default": default}


def printer_options(printer):
    """解析 lpoptions -l，返回每个可选组：名称/显示名/取值列表/当前默认值"""
    rc, out, _ = run(["lpoptions", "-p", printer, "-l"])
    groups = []
    if rc == 0:
        for line in out.splitlines():
            if ":" not in line:
                continue
            head, body = line.split(":", 1)
            m = re.match(r"([\w.-]+)/(.*)", head.strip())
            if not m:
                continue
            choices, current = [], None
            for tok in body.split():
                if tok.startswith("*"):
                    current = tok[1:]
                choices.append(tok.lstrip("*"))
            groups.append({"name": m.group(1), "text": m.group(2),
                           "choices": choices, "current": current})
    return groups


def options_payload(printer):
    groups = printer_options(printer)

    def find_group(pattern):
        rx = re.compile(pattern, re.I)
        return next((g for g in groups if rx.search(g["name"]) or rx.search(g["text"])), None)

    ps = find_group(r"pagesize|media.?size|页面|纸张尺寸|media") or {}
    mt = find_group(r"mediatype|media.?type|paper.?type|介质类型|纸张类型|媒体类型") or {}
    bl = find_group(r"borderless|无边框|无边界") or {}
    return {"groups": groups,
            "pagesize": {"name": ps.get("name"), "choices": ps.get("choices", []),
                         "current": ps.get("current")},
            "mediatype": {"name": mt.get("name"), "choices": mt.get("choices", []),
                          "current": mt.get("current")},
            "borderless": {"name": bl.get("name"), "choices": bl.get("choices", []),
                           "current": bl.get("current")}}


PRINT_LOG = os.path.join(ROOT, "print_log.json")
_log_lock = threading.Lock()

def pdf_info(pdf):
    """从生成的 PDF 里解析页数与纸张物理尺寸（mm）"""
    out = {"pages": 0, "paper_mm": [0, 0]}
    try:
        mb = re.search(rb"/MediaBox\s*\[\s*0\s+0\s+([\d.]+)\s+([\d.]+)\s*\]", pdf)
        if mb:
            out["paper_mm"] = [round(float(mb.group(1))/72*25.4, 1),
                               round(float(mb.group(2))/72*25.4, 1)]
        out["pages"] = len(re.findall(rb"/Type\s*/Page[^s]", pdf))
    except Exception:
        pass
    return out

def load_print_log():
    """读打印日志；文件不存在或损坏返回空列表"""
    try:
        with open(PRINT_LOG, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []

def save_print_log(logs):
    """整份写回打印日志，最多留 500 条"""
    with open(PRINT_LOG, "w", encoding="utf-8") as f:
        json.dump(logs[-500:], f, ensure_ascii=False, indent=1)

def log_print(printer, jid, title, data, pdf, ok, err, sig=""):
    """把每次打印（含失败）追加到 print_log.json，最多留 500 条"""
    info = pdf_info(pdf)
    rec = {
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ok": ok, "printer": printer, "job": jid, "title": title,
        "pages": info["pages"], "paper_mm": info["paper_mm"],
        "copies": max(1, int(data.get("copies") or 1)),
        "media": (data.get("media") or ""), "mediatype": (data.get("mediatype") or ""),
        "quality": bool(data.get("quality")), "fit": bool(data.get("fit", True)),
        "pdf_bytes": len(pdf), "held": bool(data.get("hold")), "sig": sig,
        "meta": data.get("meta") or {}, "error": (err or "")[:200],
    }
    try:
        with _log_lock:
            logs = load_print_log()
            logs.append(rec)
            save_print_log(logs)
    except Exception as e:
        print("写打印日志失败:", e, file=sys.stderr)

PRINTED_SIGS = os.path.join(ROOT, "printed_sigs.json")
_sigs_lock = threading.Lock()

def load_sigs():
    """读已打印签名表 {签名: {time, title, job}}；没有返回空表"""
    try:
        with open(PRINTED_SIGS, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def save_sigs(seen):
    """原子写回签名表，按时间只留最近 500 条"""
    items = sorted(seen.items(), key=lambda kv: kv[1].get("time", ""))[-500:]
    tmp = PRINTED_SIGS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dict(items), f, ensure_ascii=False, indent=1)
    os.replace(tmp, PRINTED_SIGS)

def photo_meta_key(p):
    """照片属性键：与防重复签名使用同一套字段，重置时不受额外的内容指纹字段影响"""
    return "%s:%s:%s:%s" % (p.get("name", ""), p.get("w", ""), p.get("h", ""), p.get("dt", ""))

def photo_signature(data, pdf):
    """这批打印的唯一签名：手机端按照片内容属性（文件名+尺寸+拍摄时间），
    桌面端（无 meta）按 PDF 内容哈希。跨设备/跨页面都一致。"""
    photos = ((data.get("meta") or {}).get("photos")) or []
    if photos:
        key = "|".join(sorted(photo_meta_key(p) for p in photos))
    else:
        key = "pdf:" + hashlib.sha256(pdf).hexdigest()
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]

def reset_printed_records(data=None):
    """重置已打印记录。data=None 是原有的全部清空；传 photos 时只重置当前这些照片。
    历史里完全由这些照片组成的批次一并解除；含其他照片的混合批次保留，避免误重置。"""
    if data is None:
        with _sigs_lock:
            try:
                os.remove(PRINTED_SIGS)
            except OSError:
                pass
        return {"ok": True, "mode": "all"}
    photos = data.get("photos")
    if not isinstance(photos, list) or not photos:
        return {"ok": False, "error": "请先添加需要重置的照片"}
    selected = {photo_meta_key(p) for p in photos if isinstance(p, dict)}
    if not selected:
        return {"ok": False, "error": "照片信息不完整，无法重置"}
    sigs = {photo_signature({"meta": {"photos": photos}}, b"")}
    for rec in load_print_log():
        rp = (rec.get("meta") or {}).get("photos") or []
        if rp and all(photo_meta_key(p) in selected for p in rp):
            sigs.add(rec.get("sig") or photo_signature({"meta": {"photos": rp}}, b""))
    with _sigs_lock:
        seen = load_sigs()
        removed = [sig for sig in sigs if sig in seen]
        for sig in removed:
            del seen[sig]
        if removed:
            save_sigs(seen)
    return {"ok": True, "mode": "selected", "photos": len(photos), "removed": len(removed)}

def sig_seen(sig):
    """返回该签名上次打印时间；没打过返回 None"""
    with _sigs_lock:
        return (load_sigs().get(sig) or {}).get("time")

def sig_record(sig, title, jid=None):
    """任务提交成功后记录签名（带上任务号，之后这个任务若被取消/超时才能准确释放）"""
    with _sigs_lock:
        seen = load_sigs()
        seen[sig] = {"time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                     "title": title, "job": jid}
        save_sigs(seen)

def handle_print(data):
    printer = (data.get("printer") or "").strip()
    if not printer:
        printer = list_printers().get("default") or ""
    if not printer:
        return {"ok": False, "error": "未找到可用打印机，请先在 系统设置 → 打印机与扫描仪 中添加"}

    # 提交前先收尾：清掉挡路的卡死任务、释放没打出的照片（否则会被下面的防重复拦住）；
    # 队列若被 CUPS 自动停用/拒绝任务，先恢复，否则新任务只会排队、永远不会打印
    reconcile_jobs()
    queue_fixed = ensure_queue_ready(printer)

    try:
        copies = max(1, int(data.get("copies") or 1))
    except ValueError:
        copies = 1
    media = (data.get("media") or "").strip()          # 纸张规格，如 4x6 / om4x6 / Custom.102x152mm
    mediatype = (data.get("mediatype") or "").strip()  # 纸张类型，如 Photo（照片纸）
    borderless = (data.get("borderless") or "").strip()
    mt_name = (data.get("mediatype_name") or "MediaType").strip()
    bl_name = (data.get("borderless_name") or "Borderless").strip()
    quality = bool(data.get("quality"))
    fit = data.get("fit", True)
    try:
        pdf = base64.b64decode(data.get("pdf") or "")
    except Exception:
        pdf = b""
    if not pdf:
        return {"ok": False, "error": "未收到打印内容"}

    title = (data.get("title") or "照片排版打印").strip().replace("\n", " ")[:80] or "照片排版打印"

    # 服务器端防重复：手机/桌面/任何页面共用，本机记录里打过的批次直接拒绝
    sig = photo_signature(data, pdf)
    prev = sig_seen(sig)
    if prev and not data.get("allow_repeat"):
        return {"ok": False, "duplicate": True,
                "error": "这批照片在 %s 已打印过，不能重复打印。确需重打请在手机任务面板点「重置已打印记录」" % prev}

    fd, path = tempfile.mkstemp(prefix="photo_print_", suffix=".pdf")
    with os.fdopen(fd, "wb") as f:
        f.write(pdf)

    cmd = ["lp", "-d", printer, "-n", str(copies), "-t", title]
    if data.get("hold"):
        cmd += ["-o", "job-hold-until=indefinite"]   # 仅测试用：任务保持挂起不打印
    if media:
        cmd += ["-o", "media=" + media]
    if mediatype:
        cmd += ["-o", "%s=%s" % (mt_name, mediatype)]
    if borderless:
        cmd += ["-o", "%s=%s" % (bl_name, borderless)]
    if quality:
        cmd += ["-o", "print-quality=5"]
    if fit:
        cmd += ["-o", "fit-to-page"]
    if copies > 1:
        cmd += ["-o", "Collate=True"]
    cmd.append(path)

    rc, out, err = run(cmd, timeout=60)
    msg = (out or err).strip()
    if rc == 0:
        jid = record_job_label(printer, msg, title)
        # 提交成功就记为「已打印」（立刻挡住重复提交）；之后任务若被取消/中止/超时没出纸，由 reconcile_jobs 自动释放
        sig_record(sig, title, jid)
        log_print(printer, jid, title, data, pdf, True, "", sig)
        note = ("（%s）" % "，".join(queue_fixed)) if queue_fixed else ""
        return {"ok": True, "message": "已发送到打印机「%s」（任务 #%s）：%s%s" % (printer, jid or "?", msg, note),
                "job": jid, "cmd": " ".join(cmd), "file": path}
    log_print(printer, None, title, data, pdf, False, msg)
    return {"ok": False, "error": "打印命令失败：%s（命令：%s）" % (msg, " ".join(cmd))}


LABELS_PATH = os.path.join(ROOT, "job_labels.json")

def load_labels():
    try:
        with open(LABELS_PATH) as f:
            return json.load(f)
    except Exception:
        return {}

def save_labels(d):
    try:
        with open(LABELS_PATH, "w") as f:
            json.dump(d, f, ensure_ascii=False)
    except Exception:
        pass

def record_job_label(printer, lp_output, title):
    """从 lp 输出解析任务号，记录 任务号→文件名 映射"""
    m = re.search(re.escape(printer) + r"-(\d+)", lp_output)
    if not m or not title:
        return None
    labels = load_labels()
    labels[m.group(1)] = title[:80]
    save_labels(labels)
    return m.group(1)


GEO_CACHE = {}

_geo_last_call = [0.0]   # Nominatim 限速 1 次/秒，全局节流

def geocode_place(lat, lon):
    """GPS 坐标 → 地名（OpenStreetMap 逆地理编码，无密钥）。
    有地标名返回「区·地标」，否则返回区/县级地名；失败返回空串。"""
    key = (round(lat, 3), round(lon, 3))   # ~110m 精度缓存
    if key in GEO_CACHE:
        return GEO_CACHE[key]
    wait = 1.1 - (_time.time() - _geo_last_call[0])
    if wait > 0:
        _time.sleep(wait)
    _geo_last_call[0] = _time.time()
    q = urllib.parse.urlencode({"format": "jsonv2", "lat": lat, "lon": lon,
                                "zoom": 18, "accept-language": "zh"})
    url = "https://nominatim.openstreetmap.org/reverse?" + q
    req = urllib.request.Request(url, headers={
        "User-Agent": "photo-layout-printer/1.0 (personal local tool)"})
    place = ""
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read().decode("utf-8"))
        addr = data.get("address", {})
        display = [p.strip() for p in data.get("display_name", "").split(",")]

        def short(s, suffixes):
            s = (s or "").strip()
            for suf in suffixes:
                if s.endswith(suf) and len(s) > len(suf):
                    return s[:-len(suf)]
            return s

        def zh(s):
            return bool(s) and bool(re.search(r"[\u4e00-\u9fff]", s))

        # 省级：优先 address.state；直辖市（北京/上海等）Nominatim 不给 state，
        # 先用 ISO3166-2 代码映射；仍没有才从 display_name 尾部往前找「xx市」。
        # 不能从头部正序找：店名以「市」结尾（如「卜蜂莲花生活超市」）会被误认成城市，
        # 且 short() 会把店名末尾的「市」误当城市后缀截掉（曾打出「卜蜂莲花生活超·通州·…」）。
        prov = short(addr.get("state"), ("省", "自治区", "市"))
        if not prov:
            MUNI = {"CN-BJ": "北京", "CN-SH": "上海", "CN-TJ": "天津",
                    "CN-CQ": "重庆", "CN-HK": "香港", "CN-MO": "澳门"}
            prov = MUNI.get(addr.get("ISO3166-2-lvl4") or "", "")
        if not prov:
            poi_name = data.get("name") or ""
            for p in reversed(display):
                if p.endswith("市") and len(p) >= 3 and p != poi_name:
                    prov = short(p, ("市",))
                    break
        dist = short(addr.get("city") or addr.get("town") or addr.get("county"),
                     ("新区", "市", "区", "县", "旗"))   # 「浦东新区」→「浦东」：新区要放在「区」前
        town = short(addr.get("town") or addr.get("suburb") or addr.get("city_district")
                     or addr.get("quarter"), ("镇", "乡", "街道", "社区"))
        road = addr.get("road") or ""
        if not zh(road):
            road = ""     # 拉丁路名（如 Dufuchi Hutong）对中文打印没用
        poi = data.get("name") or addr.get("park") or ""
        if not zh(poi) or (addr.get("amenity") and not addr.get("building")):
            poi = ""      # 跳过「麦当劳」式小设施节点与拉丁名——太噪，不可信
        # 小区级：residential/neighbourhood 字段（如「天通苑」「XX小区」）
        resi = short(addr.get("residential") or addr.get("neighbourhood"), ("小区",))
        parts = []
        for p in (prov, dist):
            if p and (not parts or parts[-1] != p):
                parts.append(p)
        # 末级：小区名 > 匹配对象名（楼/碑/学校等）> 路名（镇/街道名不显示）
        specific = resi or poi or road or ""
        if specific and zh(specific) and (not parts or parts[-1] != specific):
            parts.append(specific)
        place = "·".join(parts).strip("·")[:60]
    except Exception as e:
        place = ""
        GEO_CACHE["__err__" + str(key)] = str(e)[:80]
    if place:
        GEO_CACHE[key] = place   # 空结果不缓存：网络抖动导致的失败，下次还能重试
    return place


def pending_jobs(printer):
    """解析 lpstat，列出未完成任务（附文件名、状态、已打印时长）；printer 为空 = 所有打印机"""
    cmd = ["lpstat", "-o"] + ([printer] if printer else [])
    _, out, _ = run(cmd)
    _, lout, _ = run(["lpstat", "-l", "-o"] + ([printer] if printer else []))
    # lpstat -l 的每个任务块（含 警报：job-printing = 正在打印）
    blocks, cur = {}, None
    for line in lout.splitlines():
        m2 = re.match(r"(\S+)-(\d+)\s+\S+\s+\d+\s+", line)
        if m2:
            cur = m2.group(2)
            blocks[cur] = line + "\n"
        elif cur is not None and line.startswith("\t"):
            blocks[cur] += line + "\n"
    labels = load_labels()
    jobs, pending_ids = [], []
    for line in out.splitlines():
        m = re.match(r"(\S+)-(\d+)\s+(\S+)\s+(\d+)\s+(.*)", line)
        if not m:
            continue
        jid = m.group(2)
        pending_ids.append(jid)
        elapsed = None
        try:
            ts = datetime.strptime(m.group(5).strip(), "%a %b %d %H:%M:%S %Y")
            elapsed = max(0, int(_time.time() - ts.timestamp()))
        except Exception:
            pass
        # 从打印日志查这个任务包含几张照片（桌面端无 meta 的任务没有张数）
        photos = 0
        try:
            with open(PRINT_LOG, encoding="utf-8") as lf:
                for r in json.load(lf):
                    if str(r.get("job")) == jid:
                        photos = len((r.get("meta") or {}).get("photos") or [])
                        break
        except Exception:
            pass
        printing = job_printing_seconds(jid) if "job-printing" in blocks.get(jid, "") else None
        jobs.append({"printer": m.group(1), "job": int(jid),
                     "name": labels.get(jid, ""),
                     "state": "打印中" if "job-printing" in blocks.get(jid, "") else "排队中",
                     "user": m.group(3), "size_kb": max(1, round(int(m.group(4)) / 1024)),
                     "time": m.group(5).strip(), "elapsed_s": elapsed,
                     "printing_s": printing, "photos": photos})
    # 只保留仍在队列中的映射
    if labels:
        save_labels({k: v for k, v in labels.items() if k in pending_ids})
    # 按打印顺序（任务号升序）标注序号：第 1 个 = 下一个打印
    jobs.sort(key=lambda j: j["job"])
    for i, j in enumerate(jobs):
        j["order"] = i + 1
    return {"jobs": jobs}


def cancel_print_jobs(printer, job=None):
    """取消任务：job 为空时取消该打印机全部任务（cancel -a）"""
    if job:
        rc, out, err = run(["cancel", str(job)], timeout=15)
    else:
        rc, out, err = run(["cancel", "-a", printer], timeout=15)
    msg = (out or err).strip()
    if rc == 0:
        return {"ok": True, "message": msg or ("已取消任务 #%s" % job if job else "已取消全部任务")}
    return {"ok": False, "error": msg or "取消命令执行失败"}


def ensure_queue_ready(printer):
    """队列被 CUPS 自动停用（上一个任务出错后会这样，直到有人手动恢复）或在拒绝新任务时先恢复，
    否则新任务只会一直排队、永远不打印。返回做了哪些恢复（空 = 本来就正常）"""
    fixed = []
    _, opt, _ = run(["lpoptions", "-p", printer])
    if re.search(r"\bprinter-state=5\b", opt):        # 5 = stopped；数值不随系统语言变
        rc, out, err = run(["cupsenable", printer], timeout=15)
        fixed.append("打印队列之前被停用，已重新启用" if rc == 0
                     else "打印队列处于停用状态，自动启用失败：" + (out or err).strip()[:80])
    rc, out, _ = run(["lpstat", "-a", printer])
    # 中文系统写「未接受请求 … Rejecting Jobs」，英文写 not accepting
    if rc == 0 and re.search(r"未接受|拒绝|not accepting|rejecting", out, re.I):
        rc, out, err = run(["cupsaccept", printer], timeout=15)
        fixed.append("打印队列之前拒绝任务，已恢复接收" if rc == 0
                     else "打印队列拒绝接收任务，自动恢复失败：" + (out or err).strip()[:80])
    return fixed


# 「打印中」任务的时长上限 = 10 分钟 + 每页 6 分钟（正常约 1~3 分钟/页）。
# 打印机掉线或重启后，CUPS 的 ipp 后端会握着死连接无限等待——既不报错也不重试，
# 整个队列被它挡住，所以超过上限的直接取消。
STUCK_BASE, STUCK_PER_PAGE = 600, 360
_reconcile_lock = threading.Lock()
_reconciled = set()        # 已核对过最终状态的任务号（内存）
_gone = {}                 # 不在队列、也查不到历史的任务 → 出现次数（连续两轮才认为 CUPS 已清掉历史）
_auto_canceled = set()     # 被自动取消的任务号（内存），释放时用于区分原因
_released_cache = None     # 已释放（没打出、可重新打印）的任务列表


def job_printing_seconds(jid):
    """「打印中」任务已经打印了多少秒：取 CUPS 的开始处理时间，不含排队等待；查不到返回 None"""
    _, out, _ = run(["ipptool", "-t", "ipp://localhost/jobs/%s" % jid,
                     "/usr/share/cups/ipptool/get-job-attributes.test"], timeout=5)
    m = re.search(r"time-at-processing \(integer\) = (\d+)", out)
    return max(0, int(_time.time()) - int(m.group(1))) if m else None

def stuck_limit(rec):
    pages = max(1, int(rec.get("pages") or 1))
    copies = max(1, int(rec.get("copies") or 1))
    return STUCK_BASE + STUCK_PER_PAGE * pages * copies

def job_history_states():
    """CUPS 里已结束的任务：{任务号: completed|canceled|aborted}。
    直接问本机 CUPS 的任务状态（IPP job-state 枚举，英文关键字），不受系统语言影响。
    不能用 lpstat 的「警报」行判断：被取消的挂起任务那里只写 processing-to-stop-point，
    和正常完成的任务一样，会误判成已完成"""
    _, out, _ = run(["ipptool", "-t", "ipp://localhost/",
                     "/usr/share/cups/ipptool/get-completed-jobs.test"])
    states, jid = {}, None
    for line in out.splitlines():
        m = re.match(r"\s*job-id \(integer\) = (\d+)", line)
        if m:
            jid = m.group(1)
        elif jid:
            m = re.match(r"\s*job-state \(enum\) = (\S+)", line)
            if m:
                states[jid] = m.group(1)
                jid = None
    return states

def released_photos():
    """已释放（没打出、可重新打印）的任务：[{job, name, reason, hashes}]，新的在前。
    hashes 是手机端的照片内容指纹，手机端据此把本机的「已打印」记录同步去掉"""
    global _released_cache
    if _released_cache is None:
        out = []
        for r in reversed(load_print_log()):
            if r.get("released"):
                out.append({"job": r.get("job"), "name": r.get("title"),
                            "reason": r.get("released_reason") or "canceled",
                            "hashes": [p.get("hash") for p in (r.get("meta") or {}).get("photos") or []
                                       if p.get("hash")]})
        _released_cache = out[:30]
    return _released_cache

def release_job(rec, reason):
    """没出纸的任务（取消/中止/超时）不算已打印：删掉这批照片的签名，日志里标记 released，
    手机端下次轮询 /api/queue 时会把这些照片恢复成可打印"""
    sig = rec.get("sig") or ""
    if not sig and (rec.get("meta") or {}).get("photos"):
        sig = photo_signature({"meta": rec["meta"]}, b"")   # 早期日志没存签名，按照片属性重算
    if sig:
        with _sigs_lock:
            seen = load_sigs()
            ent = seen.get(sig)
            # 同一批照片之后又成功打过（签名已被新任务覆盖）就不动，只释放属于这个任务的记录
            if ent and _sig_belongs_to(ent, rec):
                del seen[sig]
                save_sigs(seen)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with _log_lock:
            logs = load_print_log()
            for r in logs:
                if str(r.get("job")) == str(rec.get("job")) and r.get("time") == rec.get("time"):
                    r["released"] = now
                    r["released_reason"] = reason
            save_print_log(logs)
    except Exception as e:
        print("写打印日志失败:", e, file=sys.stderr)
    if _released_cache is not None:
        _released_cache.insert(0, {"job": rec.get("job"), "name": rec.get("title"), "reason": reason,
                                   "hashes": [p.get("hash") for p in (rec.get("meta") or {}).get("photos") or []
                                              if p.get("hash")]})
        del _released_cache[30:]
    print("任务 #%s 没有打出（%s），已释放照片可重新打印：%s" % (rec.get("job"), reason, rec.get("title")),
          file=sys.stderr)

def _sig_belongs_to(ent, rec):
    """签名记录是否属于这个任务：按任务号；升级前的旧记录没存任务号，按时间（相差不超过 5 秒）"""
    if ent.get("job"):
        return str(ent["job"]) == str(rec.get("job"))
    try:
        fmt = "%Y-%m-%d %H:%M:%S"
        return abs((datetime.strptime(ent.get("time", ""), fmt)
                    - datetime.strptime(rec.get("time", ""), fmt)).total_seconds()) <= 5
    except Exception:
        return False

def reconcile_jobs():
    """任务收尾检查（/api/queue 轮询和每次提交打印前都会跑）：
    ① 「打印中」超过合理时长的任务是卡死的，自动取消，让后面的任务能继续；
    ② 被取消/中止/超时的任务没出纸，释放这批照片（解除防重复锁定）。"""
    if not _reconcile_lock.acquire(blocking=False):
        return                      # 上一轮还没跑完，跳过这次
    try:
        tracked = [r for r in load_print_log()
                   if r.get("ok") and r.get("job") and not r.get("released")
                   and str(r["job"]) not in _reconciled]
        if not tracked:
            return
        pend = {str(j["job"]): j for j in pending_jobs(None)["jobs"]}
        need_hist = False
        for rec in tracked:
            jid = str(rec["job"])
            j = pend.get(jid)
            if j is None:
                need_hist = True    # 已离开队列，待核对最终状态
                continue
            if j["state"] != "打印中":
                continue            # 还在排队，正常
            secs = j.get("printing_s")
            if secs is None or secs <= stuck_limit(rec):
                continue
            print("任务 #%s 已打印 %d 分钟仍未完成（上限 %d 分钟），自动取消：%s"
                  % (jid, secs // 60, stuck_limit(rec) // 60, rec.get("title")), file=sys.stderr)
            if cancel_print_jobs(None, jid).get("ok"):
                _auto_canceled.add(jid)
        if not need_hist:
            return
        hist = job_history_states()
        gone = {}                  # 本轮「不在队列也查不到历史」的任务 → 连续两轮才放弃
        for rec in tracked:
            jid = str(rec["job"])
            if jid in pend:
                continue            # 还在队列里（含正在取消中的）
            st = hist.get(jid)
            if st and st != "completed":
                release_job(rec, "stuck" if jid in _auto_canceled else st)
            elif st:
                _reconciled.add(jid)    # 已完成
            else:
                # 查不到历史：多半是刚离开队列还没入档，下一轮再查；连续两轮都查不到 = CUPS 已清掉历史
                gone[jid] = _gone.get(jid, 0) + 1
                if gone[jid] >= 2:
                    _reconciled.add(jid)
        _gone.clear()
        _gone.update(gone)
    finally:
        _reconcile_lock.release()

def queue_jobs(printer):
    """列出某打印机当前未完成的任务，附文件名与状态；顺带做一次任务收尾检查
    （页面每 15 秒轮询一次，所以卡死任务最多十几分钟内会被清掉），
    并把已释放（可重新打印）的任务带给页面"""
    reconcile_jobs()
    return {"jobs": pending_jobs(printer)["jobs"], "released": released_photos()}


def handle_open(data):
    try:
        pdf = base64.b64decode(data.get("pdf") or "")
    except Exception:
        pdf = b""
    if not pdf:
        return {"ok": False, "error": "未收到内容"}
    fd, path = tempfile.mkstemp(prefix="photo_layout_", suffix=".pdf")
    with os.fdopen(fd, "wb") as f:
        f.write(pdf)
    rc, out, err = run(["open", path])
    if rc == 0:
        return {"ok": True, "message": "已在「预览」中打开：" + path, "path": path}
    return {"ok": False, "error": (out or err).strip()}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path  # 容忍查询串，/m?t=xx 也能命中
        if path in ("/m4", "/mobile4", "/mobile4.html"):
            try:
                with open(os.path.join(ROOT, "mobile4.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError as e:
                self._send(500, json.dumps({"error": str(e)}).encode())
        elif path in ("/m", "/mobile", "/mobile.html"):
            try:
                with open(os.path.join(ROOT, "mobile.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError as e:
                self._send(500, json.dumps({"error": str(e)}).encode())
        elif path in ("/", "/index.html"):
            try:
                with open(os.path.join(ROOT, "index.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError as e:
                self._send(500, json.dumps({"error": str(e)}).encode())
        elif path == "/api/log":
            try:
                with open(PRINT_LOG, encoding="utf-8") as f:
                    logs = json.load(f)
            except Exception:
                logs = []
            self._send(200, json.dumps({"logs": logs[-100:]}, ensure_ascii=False).encode())
        elif path == "/api/printers":
            self._send(200, json.dumps(list_printers()).encode())
        elif self.path.startswith("/api/geocode"):
            q = parse_qs(urlparse(self.path).query)
            try:
                lat = float(q.get("lat", ["0"])[0]); lon = float(q.get("lon", ["0"])[0])
                self._send(200, json.dumps({"place": geocode_place(lat, lon)}).encode())
            except Exception as e:
                self._send(200, json.dumps({"place": "", "error": str(e)[:80]}).encode())
        elif self.path.startswith("/api/queue"):
            q = parse_qs(urlparse(self.path).query)
            p = (q.get("printer") or [""])[0]
            self._send(200, json.dumps(queue_jobs(p)).encode())
        elif self.path.startswith("/api/options"):
            q = parse_qs(urlparse(self.path).query)
            p = (q.get("printer") or [""])[0]
            self._send(200, json.dumps(options_payload(p) if p else
                                       {"groups": [], "pagesize": {}, "mediatype": {}, "borderless": {}}).encode())
        else:
            self._send(404, b'{"error":"not found"}')

    def do_POST(self):
        # 兼容旧页面的无 body 全部重置；带 photos 的 body 则只重置当前照片
        if self.path == "/api/reset_printed" and int(self.headers.get("Content-Length") or 0) == 0:
            return self._send(200, json.dumps(reset_printed_records()).encode())
        try:
            n = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(n))
        except Exception:
            return self._send(400, b'{"ok":false,"error":"bad request"}')
        if self.path == "/api/reset_printed":
            self._send(200, json.dumps(reset_printed_records(data), ensure_ascii=False).encode())
        elif self.path == "/api/print":
            self._send(200, json.dumps(handle_print(data)).encode())
        elif self.path == "/api/cancel":
            self._send(200, json.dumps(cancel_print_jobs(
                (data.get("printer") or "").strip(),
                data.get("job"))).encode())
        elif self.path == "/api/open":
            self._send(200, json.dumps(handle_open(data)).encode())
        else:
            self._send(404, b'{"error":"not found"}')

    def log_message(self, *a):
        pass


def main():
    # 绑定 0.0.0.0：手机在同一 WiFi 下可通过 http://电脑IP:8791/m 访问手机版
    try:
        srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    except OSError:
        print("端口 %d 已被占用，服务可能已在运行，直接打开浏览器即可：" % PORT)
        print("  http://127.0.0.1:%d" % PORT)
        return
    print("照片排版打印服务已启动：http://127.0.0.1:%d  （Ctrl+C 退出）" % PORT)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止")


if __name__ == "__main__":
    main()
