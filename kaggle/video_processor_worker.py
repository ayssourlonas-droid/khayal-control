# -*- coding: utf-8 -*-
"""
video_processor_worker.py — عامل معالجة الفيديو على Kaggle (قناة kaggle_video)

يحل محل الملف الضائع. نفس نمط extract_video_urls_remote.py:
  Godot  ──(channel=video)──▶  Render /ws/kaggle_video  ──▶  هذا العامل
  هذا العامل ──(نتائج/تقدّم)──▶  Render ──▶ Godot

الاستعمال: انسخ الملف كله في خلية واحدة بـ Kaggle ثم شغّله (Save & Run All مقبول).
يثبّت websockets/requests إن كانا ناقصين، ويستعمل ffmpeg الموجود في Kaggle.
(1) عدّل RENDER_WS_URL إن اختلف خادمك.
(2) مفاتيح Streamtape تصل مع كل أمر (streamtape_login/streamtape_key) أو من
    Kaggle Secrets بالاسمين STREAMTAPE_LOGIN و STREAMTAPE_KEY.

الأوامر المدعومة (حقل command):
  process_video : تعديل فيديو بقائمة عمليات (نفس أمر VideoEditor.gd)
  split_tracks  : فصل الصورة والأصوات والترجمات إلى ملفات مستقلة لتوفير المساحة
                  (فيديو بلا صوت + ملف لكل لغة صوت + ملف لكل ترجمة)
  hls_publish   : تقطيع الفيلم إلى HLS (مقاطع .ts) بجودات 1080/480/240 (حسب المصدر) وأصوات مستقلة،
                  ورفعه إلى Cloudflare R2 عبر روابط مؤقتة من خادم Render (r2_api + r2_token في الأمر)
                  + ملفات الترجمة .vtt. الناتج: final_video_url = رابط master.m3u8

العمليات (operations[].id): trim, fade, crop, aspect, fps, format, watermark,
  remove_watermark, audio_sync, enhance, cut (بلا معاملات: يُتجاهل مع تنبيه)

حدود مقصودة:
  • remove_watermark لا يُنفَّذ إلا إذا حمل الأمر license من: CC0-1.0 أو
    PUBLIC-DOMAIN أو OWNED، وقيمة region = {x,y,w,h}. غير ذلك يُرفض الأمر.
  • Real-ESRGAN غير مثبّت هنا؛ يُستبدل بتحسين ffmpeg بسيط مع تنبيه.
"""

import os
import re
import sys
import json
import time
import shutil
import asyncio
import subprocess
import traceback

RENDER_WS_URL = "wss://render-khayal.onrender.com/ws/kaggle_video"
RECONNECT_DELAY_SECONDS = 5
KIND = "cpu"  # cpu | gpu — يستبدله workflow التشغيل (kaggle-worker.yml) حسب نوع الجلسة
IDLE_EXIT_SECONDS = 900  # يغلق العامل نفسه بعد 15 دقيقة بلا أوامر لحماية حصة Kaggle
IDLE_AFTER_JOB_SECONDS = 2400  # بعد أول مهمة: ينتظر 40 دقيقة ليتمكن التطبيق من استرجاع النتائج بعد عودة المستخدم
WORK_DIR = "/kaggle/working/video_work"

REMOVE_WM_LICENSES = {"CC0-1.0", "CC0", "PUBLIC-DOMAIN", "OWNED"}
FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
]


def _ensure_package(pip_name, import_name=None):
    try:
        __import__(import_name or pip_name)
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", pip_name])


for _p in ("requests", "websockets"):
    try:
        _ensure_package(_p)
    except Exception as _e:  # الاختبار المحلي لا يحتاجهما
        print("⚠️ تعذّر تثبيت", _p, _e)

try:
    import requests
except ImportError:
    requests = None


# ============================ أدوات عامة ============================

class PlanError(Exception):
    """خطأ في الأمر نفسه (معاملات ناقصة، رخصة لا تسمح...). يُعرض كما هو للمستخدم."""


def _num(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def probe(path):
    """يرجع معلومات ffprobe: المدة، الأبعاد، fps، وجود صوت، قائمة المسارات."""
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
        capture_output=True, text=True)
    if r.returncode != 0:
        raise PlanError("تعذّر قراءة الملف (ffprobe): " + r.stderr.strip()[-300:])
    j = json.loads(r.stdout or "{}")
    streams = j.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    fps = 0.0
    if v and v.get("avg_frame_rate", "0/0") not in ("0/0", ""):
        try:
            a, b = v["avg_frame_rate"].split("/")
            fps = float(a) / float(b) if float(b) else 0.0
        except Exception:
            fps = 0.0
    dur = _num(j.get("format", {}).get("duration"), 0.0)
    return {
        "duration": dur,
        "width": int(v.get("width", 0)) if v else 0,
        "height": int(v.get("height", 0)) if v else 0,
        "fps": fps,
        "has_video": v is not None,
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
        "streams": streams,
    }


def _escape_text(t):
    # هروب نص drawtext
    return (str(t).replace("\\", "\\\\").replace(":", "\\:").replace("'", "’")
            .replace("%", "\\%").replace(",", "\\,"))


def _find_font():
    for p in FONT_CANDIDATES:
        if os.path.exists(p):
            return p
    return ""


def _is_url(s):
    return str(s).startswith(("http://", "https://"))


# ============================ بناء خطة ffmpeg ============================

def _ops_map(cmd):
    ops = {}
    for op in cmd.get("operations", []) or []:
        if isinstance(op, dict) and op.get("id"):
            ops[op["id"]] = op
    return ops


def _wm_xy(pos):
    m = 20
    return {
        "TL": (f"{m}", f"{m}"), "TR": (f"W-w-{m}", f"{m}"),
        "BL": (f"{m}", f"H-h-{m}"), "BR": (f"W-w-{m}", f"H-h-{m}"),
        "C": ("(W-w)/2", "(H-h)/2"),
    }.get(str(pos).upper(), (f"W-w-{m}", f"H-h-{m}"))


def _text_xy(pos):
    m = 20
    return {
        "TL": (str(m), str(m)), "TR": ("w-text_w-%d" % m, str(m)),
        "BL": (str(m), "h-text_h-%d" % m), "BR": ("w-text_w-%d" % m, "h-text_h-%d" % m),
        "C": ("(w-text_w)/2", "(h-text_h)/2"),
    }.get(str(pos).upper(), ("w-text_w-%d" % m, "h-text_h-%d" % m))


def build_plan(cmd, src, src_info, wm_path=None, audio_path=None, audio_info=None):
    """
    تبني قائمة وسائط ffmpeg من الأمر. دالة نقية (لا تشغّل شيئاً) كي تُختبر محلياً.
    ترجع dict: args (قائمة), ext, warnings (قائمة), eff_duration (مدة الناتج التقريبية).
    """
    ops = _ops_map(cmd)
    warnings = []
    dur = src_info["duration"] or 0.0
    W, H = src_info["width"], src_info["height"]

    fmt = str(ops.get("format", {}).get("value") or cmd.get("format") or "mp4").lower()
    if fmt not in ("mp4", "mov", "webm", "mkv"):
        warnings.append(f"صيغة غير معروفة ({fmt}) — استُعملت mp4")
        fmt = "mp4"

    # ---------- القص ----------
    t_start, t_end = None, None
    if "trim" in ops:
        v = ops["trim"].get("value") or {}
        t_start, t_end = _num(v.get("start")), _num(v.get("end"))
        if t_start is None or t_end is None or t_end <= t_start:
            raise PlanError("معاملات القص غير صحيحة (start/end)")
    eff = (t_end if t_end is not None else dur) - (t_start or 0.0) if (t_end or dur) else 0.0

    # ---------- رخصة إزالة العلامة ----------
    vf = []
    if "remove_watermark" in ops:
        lic = str(cmd.get("license", "")).strip().upper()
        if lic not in REMOVE_WM_LICENSES:
            raise PlanError(
                "إزالة العلامة المائية مرفوضة: يجب أن يحمل الأمر حقل license من "
                "CC0-1.0 أو PUBLIC-DOMAIN أو OWNED (الفيلم الحالي: «%s»)" % (lic or "غير محدد"))
        reg = ops["remove_watermark"].get("value")
        if not isinstance(reg, dict) or not all(k in reg for k in ("x", "y", "w", "h")):
            raise PlanError("إزالة العلامة تحتاج المنطقة value={x,y,w,h} بالبكسل")
        vf.append("delogo=x=%d:y=%d:w=%d:h=%d" % (int(reg["x"]), int(reg["y"]), int(reg["w"]), int(reg["h"])))

    # ---------- حذف مقاطع من الوسط (cut) ----------
    af = []
    if "cut" in ops:
        segs = []
        for sg in (ops["cut"].get("value") or []):
            if isinstance(sg, dict):
                a_, b_ = _num(sg.get("start")), _num(sg.get("end"))
                if a_ is not None and b_ is not None and b_ > a_:
                    # الأزمنة مطلقة في الفيلم؛ بعد -ss تبدأ الخطوط الزمنية من صفر
                    a_, b_ = a_ - (t_start or 0.0), b_ - (t_start or 0.0)
                    if b_ > 0:
                        segs.append((max(a_, 0.0), b_))
        if segs:
            expr = "+".join("between(t\\,%g\\,%g)" % (a_, b_) for a_, b_ in segs)
            vf.append("select='not(%s)',setpts=N/FRAME_RATE/TB" % expr)
            af.append("aselect='not(%s)',asetpts=N/SR/TB" % expr)
            eff = max(eff - sum(min(b_, eff) - a_ for a_, b_ in segs if a_ < eff), 0.1)

    # ---------- طمس مناطق (blur): بإحداثيات الفيلم الأصلي، قبل أي اقتصاص ----------
    if "blur" in ops:
        regs = ops["blur"].get("value")
        regs = regs if isinstance(regs, list) else [regs]
        n_ = 0
        for rg in regs:
            if isinstance(rg, dict) and all(k in rg for k in ("x", "y", "w", "h")):
                x_, y_, w_, h_ = [max(int(_num(rg[k], 0)), 0) for k in ("x", "y", "w", "h")]
                if w_ < 4 or h_ < 4:
                    continue
                # نصف قطر الطمس لا يتجاوز ربع أصغر ضلع (قيد boxblur على قنوات اللون)
                st = min(max(int(_num(rg.get("strength"), 20)), 2), max(min(w_, h_) // 4, 1))
                n_ += 1
                vf.append("split=2[bs%d][bt%d];[bs%d]crop=%d:%d:%d:%d,boxblur=%d:2[bb%d];[bt%d][bb%d]overlay=%d:%d"
                          % (n_, n_, n_, w_, h_, x_, y_, st, n_, n_, n_, x_, y_))
        if not n_:
            warnings.append("الطمس بلا مناطق صالحة — تُجوهل")

    # ---------- اقتصاص / أبعاد ----------
    if "crop" in ops:
        v = ops["crop"].get("value")
        if isinstance(v, dict) and all(k in v for k in ("x", "y", "w", "h")):
            vf.append("crop=%d:%d:%d:%d" % (int(v["w"]), int(v["h"]), int(v["x"]), int(v["y"])))
        else:
            warnings.append("الاقتصاص بلا مستطيل value={x,y,w,h} — تُجوهل العملية")
    if "aspect" in ops:
        m = re.match(r"^(\d+):(\d+)$", str(ops["aspect"].get("value", "")))
        if m and int(m.group(2)):
            a = int(m.group(1)) / int(m.group(2))
            vf.append("crop=w='trunc(min(iw\\,ih*%.6f)/2)*2':h='trunc(min(ih\\,iw/%.6f)/2)*2'" % (a, a))
        else:
            warnings.append("نسبة الأبعاد غير صالحة — تُجوهلت")

    # ---------- تدوير / قلب ----------
    if "rotate" in ops:
        deg = int(_num(ops["rotate"].get("value"), 0)) % 360
        vf += {90: ["transpose=1"], 180: ["hflip", "vflip"], 270: ["transpose=2"]}.get(deg, [])
    if "flip" in ops:
        fv = str(ops["flip"].get("value", "")).lower()
        if "h" in fv:
            vf.append("hflip")
        if "v" in fv:
            vf.append("vflip")

    # ---------- ألوان ----------
    if "color" in ops:
        cv = ops["color"].get("value") or {}
        if isinstance(cv, dict):
            br, ct, sa = (_num(cv.get("brightness"), 0.0), _num(cv.get("contrast"), 1.0), _num(cv.get("saturation"), 1.0))
            if (br, ct, sa) != (0.0, 1.0, 1.0):
                vf.append("eq=brightness=%.3f:contrast=%.3f:saturation=%.3f" % (min(max(br, -1), 1), min(max(ct, 0), 2), min(max(sa, 0), 3)))

    # ---------- تحسينات ffmpeg (بلا ذكاء اصطناعي) ----------
    if "deinterlace" in ops:
        vf.insert(0, "yadif=mode=0")
    if "denoise" in ops:
        lvl = str(ops["denoise"].get("value") or "light").lower()
        vf.append("nlmeans=s=3:p=5:r=11" if lvl == "strong" else "hqdn3d=2:1.5:3:3")
    if "deband" in ops:
        vf.append("deband=1thr=0.03:2thr=0.03:3thr=0.03:range=16:blur=1")
    if "stabilize" in ops:
        vf += ["format=yuv420p", "deshake=rx=32:ry=32:edge=mirror"]
    if "sharpen" in ops:
        vf.append("unsharp=5:5:0.9:5:5:0.0")
    if "audio_denoise" in ops:
        af.append("afftdn=nf=-25")
    if "loudnorm" in ops:
        af.append("loudnorm=I=-16:TP=-1.5:LRA=11")

    # ---------- سرعة ----------
    if "speed" in ops:
        sp = _num(ops["speed"].get("value"), 1.0) or 1.0
        sp = min(max(sp, 0.25), 4.0)
        if abs(sp - 1.0) > 1e-3:
            vf.append("setpts=PTS/%.6f" % sp)
            r_ = sp
            while r_ > 2.0:
                af.append("atempo=2.0")
                r_ /= 2.0
            while r_ < 0.5:
                af.append("atempo=0.5")
                r_ /= 0.5
            af.append("atempo=%.6f" % r_)
            eff = eff / sp

    # ---------- مستوى الصوت ----------
    if "volume" in ops:
        gv = _num(ops["volume"].get("value"), 1.0)
        if gv is not None and abs(gv - 1.0) > 1e-3:
            af.append("volume=%.3f" % min(max(gv, 0.0), 4.0))

    # ---------- الدقة ----------
    res = str(cmd.get("resolution", ""))
    mres = re.match(r"^(\d{3,4})p$", res)
    if mres:
        vf.append("scale=-2:%s" % mres.group(1))

    # ---------- fps ----------
    fps_val = ops.get("fps", {}).get("value") or cmd.get("fps")
    fps_val = _num(fps_val)
    if fps_val:
        vf.append("fps=%g" % fps_val)
    elif cmd.get("normalize_fps") and src_info["fps"]:
        vf.append("fps=%g" % round(src_info["fps"]))

    # ---------- تنعيم الحركة (رفع عدد الإطارات بالاستيفاء؛ بطيء على المعالج) ----------
    if "interpolate" in ops:
        tgt = int(_num(ops["interpolate"].get("value"), 60) or 60)
        vf.append("minterpolate=fps=%d:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1" % min(max(tgt, 25), 120))

    # ---------- تحسين ----------
    if "enhance" in ops or cmd.get("enhance"):
        if "esrgan" in str(cmd.get("enhance_method", "")).lower():
            warnings.append("Real-ESRGAN غير مثبّت على هذا العامل — استُعمل التحسين البسيط")
        vf.append("hqdn3d=1.5:1.5:6:6")
        vf.append("unsharp=5:5:0.8:3:3:0.4")

    # ---------- فيد ----------
    if "fade" in ops:
        d = 1.0
        vf += ["fade=t=in:st=0:d=%g" % d]
        af += ["afade=t=in:st=0:d=%g" % d]
        if eff > 2 * d:
            vf += ["fade=t=out:st=%g:d=%g" % (eff - d, d)]
            af += ["afade=t=out:st=%g:d=%g" % (eff - d, d)]

    # ---------- الصوت: مزامنة / مصدر خارجي ----------
    sync = ops.get("audio_sync", {}).get("value") or {}
    offset = _num(sync.get("offset_seconds"), 0.0) if isinstance(sync, dict) else 0.0
    use_ext = bool(audio_path)
    remove_orig = (bool(sync.get("remove_original")) if isinstance(sync, dict) else False) or ("mute" in ops)
    stretch = bool(sync.get("stretch")) if isinstance(sync, dict) else False

    # ---------- إدخالات ffmpeg ----------
    args = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-progress", "pipe:1", "-nostats"]
    if t_start is not None:
        args += ["-ss", "%g" % t_start]
    if t_end is not None:
        args += ["-to", "%g" % t_end]
    args += ["-i", src]
    idx = 1
    a_idx = wm_idx = None
    if use_ext:
        args += ["-i", audio_path]
        a_idx, idx = idx, idx + 1
    wm = ops.get("watermark", {}).get("value")
    wm_is_text = isinstance(wm, dict) and wm.get("type") == "text"
    if isinstance(wm, dict) and not wm_is_text:
        if wm_path:
            if wm.get("type") == "video":
                args += ["-stream_loop", "-1"]
            args += ["-i", wm_path]
            wm_idx, idx = idx, idx + 1
        else:
            warnings.append("علامة مائية بلا مصدر صورة/فيديو — تُجوهلت")

    # ---------- الرسم البياني للفلاتر ----------
    parts = []
    vlabel = "0:v"
    if vf:
        parts.append("[0:v]" + ",".join(vf) + "[v1]")
        vlabel = "v1"

    if isinstance(wm, dict) and (wm_is_text or wm_idx is not None):
        op_ = _num(wm.get("opacity"), 1.0)
        op_ = op_ / 100.0 if op_ > 1 else op_
        if wm_is_text:
            txt = str(wm.get("text", "")).strip()
            if txt:
                col = str(wm.get("color", "ffffff")).lstrip("#")[:6] or "ffffff"
                size = int(_num(wm.get("font_size"), 36))
                x, y = _text_xy(wm.get("position", "BR"))
                font = _find_font()
                ff = ":fontfile=%s" % font if font else ""
                parts.append("[%s]drawtext=text='%s':fontsize=%d:fontcolor=0x%s@%g:x=%s:y=%s%s[v2]" %
                             (vlabel, _escape_text(txt), size, col, op_, x, y, ff))
                vlabel = "v2"
            else:
                warnings.append("علامة نصية فارغة — تُجوهلت")
        else:
            sc = _num(wm.get("scale"), 0.2)
            sc = sc / 100.0 if sc > 1 else sc
            x, y = _wm_xy(wm.get("position", "BR"))
            parts.append("[%d:v]format=rgba,colorchannelmixer=aa=%g[wmraw]" % (wm_idx, op_))
            parts.append("[wmraw][%s]scale2ref=w=oh*mdar:h=ih*%g[wms][base]" % (vlabel, max(sc, 0.02) * 0.5))
            parts.append("[base][wms]overlay=%s:%s:shortest=1[v2]" % (x, y))
            vlabel = "v2"

    # الصوت
    alabel = None
    if use_ext:
        chain = []
        if stretch and audio_info and audio_info.get("duration") and eff:
            ratio = audio_info["duration"] / eff
            if 0.5 <= ratio <= 2.0:
                chain.append("atempo=%.6f" % ratio)
            else:
                warnings.append("نسبة تمديد الصوت خارج 0.5–2 — تُجوهل التمديد")
        if offset > 0:
            ms = int(offset * 1000)
            chain.append("adelay=%d|%d" % (ms, ms))
        elif offset < 0:
            chain.append("atrim=start=%g,asetpts=PTS-STARTPTS" % abs(offset))
        chain += af
        parts.append("[%d:a]%s[a1]" % (a_idx, ",".join(chain) if chain else "anull"))
        alabel = "a1"
        if not remove_orig and src_info["has_audio"]:
            parts.append("[0:a][a1]amix=inputs=2:duration=first:normalize=0[a2]")
            alabel = "a2"
    elif src_info["has_audio"]:
        chain = []
        if offset > 0:
            ms = int(offset * 1000)
            chain.append("adelay=%d|%d" % (ms, ms))
        elif offset < 0:
            chain.append("atrim=start=%g,asetpts=PTS-STARTPTS" % abs(offset))
        chain += af
        if chain and not remove_orig:
            parts.append("[0:a]%s[a1]" % ",".join(chain))
            alabel = "a1"
        elif not remove_orig:
            alabel = "0:a"

    if parts:
        args += ["-filter_complex", ";".join(parts)]
    args += ["-map", "[%s]" % vlabel if vlabel != "0:v" else "0:v:0"]
    if alabel:
        args += ["-map", "[%s]" % alabel if not alabel.startswith("0:") else alabel]
    args += ["-sn"]

    if fmt == "webm":
        args += ["-c:v", "libvpx-vp9", "-crf", "32", "-b:v", "0", "-row-mt", "1", "-c:a", "libopus", "-b:a", "128k"]
    else:
        args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
                 "-c:a", "aac", "-b:a", "160k"]
        if fmt in ("mp4", "mov"):
            args += ["-movflags", "+faststart"]
    return {"args": args, "ext": fmt, "warnings": warnings, "eff_duration": eff}


# ============================ فصل المسارات ============================

def build_split_plan(src, info, out_dir):
    """يرجع قائمة مهام: (اسم, أوامر ffmpeg, ملف الناتج, نوع). الفيديو نسخ بلا إعادة ترميز."""
    jobs = []
    vid = os.path.join(out_dir, "video_only.mp4")
    jobs.append(("video", ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", src,
                           "-map", "0:v:0", "-an", "-sn", "-c:v", "copy", "-movflags", "+faststart", vid],
                 vid, "video"))
    ai = si = 0
    for s in info["streams"]:
        lang = (s.get("tags", {}) or {}).get("language", "und")
        lang = re.sub(r"[^a-zA-Z0-9_-]", "", lang) or "und"
        if s.get("codec_type") == "audio":
            out = os.path.join(out_dir, "audio_%d_%s.m4a" % (ai, lang))
            codec = ["-c:a", "copy"] if s.get("codec_name") in ("aac", "mp4a") else ["-c:a", "aac", "-b:a", "128k"]
            jobs.append(("audio:" + lang, ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", src,
                                           "-map", "0:a:%d" % ai, "-vn", "-sn"] + codec + [out], out, "audio"))
            ai += 1
        elif s.get("codec_type") == "subtitle":
            if s.get("codec_name") in ("hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"):
                si += 1  # ترجمة صورية: لا تُحوَّل لنص
                continue
            out = os.path.join(out_dir, "sub_%d_%s.vtt" % (si, lang))
            jobs.append(("sub:" + lang, ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", src,
                                         "-map", "0:s:%d" % si, "-c:s", "webvtt", out], out, "subtitle"))
            si += 1
    return jobs


# ============================ HLS + رفع R2 ============================

DEFAULT_LADDER = {1080: "4500k", 720: "2800k", 480: "1300k", 360: "800k", 240: "420k"}
DEFAULT_QUALITIES = [1080, 480, 240]
CTYPES = {".m3u8": "application/vnd.apple.mpegurl", ".ts": "video/mp2t", ".vtt": "text/vtt"}


def _lang(s, i):
    l = re.sub(r"[^a-zA-Z]", "", ((s.get("tags") or {}).get("language") or "und"))[:3].lower()
    return l or "und"


def build_hls_plan(info, out_dir, qualities=None):
    """
    يبني أمر ffmpeg واحداً ينتج: master.m3u8 + قائمة فيديو لكل جودة (بلا صوت) + قائمة لكل لغة صوت (EXT-X-MEDIA)،
    مقاطع .ts بطول 4 ثوانٍ. لا تُكبَّر الدقة فوق المصدر؛ وإن كان المصدر أصغر من كل الجودات استُعملت دقته.
    ترجع (args, rungs, audio_names).
    """
    src_h = info["height"] or 240
    want = sorted({int(q) for q in (qualities or DEFAULT_QUALITIES) if str(q).isdigit()}, reverse=True)
    rungs = [q for q in want if q <= src_h] or [min(src_h, max(want) if want else src_h)]
    if not rungs or rungs[0] < src_h * 0.95:
        rungs.insert(0, src_h)  # أعلى دقة للمصدر نفسه إن لم تكن بين المطلوبة (مثل مصدر 360p أو 720p)
    n = len(rungs)
    fc = "[0:v]split=%d%s;" % (n, "".join("[s%d]" % i for i in range(n)))
    fc += ";".join("[s%d]scale=-2:%d[o%d]" % (i, h, i) for i, h in enumerate(rungs))
    args = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-progress", "pipe:1", "-nostats",
            "-i", "SRC", "-filter_complex", fc]
    for i, h in enumerate(rungs):
        br = DEFAULT_LADDER.get(h) or "%dk" % max(300, int(h * 4.2))
        kb = int(br[:-1])
        args += ["-map", "[o%d]" % i, "-c:v:%d" % i, "libx264", "-preset:v:%d" % i, "veryfast",
                 "-b:v:%d" % i, br, "-maxrate:v:%d" % i, "%dk" % int(kb * 1.2), "-bufsize:v:%d" % i, "%dk" % (kb * 2),
                 "-pix_fmt:v:%d" % i, "yuv420p"]
    audio_names = []
    j = 0
    for s in info["streams"]:
        if s.get("codec_type") == "audio":
            args += ["-map", "0:a:%d" % j, "-c:a:%d" % j, "aac", "-b:a:%d" % j, "128k", "-ac:a:%d" % j, "2"]
            audio_names.append("a%d_%s" % (j, _lang(s, j)))
            j += 1
    vmap = ["v:%d,agroup:aud,name:v%d" % (i, h) if audio_names else "v:%d,name:v%d" % (i, h) for i, h in enumerate(rungs)]
    amap = ["a:%d,agroup:aud,language:%s,name:%s%s" % (k, nm.split("_")[1], nm, ",default:yes" if k == 0 else "")
            for k, nm in enumerate(audio_names)]
    args += ["-force_key_frames", "expr:gte(t,n_forced*4)", "-sc_threshold", "0",
             "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "vod", "-hls_flags", "independent_segments",
             "-hls_segment_type", "mpegts", "-hls_segment_filename", "%v/seg_%05d.ts",
             "-master_pl_name", "master.m3u8", "-var_stream_map", " ".join(vmap + amap), "%v/index.m3u8"]
    return args, rungs, audio_names


def r2_presign(api, token, keys):
    """يطلب من خادم Render روابط PUT مؤقتة (دفعات ≤200). يرجع (dict key→url, public_base)."""
    urls, public = {}, ""
    for i in range(0, len(keys), 200):
        r = requests.post(api.rstrip("/") + "/r2/presign", json={"keys": keys[i:i + 200]},
                          headers={"Authorization": "Bearer " + token}, timeout=60)
        if r.status_code != 200:
            raise PlanError("خادم Render رفض طلب روابط الرفع (%d): %s" % (r.status_code, r.text[:200]))
        j = r.json()
        urls.update(j.get("urls", {}))
        public = j.get("public_base", public)
    return urls, public


def r2_put_all(files, urls, on_progress=None, workers=8):
    """files: [(key, path)] — يرفع بالتوازي مع 3 محاولات لكل ملف."""
    import concurrent.futures as cf
    done = [0]

    def one(item):
        key, path = item
        ct = CTYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream")
        last = None
        for attempt in range(3):
            try:
                with open(path, "rb") as f:
                    r = requests.put(urls[key], data=f, headers={"Content-Type": ct}, timeout=600)
                if r.status_code in (200, 201):
                    return
                last = "HTTP %d %s" % (r.status_code, r.text[:120])
            except Exception as e:
                last = str(e)
            time.sleep(1 + attempt * 2)
        raise PlanError("فشل رفع %s: %s" % (key, last))

    with cf.ThreadPoolExecutor(workers) as ex:
        for _ in ex.map(one, files):
            done[0] += 1
            if on_progress:
                on_progress(done[0], len(files))


# ============================ التنزيل والرفع ============================

def download(url, dest):
    if not _is_url(url):
        if os.path.exists(url):
            return url  # مسار محلي (للاختبار)
        raise PlanError("المصدر ليس رابطاً ولا ملفاً موجوداً: " + str(url)[:120])
    if requests is None:
        raise PlanError("مكتبة requests غير متاحة")
    with requests.get(url, stream=True, timeout=60, allow_redirects=True) as r:
        if r.status_code != 200:
            raise PlanError("فشل تنزيل المصدر (HTTP %d)" % r.status_code)
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    return dest


def _secret(name):
    try:
        from kaggle_secrets import UserSecretsClient  # type: ignore
        return UserSecretsClient().get_secret(name)
    except Exception:
        return os.environ.get(name, "")


def streamtape_upload(path, login, key):
    """رفع ملف عبر واجهة Streamtape (file/ul ثم POST). غير مجرَّب على حساب حقيقي."""
    if not (login and key and requests):
        return ""
    r = requests.get("https://api.streamtape.com/file/ul", params={"login": login, "key": key}, timeout=30)
    j = r.json()
    up = (j.get("result") or {}).get("url")
    if not up:
        raise PlanError("Streamtape رفض طلب الرفع: " + str(j.get("msg", j))[:200])
    with open(path, "rb") as f:
        r2 = requests.post(up, files={"file1": (os.path.basename(path), f)}, timeout=3600)
    try:
        j2 = r2.json()
    except Exception:
        raise PlanError("رد غير مفهوم بعد الرفع: " + r2.text[:200])
    res = j2.get("result") or {}
    link = res.get("url") or ""
    if not link and res.get("id"):
        link = "https://streamtape.com/v/%s" % res["id"]
    return link


# ============================ التنفيذ ============================

ESRGAN_MODELS = {
    "general": ("realesr-general-x4v3.pth", 32,
                "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-x4v3.pth"),
    "anime": ("realesr-animevideov3.pth", 16,
              "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-animevideov3.pth"),
}
ESRGAN_MAX_SECONDS = 20 * 60   # أطول مدة (بعد القص) تُرفع بالذكاء الاصطناعي؛ أكثر منها تُستعمل الطريقة الكلاسيكية
ESRGAN_MAX_INPUT_H = 720       # أعلى ارتفاع مدخل (الإطار أكبر من هذا لا يُضخَّم بالذكاء الاصطناعي)


def _gpu_ready():
    try:
        import torch
        return bool(torch.cuda.is_available())
    except Exception:
        return False


def esrgan_upscale(src, dst, scale, style, info, progress=None):
    """رفع دقة الفيديو إطاراً إطاراً بنموذج Real-ESRGAN المدمج (SRVGGNetCompact) على GPU، بلا حزمة basicsr.
    يتطلب torch وGPU وإنترنتاً لتنزيل الأوزان. يرمي استثناءً عند أي فشل ليعود المستدعي للطريقة الكلاسيكية."""
    import numpy as np
    import torch
    import torch.nn as nn
    import torch.nn.functional as F

    fname, nconv, url = ESRGAN_MODELS.get(style, ESRGAN_MODELS["general"])

    class SRVGGNetCompact(nn.Module):
        def __init__(self, num_in_ch=3, num_out_ch=3, num_feat=64, num_conv=16, upscale=4):
            super().__init__()
            self.upscale = upscale
            self.body = nn.ModuleList()
            self.body.append(nn.Conv2d(num_in_ch, num_feat, 3, 1, 1))
            self.body.append(nn.PReLU(num_parameters=num_feat))
            for _ in range(num_conv):
                self.body.append(nn.Conv2d(num_feat, num_feat, 3, 1, 1))
                self.body.append(nn.PReLU(num_parameters=num_feat))
            self.body.append(nn.Conv2d(num_feat, num_out_ch * upscale * upscale, 3, 1, 1))
            self.upsampler = nn.PixelShuffle(upscale)

        def forward(self, x):
            out = x
            for layer in self.body:
                out = layer(out)
            out = self.upsampler(out)
            return out + F.interpolate(x, scale_factor=self.upscale, mode="nearest")

    wpath = os.path.join(os.path.dirname(src), fname)
    if not os.path.exists(wpath):
        download(url, wpath)
    ck = torch.load(wpath, map_location="cpu")
    ck = ck.get("params_ema") or ck.get("params") or ck
    net = SRVGGNetCompact(num_conv=nconv)
    net.load_state_dict(ck, strict=True)
    dev = torch.device("cuda")
    net = net.half().to(dev).eval()

    w, h, fps = info["width"], info["height"], info["fps"] or 25.0
    ow, oh = int(round(w * scale / 2)) * 2, int(round(h * scale / 2)) * 2
    dec = subprocess.Popen(["ffmpeg", "-v", "error", "-i", src, "-an", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                           stdout=subprocess.PIPE)
    enc_cmd = ["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "%dx%d" % (ow, oh),
               "-r", "%g" % fps, "-i", "-"]
    has_audio = info.get("has_audio")
    if has_audio:
        enc_cmd += ["-i", src, "-map", "0:v:0", "-map", "1:a:0?", "-c:a", "aac", "-b:a", "160k"]
    enc_cmd += ["-c:v", "libx264", "-crf", "18", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-movflags", "+faststart", dst]
    enc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE)
    fsize, n, total = w * h * 3, 0, max(int((info["duration"] or 0) * fps), 1)
    try:
        with torch.no_grad():
            while True:
                buf = dec.stdout.read(fsize)
                if len(buf) < fsize:
                    break
                fr = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 3)
                t = torch.from_numpy(fr.copy()).to(dev).permute(2, 0, 1).unsqueeze(0).half() / 255.0
                o = net(t)
                if abs(scale - 4.0) > 1e-6:
                    o = F.interpolate(o.float(), size=(oh, ow), mode="bicubic", align_corners=False)
                o = (o.clamp(0, 1) * 255.0).round().byte().squeeze(0).permute(1, 2, 0).cpu().numpy()
                enc.stdin.write(o.tobytes())
                n += 1
                if progress and n % 50 == 0:
                    progress("رفع الدقة بالذكاء الاصطناعي %d%%" % min(99, n * 100 // total))
    finally:
        try:
            enc.stdin.close()
        except Exception:
            pass
        enc.wait()
        dec.kill()
    if enc.returncode != 0 or n == 0:
        raise RuntimeError("فشل ترميز ناتج رفع الدقة (%d إطاراً)" % n)


async def run_ffmpeg_cwd(args, total, report, cwd):
    return await run_ffmpeg(args, total, report, cwd=cwd)


async def run_ffmpeg(args, total, report, cwd=None):
    """يشغّل ffmpeg ويبلّغ بالنسبة المئوية من -progress."""
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, cwd=cwd)
    last = 0.0
    err_task = asyncio.create_task(proc.stderr.read())
    while True:
        line = await proc.stdout.readline()
        if not line:
            break
        s = line.decode("utf-8", "ignore").strip()
        if s.startswith("out_time_ms=") and total:
            try:
                sec = int(s.split("=", 1)[1]) / 1_000_000
            except ValueError:
                continue
            pct = min(99.0, sec / total * 100)
            if pct - last >= 5:
                last = pct
                await report("ترميز %d%%" % pct)
    await proc.wait()
    err = (await err_task).decode("utf-8", "ignore")
    if proc.returncode != 0:
        raise PlanError("فشل ffmpeg: " + err.strip()[-600:])


async def upscale_stage(out, val, work_dir, say, warnings):
    """رفع الدقة: بالذكاء الاصطناعي على GPU إن أمكن، وإلا بالطريقة الكلاسيكية (lanczos + شحذ) مع تحذير صريح."""
    val = val if isinstance(val, dict) else {"scale": val}
    scale = float(_num(val.get("scale"), 2) or 2)
    scale = min(max(scale, 1.25), 4.0)
    style = str(val.get("style") or "general")
    info = await asyncio.to_thread(probe, out)
    ext = os.path.splitext(out)[1].lstrip(".") or "mp4"
    dst = os.path.join(work_dir, "upscaled." + ext)
    why = None
    if not _gpu_ready():
        why = "لا يوجد GPU على هذا العامل (شغّل عامل GPU)"
    elif (info["duration"] or 0) > ESRGAN_MAX_SECONDS:
        why = "المدة أطول من %d دقيقة" % (ESRGAN_MAX_SECONDS // 60)
    elif info["height"] > ESRGAN_MAX_INPUT_H:
        why = "ارتفاع المصدر %dp أكبر من %dp" % (info["height"], ESRGAN_MAX_INPUT_H)
    if why is None:
        loop = asyncio.get_running_loop()

        def prog(m):
            asyncio.run_coroutine_threadsafe(say(m), loop)
        try:
            await say("رفع الدقة بالذكاء الاصطناعي (تنزيل النموذج...)")
            await asyncio.to_thread(esrgan_upscale, out, dst, scale, style, info, prog)
            os.replace(dst, out)
            warnings.append("رُفعت الدقة بالذكاء الاصطناعي (Real-ESRGAN) ×%g" % scale)
            return out
        except Exception as e:
            why = "فشل الذكاء الاصطناعي: %s" % str(e)[:200]
    warnings.append("لم يُستعمل الذكاء الاصطناعي (%s) — استُعمل التكبير الكلاسيكي" % why)
    await say("رفع الدقة (كلاسيكي)")
    args = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", out,
            "-vf", "scale=trunc(iw*%g/2)*2:trunc(ih*%g/2)*2:flags=lanczos,unsharp=5:5:0.8:3:3:0.4" % (scale, scale),
            "-c:v", "libx264", "-crf", "18", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "copy", dst]
    await run_ffmpeg(args, 0, say)
    os.replace(dst, out)
    return out


async def process(cmd, send, work_dir=WORK_DIR):
    """ينفّذ أمراً واحداً ويرسل التقدّم والنتيجة عبر send(dict)."""
    rid = cmd.get("request_id")
    base = {"channel": "video", "request_id": rid}

    async def say(stage):
        await send({**base, "status": "running", "stage": stage})

    shutil.rmtree(work_dir, ignore_errors=True)
    os.makedirs(work_dir, exist_ok=True)
    try:
        await say("تنزيل المصدر")
        src = await asyncio.to_thread(download, cmd.get("source_url", ""), os.path.join(work_dir, "src_input"))
        info = await asyncio.to_thread(probe, src)
        if not info["has_video"]:
            raise PlanError("المصدر لا يحتوي على مسار فيديو")

        login = cmd.get("streamtape_login") or _secret("STREAMTAPE_LOGIN")
        key = cmd.get("streamtape_key") or _secret("STREAMTAPE_KEY")
        files, warnings = [], []

        if cmd.get("command") == "hls_publish":
            api, token, fid = cmd.get("r2_api", ""), cmd.get("r2_token", ""), str(cmd.get("film_id", "")).strip()
            if not (api and token):
                raise PlanError("الأمر يحتاج r2_api و r2_token (رابط خادم Render ورمزه)")
            if not re.match(r"^[A-Za-z0-9_-]{1,40}$", fid):
                raise PlanError("film_id غير صالح (أحرف وأرقام وشرطات فقط)")
            hls_dir = os.path.join(work_dir, "hls")
            os.makedirs(hls_dir, exist_ok=True)
            args, rungs, anames = build_hls_plan(info, hls_dir, cmd.get("qualities"))
            args[args.index("SRC")] = os.path.abspath(src)
            await say("تقطيع HLS (%s)" % "/".join("%dp" % h for h in rungs))
            await run_ffmpeg_cwd(args, info["duration"], say, hls_dir)
            # ترجمات نصية مستقلة
            subs_dir = os.path.join(hls_dir, "subs")
            os.makedirs(subs_dir, exist_ok=True)
            for name, a, out, kind in build_split_plan(src, info, subs_dir):
                if kind == "subtitle":
                    await run_ffmpeg(a, 0, say)
            up = []
            for root, _d, names in os.walk(hls_dir):
                for nm in names:
                    full = os.path.join(root, nm)
                    rel = os.path.relpath(full, hls_dir).replace(os.sep, "/")
                    up.append(("films/%s/%s" % (fid, ("hls/" + rel) if not rel.startswith("subs/") else rel), full))
            await say("طلب روابط الرفع (%d ملفاً)" % len(up))
            urls, public = await asyncio.to_thread(r2_presign, api, token, [k for k, _ in up])
            loop = asyncio.get_running_loop()
            last_pct = [-10]

            def prog(d, n):
                pct = int(d * 100 / n)
                if pct - last_pct[0] >= 10:
                    last_pct[0] = pct
                    asyncio.run_coroutine_threadsafe(say("رفع R2 %d%%" % pct), loop)

            await asyncio.to_thread(r2_put_all, up, urls, prog)
            master = "%s/films/%s/hls/master.m3u8" % (public, fid) if public else ""
            subs_out = [{"name": os.path.basename(k), "url": "%s/%s" % (public, k) if public else ""}
                        for k, _ in up if k.startswith("films/%s/subs/" % fid)]
            total = sum(os.path.getsize(p) for _, p in up)
            result = {**base, "status": "done", "final_video_url": master, "qualities": rungs, "audio": anames,
                      "subtitles": subs_out, "files_count": len(up), "total_bytes": total, "warnings": [],
                      "timestamp": time.strftime("%Y-%m-%d %H:%M:%S")}
            await send(result)
            return result
        if cmd.get("command") == "split_tracks":
            await say("فصل المسارات")
            out_dir = os.path.join(work_dir, "tracks")
            os.makedirs(out_dir, exist_ok=True)
            for name, args, out, kind in build_split_plan(src, info, out_dir):
                await say("استخراج " + name)
                await run_ffmpeg(args, 0, say)
                files.append({"name": name, "kind": kind, "path": out, "size": os.path.getsize(out)})
        else:
            ops = _ops_map(cmd)
            wm_path = audio_path = audio_info = None
            wm = (ops.get("watermark") or {}).get("value")
            if isinstance(wm, dict) and wm.get("type") in ("image", "video") and wm.get("source"):
                await say("تنزيل العلامة المائية")
                wm_path = await asyncio.to_thread(download, wm["source"], os.path.join(work_dir, "wm_input"))
            if cmd.get("audio_source"):
                await say("تنزيل الصوت الخارجي")
                audio_path = await asyncio.to_thread(download, cmd["audio_source"], os.path.join(work_dir, "audio_input"))
                audio_info = await asyncio.to_thread(probe, audio_path)
            plan = build_plan(cmd, src, info, wm_path, audio_path, audio_info)
            warnings = plan["warnings"]
            out = os.path.join(work_dir, "output." + plan["ext"])
            await say("معالجة الفيديو")
            await run_ffmpeg(plan["args"] + [out], plan["eff_duration"] or info["duration"], say)
            if "esrgan" in ops:
                out = await upscale_stage(out, ops["esrgan"].get("value"), work_dir, say, warnings)
            files.append({"name": "output", "kind": "video", "path": out, "size": os.path.getsize(out)})

        final_url = ""
        if login and key:
            for f in files:
                await say("رفع " + f["name"])
                f["url"] = await asyncio.to_thread(streamtape_upload, f["path"], login, key)
            final_url = files[0].get("url", "") if cmd.get("command") != "split_tracks" else ""
        result = {
            **base,
            "status": "done" if (final_url or (login and key)) else "done_no_upload",
            "final_video_url": final_url,
            "files": [{k: v for k, v in f.items() if k != "path"} | {"local": f["path"]} for f in files],
            "warnings": warnings,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        await send(result)
        return result
    except PlanError as e:
        r = {**base, "status": "error", "error": str(e)}
    except Exception:
        r = {**base, "status": "error", "error": traceback.format_exc()[-1500:]}
    await send(r)
    return r


# ============================ الاتصال بـ Render ============================

command_queue = None
_active_ws = None


# سجلّ المهام في ذاكرة العامل: يبقى ما دام العامل حياً، فيسترجعه التطبيق بأمر «jobs» حتى لو أُغلقت شاشة الهاتف أثناء العمل.
JOBS = {}
MAX_JOBS = 30


def _job_update(p):
    rid = p.get("request_id")
    if not rid:
        return
    j = JOBS.setdefault(rid, {"request_id": rid, "status": "queued", "stage": "في الطابور", "log": [],
                              "created": time.time(), "title": "", "command": "", "target": KIND})
    st = p.get("status")
    if st:
        j["status"] = st
    if st == "running" and p.get("stage"):
        j["stage"] = p["stage"]
        if not j["log"] or j["log"][-1] != p["stage"]:
            j["log"].append(p["stage"])
            del j["log"][:-25]
    if st in ("done", "done_no_upload"):
        j["stage"] = "اكتمل"
        j["files"] = [{k: v for k, v in f.items() if k != "local"} for f in (p.get("files") or [])]
        j["warnings"] = list(p.get("warnings") or [])
        j["final_video_url"] = p.get("final_video_url", "")
    if st == "error":
        j["stage"] = "فشل"
        j["error"] = str(p.get("error", ""))[-600:]
    j["updated"] = time.time()
    while len(JOBS) > MAX_JOBS:
        JOBS.pop(next(iter(JOBS)))


def _jobs_payload():
    return {"channel": "video", "status": "jobs", "kind": KIND, "busy": _busy,
            "queued": command_queue.qsize() if command_queue is not None else 0,
            "jobs": list(JOBS.values())}


async def send_result(payload):
    payload.setdefault("channel", "video")
    _job_update(payload)
    if _active_ws is not None:
        try:
            await _active_ws.send(json.dumps(payload, ensure_ascii=False))
            return
        except Exception as e:
            print("⚠️ تعذّر الإرسال:", e)
    print("⚠️ لا اتصال نشط — النتيجة لم تُرسل:", payload.get("status"))


async def listen_forever():
    import websockets
    global _active_ws
    while True:
        try:
            print("🔌 اتصال بـ", RENDER_WS_URL)
            async with websockets.connect(RENDER_WS_URL, ping_interval=20, ping_timeout=20) as ws:
                _active_ws = ws
                print("✅ متصل (قناة معالجة الفيديو)")
                await send_result({"status": "session_started",
                                   "session_started_at": time.strftime("%Y-%m-%d %H:%M:%S")})
                async for raw in ws:
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    tgt = str(data.get("target", "")).lower()
                    if data.get("command") == "shutdown":
                        # إيقاف من التطبيق: target فارغ/all أو نوع هذا العامل
                        if tgt in ("", "all", KIND):
                            print("🛑 أمر إيقاف — يغلق العامل")
                            await send_result({"status": "shutdown", "kind": KIND})
                            await asyncio.sleep(1)
                            os._exit(0)
                        continue
                    if data.get("command") == "jobs":
                        if tgt and tgt != KIND:
                            continue
                        await send_result(_jobs_payload())  # بلا _touch: الاستعلام لا يطيل عمر العامل
                        continue
                    if data.get("command") in ("process_video", "split_tracks", "hls_publish"):
                        if tgt and tgt != KIND:
                            continue  # الأمر لعامل آخر (cpu/gpu)
                        print("📥 أمر:", data.get("command"), data.get("request_id"))
                        _touch()
                        rid = data.get("request_id")
                        if rid:
                            _job_update({"request_id": rid, "status": "queued"})
                            JOBS[rid]["command"] = str(data.get("command"))
                            JOBS[rid]["title"] = str(data.get("title") or "")[:80]
                            await send_result({"request_id": rid, "status": "accepted", "kind": KIND})
                        await command_queue.put(data)
        except Exception as e:
            print("⚠️ فشل الاتصال (%s: %s) — إعادة المحاولة بعد %ds" % (type(e).__name__, e, RECONNECT_DELAY_SECONDS))
        finally:
            _active_ws = None
        await asyncio.sleep(RECONNECT_DELAY_SECONDS)


_last_activity = time.time()
_busy = False


def _touch():
    global _last_activity
    _last_activity = time.time()


async def idle_watchdog():
    """يغلق العامل (وبالتالي جلسة Kaggle) إذا مرّ وقت طويل بلا أوامر، كي لا تُستهلك الحصة."""
    while True:
        await asyncio.sleep(30)
        limit = IDLE_AFTER_JOB_SECONDS if JOBS else IDLE_EXIT_SECONDS
        if not _busy and (command_queue is None or command_queue.empty()) and time.time() - _last_activity > limit:
            print("💤 خمول %d ثانية — يغلق العامل نفسه" % limit)
            await send_result({"status": "shutdown", "kind": KIND, "reason": "idle"})
            await asyncio.sleep(1)
            os._exit(0)


async def worker_loop():
    global _busy
    while True:
        cmd = await command_queue.get()
        _busy = True
        try:
            await process(cmd, send_result)
        finally:
            _busy = False
            _touch()
        print("🔁 بانتظار أمر جديد...")


async def main():
    global command_queue
    command_queue = asyncio.Queue()
    await asyncio.gather(listen_forever(), worker_loop(), idle_watchdog())


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except RuntimeError:
        # داخل دفتر Jupyter/Kaggle توجد حلقة جاهزة
        import nest_asyncio  # type: ignore
        nest_asyncio.apply()
        asyncio.get_event_loop().run_until_complete(main())
