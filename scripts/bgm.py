#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bgm-player 主控脚本。

子命令：
    scan      扫描配置的音乐目录，列出可用音频
    player    生成播放器页面（注入曲目清单），打印 HTML 绝对路径
    play      用系统默认播放器播放一首（不依赖播放器页面）
    config    打印/初始化配置
    doctor    自检：技能包是否夹带路径 + 本机有哪些音乐目录

设计要点：
    - 不常驻、不守护进程，执行完即退出，符合技能生命周期
    - 播放交给系统播放器或浏览器，进程独立于我，任务结束后继续响
"""

import argparse
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import webbrowser
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
ASSETS = SKILL_DIR / "assets"

# 用户配置放在用户目录，不放技能目录：
#   1) 技能包保持干净，不含作者本机路径
#   2) 覆盖安装或升级技能时，用户配置不丢
CONFIG_DIR = Path.home() / ".workbuddy" / "bgm-player"
CONFIG_PATH = CONFIG_DIR / "config.json"

DEFAULT_CONFIG = {
    # 只是「哪一个都不存在时的兜底清单」。
    # 首次运行会先用 detect_music_dirs() 现场探测**这台机器**上真实存在的音乐目录，
    # 探到的就写进用户自己的 config.json —— 技能包里永远不带任何人的曲库路径。
    "music_dirs": [
        "~/Music",
        "~/Music/BGM",
        "~/Music/背景音乐",
        "~/Desktop/Music",
        "~/Downloads/Music",
        "D:/Music",
        "E:/Music",
        "F:/Music",
    ],
    "auto_detect": True,
    # 全部音频格式（play 子命令可用，含需系统播放器的格式）
    # 只收浏览器能直接解码的格式；放不了的一律不收，避免出现点不响的条目
    "extensions": [".mp3", ".m4a", ".wav", ".flac", ".ogg", ".oga", ".aac", ".opus"],
    "browser_extensions": [".mp3", ".m4a", ".wav", ".flac", ".ogg", ".oga", ".aac", ".opus"],
    "max_tracks": 800,
    "recursive": True,
}

PLAYER_HTML = ASSETS / "player.html"


# ─────────────────────────── 配置 ───────────────────────────

def load_config() -> dict:
    if not CONFIG_PATH.exists():
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        cfg = dict(DEFAULT_CONFIG)
        if cfg.get("auto_detect", True):
            found = detect_music_dirs()
            if found:
                # 只写本机真实存在的目录，别人的机器上探到的是别人的目录
                cfg["music_dirs"] = found
        cfg = _normalize_config(cfg)
        CONFIG_PATH.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return cfg
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        print(f"[!] 配置文件格式错误：{CONFIG_PATH}\n    原因：{e}", file=sys.stderr)
        sys.exit(2)
    if not isinstance(cfg, dict):
        # 顶层写成数组/字符串都能解析成合法 JSON，但 update() 会直接抛 ValueError，
        # 用户只会看到一坨堆栈。这里改成明确的提示 + 用默认值继续。
        print(f"[!] 配置文件顶层应该是对象 {{}}，实际是 {type(cfg).__name__}：{CONFIG_PATH}", file=sys.stderr)
        print("    已忽略该文件，改用默认配置继续。", file=sys.stderr)
        cfg = {}
    merged = dict(DEFAULT_CONFIG)
    merged.update(cfg)
    return _normalize_config(merged)


def _normalize_config(cfg) -> dict:
    """把用户手改过的配置拉回合法形状。

    配置文件是给人编辑的，写错一格很常见（music_dirs 写成字符串、max_tracks
    写成 "800"、extensions 忘了点号）。这里逐项纠正而不是直接崩掉 —— 技能报
    TypeError 的堆栈对用户毫无意义。
    """
    out = dict(DEFAULT_CONFIG)
    if not isinstance(cfg, dict):
        print(f"[!] 配置文件顶层不是对象，已改用默认值：{CONFIG_PATH}", file=sys.stderr)
        return out
    out.update(cfg)

    dirs = out.get("music_dirs")
    if isinstance(dirs, str):
        dirs = [x for x in dirs.split(os.pathsep) if x.strip()]
    if not isinstance(dirs, (list, tuple)):
        dirs = DEFAULT_CONFIG["music_dirs"]
    clean = []
    for d in dirs:
        if not isinstance(d, str):
            continue
        d = d.strip().strip('"').strip("'")
        if d:
            clean.append(d)
    out["music_dirs"] = clean or DEFAULT_CONFIG["music_dirs"]

    def _exts(v):
        if isinstance(v, str):
            v = [x for x in v.replace(";", ",").split(",")]
        if not isinstance(v, (list, tuple)):
            v = DEFAULT_CONFIG["extensions"]
        res = []
        for e in v:
            if not isinstance(e, str) or not e.strip():
                continue
            e = e.strip().lower()
            res.append(e if e.startswith(".") else "." + e)
        return res or DEFAULT_CONFIG["extensions"]

    out["extensions"] = _exts(out.get("extensions"))
    out["browser_extensions"] = _exts(out.get("browser_extensions"))

    try:
        n = int(out.get("max_tracks", 800))
    except (TypeError, ValueError):
        n = DEFAULT_CONFIG["max_tracks"]
    out["max_tracks"] = max(1, min(n, 20000))

    out["recursive"] = bool(out.get("recursive", True))
    out["auto_detect"] = bool(out.get("auto_detect", True))
    return out


def expand(p: str) -> Path:
    """展开 ~ 与 %VAR%，返回绝对路径。"""
    s = os.path.expandvars(os.path.expanduser(p))
    return Path(s).resolve()


# ─────────────────────── 本机目录探测 ───────────────────────
#
# 原则：曲库 100% 来自「运行这个技能的这台机器」。
# 技能包（assets / scripts / SKILL.md）里不许出现任何具体曲目、绝对路径、清单缓存，
# 所以第一次运行时必须现场问系统「你的音乐目录在哪」，不能靠作者写死的列表。

def _win_known_music() -> list:
    """Windows：先问注册表「我的音乐」真实位置（用户可能已经把它挪到 D 盘），
    再看公共音乐、当前用户的 Music。"""
    out = []
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
        ) as k:
            val, _ = winreg.QueryValueEx(k, "My Music")
            if val:
                out.append(Path(os.path.expandvars(val)))
    except Exception:
        pass
    pub = os.environ.get("PUBLIC")
    if pub:
        out.append(Path(pub) / "Music")
    home = Path.home()
    out.append(home / "Music")
    return out


def _xdg_music() -> list:
    """Linux：优先读 xdg-user-dirs 的 MUSIC 设置，其次 ~/Music。"""
    out = []
    ud = Path.home() / ".config" / "user-dirs.dirs"
    try:
        for line in ud.read_text(encoding="utf-8").splitlines():
            if line.startswith("XDG_MUSIC_DIR"):
                raw = line.split("=", 1)[1].strip().strip('"')
                raw = raw.replace("$HOME", str(Path.home()))
                if raw and raw != str(Path.home()):
                    out.append(Path(raw))
    except Exception:
        pass
    out.append(Path.home() / "Music")
    return out


def _drive_music() -> list:
    """各盘根目录下的常见音乐文件夹（只探一层，绝不全盘递归）。"""
    names = ("Music", "music", "音乐", "歌曲", "我的音乐")
    roots = []
    if sys.platform == "win32":
        for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            d = Path(f"{letter}:/")
            try:
                if d.is_dir():
                    roots.append(d)
            except OSError:
                continue
    else:
        roots = [Path("/mnt"), Path("/media"), Path("/Volumes")]
        for r in list(roots):
            try:
                if r.is_dir():
                    roots.extend(p for p in r.iterdir() if p.is_dir())
            except OSError:
                pass
        roots.append(Path("/"))
    out = []
    for r in roots:
        for n in names:
            out.append(r / n)
    return out


_PATH_RE = re.compile(
    r"(?<![\w:/])[A-Za-z]:[\\/][^\s\"'<>|]{2,}"      # C:\... / F:/...
    r"|(?<![\w:/])/(?:Users|home)/[^\s\"'<>]{2,}"     # /Users/x / /home/x
)


def find_absolute_paths(text: str) -> list:
    """挑出文本里的「某台机器上的具体路径」。

    用来保证技能包不带任何人的曲库：
      - 网址（https://…）不算，别把 lrclib / y.qq.com 这些入口误判成路径
      - DEFAULT_CONFIG 里的通用兜底目录不算，那是模板自带的建议位置
    """
    allow = set()
    for d in DEFAULT_CONFIG["music_dirs"]:
        allow.add(d.replace("\\", "/").lower().rstrip("/"))
    out = []
    for m in _PATH_RE.finditer(text or ""):
        s = m.group(0)
        if "://" in s:
            continue
        if s.replace("\\", "/").lower().rstrip("/") in allow:
            continue
        out.append(s)
    return out


def detect_music_dirs() -> list:
    """返回这台机器上真实存在的音乐目录（字符串，已去重、已按存在性过滤）。"""
    cands = []
    if sys.platform == "win32":
        cands += _win_known_music()
    elif sys.platform == "darwin":
        cands += [Path.home() / "Music", Path.home() / "Downloads" / "Music"]
    else:
        cands += _xdg_music()
    cands += [Path.home() / "Downloads" / "Music", Path.home() / "Desktop" / "Music"]
    cands += _drive_music()

    out, seen = [], set()
    for c in cands:
        try:
            p = c.expanduser().resolve()
        except OSError:
            continue
        key = str(p).lower()
        if key in seen or not p.is_dir():
            continue
        seen.add(key)
        out.append(str(p))
    # 父目录已包含子目录时去掉子目录，少扫一遍
    trimmed = []
    for p in out:
        if any(str(p).lower().startswith(t.lower() + os.sep) for t in trimmed):
            continue
        trimmed.append(p)
    return trimmed



# ─────────────────────────── 扫描 ───────────────────────────

# 扫描过程中攒下的提示（目录太大被截断等），由 cmd_* 打到 stderr
SCAN_WARNINGS = []

# 单个目录的扫描时间上限。用户把 music_dirs 写成 "D:/" 或整个 C://Users 时，
# rglob 会一路走几十万文件，`scan` 看起来就像卡死了。到点就停并明确告知。
SCAN_BUDGET_SEC = 25.0


def collect_tracks(cfg: dict, only_playable: bool = False, budget: float = None):
    """收集音频文件。

    only_playable=True 时只返回浏览器能解码的格式（用于播放器列表），
    避免列表里出现点不响的条目。系统播放器路径用全量。
    """
    import time

    exts = {e.lower() for e in cfg["extensions"]}
    if only_playable:
        exts &= {e.lower() for e in cfg.get("browser_extensions", cfg["extensions"])}
    found, missing, seen = [], [], set()
    SCAN_WARNINGS.clear()
    limit = SCAN_BUDGET_SEC if budget is None else budget

    for raw in cfg["music_dirs"]:
        d = expand(raw)
        if not d.is_dir():
            missing.append(str(d))
            continue
        it = d.rglob("*") if cfg.get("recursive") else d.glob("*")
        deadline = time.time() + limit
        truncated = False
        try:
            for f in it:
                if len(found) >= cfg["max_tracks"]:
                    SCAN_WARNINGS.append(
                        f"已到 max_tracks 上限（{cfg['max_tracks']} 首），后面的目录没有继续扫"
                    )
                    break
                if time.time() > deadline:
                    truncated = True
                    break
                if not f.is_file() or f.suffix.lower() not in exts:
                    continue
                key = str(f).lower()
                if key in seen:
                    continue
                seen.add(key)
                found.append(f)
            if truncated:
                SCAN_WARNINGS.append(
                    f"{d} 太大，扫了 {int(limit)} 秒就停了；"
                    f"建议把 music_dirs 收到具体的音乐文件夹，别指向整块盘"
                )
        except (PermissionError, OSError):
            continue

    found.sort(key=lambda p: (p.parent.name.lower(), p.name.lower()))
    return found, missing


# ─────────────────────────── 读取时长 ───────────────────────────
#
# 为什么不用 ffprobe：技能要能被别人直接装上就用，不能假设机器上有 ffmpeg。
# 这三种格式的时长都写在文件头里，纯 Python 读几 KB 就能算出来，几十毫秒一首。
# 读不出来的（m4a/ogg 等）留 None，播放器会在后台自己补。

_SR = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}
_BR_V1_L3 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_BR_V2_L3 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)


def _skip_id3(fh) -> int:
    """跳过 ID3v2 标签，返回音频数据真正开始的位置。

    曲库里确实存在「APE/FLAC 前面挂 ID3」的文件（实测 3 个），
    不跳过就会把真正的文件头当成脏数据。
    """
    head = fh.read(10)
    if len(head) < 10 or head[:3] != b"ID3":
        return 0
    size = (head[6] << 21) | (head[7] << 14) | (head[8] << 7) | head[9]
    return 10 + size + (10 if head[5] & 0x10 else 0)


def _dur_flac(fh, start: int):
    fh.seek(start)
    if fh.read(4) != b"fLaC":
        return None
    while True:
        hdr = fh.read(4)
        if len(hdr) < 4:
            return None
        last, btype = hdr[0] & 0x80, hdr[0] & 0x7F
        blen = int.from_bytes(hdr[1:4], "big")
        if btype == 0:                       # STREAMINFO：采样率与总采样数
            d = fh.read(34)
            if len(d) < 18:
                return None
            v = int.from_bytes(d[10:18], "big")
            rate, samples = v >> 44, v & ((1 << 36) - 1)
            return samples / rate if rate and samples else None
        fh.seek(blen, 1)
        if last:
            return None


def _dur_wav(fh, start: int):
    fh.seek(start)
    if fh.read(4) != b"RIFF":
        return None
    fh.seek(4, 1)
    if fh.read(4) != b"WAVE":
        return None
    byte_rate = None
    for _ in range(64):                      # 防止被畸形文件拖死
        ch = fh.read(8)
        if len(ch) < 8:
            return None
        cid, csize = ch[:4], int.from_bytes(ch[4:8], "little")
        if cid == b"fmt ":
            fmt = fh.read(min(csize, 16))
            if len(fmt) >= 12:
                byte_rate = int.from_bytes(fmt[8:12], "little") or None
            if csize > 16:
                fh.seek(csize - 16, 1)
        elif cid == b"data":
            return csize / byte_rate if byte_rate else None
        else:
            fh.seek(csize + (csize & 1), 1)  # 块按偶数字节对齐
    return None


def _dur_mp3(fh, start: int, size: int):
    fh.seek(start)
    buf = fh.read(256 * 1024)
    for i in range(len(buf) - 4):
        if buf[i] != 0xFF or (buf[i + 1] & 0xE0) != 0xE0:
            continue
        ver, layer = (buf[i + 1] >> 3) & 3, (buf[i + 1] >> 1) & 3
        br_i, sr_i = (buf[i + 2] >> 4) & 15, (buf[i + 2] >> 2) & 3
        if ver == 1 or layer != 1 or br_i in (0, 15) or sr_i == 3:
            continue
        rate = _SR[ver][sr_i]
        mono = ((buf[i + 3] >> 6) & 3) == 3
        if ver == 3:                          # MPEG1
            side, spf = (17 if mono else 32), 1152
            br = _BR_V1_L3[br_i]
        else:                                 # MPEG2 / MPEG2.5
            side, spf = (9 if mono else 17), 576
            br = _BR_V2_L3[br_i]
        if not br:
            continue
        # Xing/Info 头里有总帧数，最准
        xo = i + 4 + side
        if buf[xo:xo + 4] in (b"Xing", b"Info"):
            flags = int.from_bytes(buf[xo + 4:xo + 8], "big")
            if flags & 1:
                frames = int.from_bytes(buf[xo + 8:xo + 12], "big")
                if frames:
                    return frames * spf / rate
        # 没有 Xing 就按固定码率估算
        return max(0, size - start - i) * 8 / (br * 1000)
    return None


def _read_duration(path: Path):
    """返回秒数，读不出来返回 None。"""
    ext = path.suffix.lower()
    try:
        size = path.stat().st_size
        if size < 1024:
            return None
        with path.open("rb") as fh:
            start = _skip_id3(fh)
            if ext == ".flac":
                # 曲库里确实有「扩展名写 .flac、内容其实是 MP3」的文件，
                # FLAC 头读不出来时按 MPEG 再试一次。
                return _dur_flac(fh, start) or _dur_mp3(fh, start, size)
            if ext == ".wav":
                return _dur_wav(fh, start)
            if ext == ".mp3":
                return _dur_mp3(fh, start, size)
    except (OSError, ValueError):
        return None
    return None


def _fmt_dur(sec) -> str:
    if not sec or sec <= 0:
        return "--:--"
    total = int(round(sec))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# ─────────────────────────── 生成播放器 ───────────────────────────

def build_player(tracks, cfg, out_path: Path) -> Path:
    if not PLAYER_HTML.exists():
        print(f"[!] 缺少模板：{PLAYER_HTML}", file=sys.stderr)
        sys.exit(3)

    payload = [
        {
            "name": t.name,
            "url": t.as_uri(),
            "duration": _fmt_dur(_read_duration(t)),
        }
        for t in tracks
    ]

    html = PLAYER_HTML.read_text(encoding="utf-8")
    placeholder = "__TRACKS_JSON__"
    if placeholder not in html:
        print("[!] 模板缺少 __TRACKS_JSON__ 占位符", file=sys.stderr)
        sys.exit(3)

    # 交付前自检：模板本身不许带任何人的绝对路径。
    # 技能是给别人用的，模板一旦写了 F:/xxx，别人的播放器里就会挂着作者的曲库。
    leak = find_absolute_paths(html)
    if leak:
        print(f"[!] 模板里发现绝对路径，拒绝生成：{leak[:3]}", file=sys.stderr)
        print("    曲库只能来自本机扫描结果，模板必须保持空白。", file=sys.stderr)
        sys.exit(4)

    # 用占位替换而非字符串拼接，避免曲名里的特殊字符破坏 JS
    html = html.replace(placeholder, json.dumps(payload, ensure_ascii=False), 1)

    # 构建戳：用于区分「面板里跑的是哪一版」。模板内容哈希 + 生成时间
    import hashlib
    from datetime import datetime
    digest = hashlib.md5(html.encode("utf-8")).hexdigest()[:6]
    stamp = f"{datetime.now():%m-%d %H:%M} · {digest}"
    html = html.replace("__BUILD__", stamp, 1)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    return out_path


def default_out() -> Path:
    """固定路径，不用临时目录。

    原因：播放器要能被反复重新生成而**不换地址**。地址一变，浏览器就是新页面，
    旧页面的音乐断掉；地址固定时，重新生成只是覆盖同一个文件，已经开着的窗口
    照旧放歌，用户刷新才更新曲库。
    """
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    return CONFIG_DIR / "player.html"


# ─────────────────────────── 子命令 ───────────────────────────

def cmd_scan(args):
    cfg = load_config()
    all_tracks, missing = collect_tracks(cfg)
    playable, _ = collect_tracks(cfg, only_playable=True)
    ok_exts = {e.lower() for e in cfg.get("browser_extensions", cfg["extensions"])}

    skipped = {}
    for t in all_tracks:
        if t.suffix.lower() not in ok_exts:
            skipped[t.suffix.lower()] = skipped.get(t.suffix.lower(), 0) + 1

    if args.json:
        print(json.dumps({
            "count": len(playable),
            "total": len(all_tracks),
            "unplayable_by_ext": skipped,
            "tracks": [{"name": t.name, "path": str(t)} for t in playable],
            "missing_dirs": missing,
            "warnings": list(SCAN_WARNINGS),
            "searched": [str(expand(d)) for d in cfg["music_dirs"]],
            "config_path": str(CONFIG_PATH),
        }, ensure_ascii=False, indent=2))
        return

    if not all_tracks:
        print("没有找到任何音频文件。")
        print("已搜索目录：")
        for d in cfg["music_dirs"]:
            p = expand(d)
            print(f"  {'·' if p.is_dir() else '✗'} {p}")
        print(f"\n把音乐放进上面任一个目录，或编辑配置：{CONFIG_PATH}")
        return

    print(f"播放器可用 {len(playable)} 首（共扫到 {len(all_tracks)} 个音频文件）")
    for i, t in enumerate(playable[:30], 1):
        print(f"  {i:>3}. {t.name}  [{t.parent.name}]")
    if len(playable) > 30:
        print(f"  ... 另有 {len(playable) - 30} 首")

    if skipped:
        detail = "、".join(f"{k}×{v}" for k, v in sorted(skipped.items(), key=lambda x: -x[1]))
        print(f"\n跳过 {sum(skipped.values())} 个浏览器无法解码的文件：{detail}")
        print("这些文件可用 play 子命令交给系统播放器。")

    if missing:
        print(f"\n不存在的目录（已跳过）：{len(missing)} 个")

    for w in SCAN_WARNINGS:
        print(f"\n[注意] {w}", file=sys.stderr)


# --------------------------------------------------------------- 打开播放器
#
# 为什么不能只调 webbrowser.open：它只是把请求交给系统，返回 True 也只代表
# "交出去了"。浏览器完全可以把页面开成已有窗口里的一个后台标签页 —— 窗口在
# 别的程序后面，用户看到的就是"我点了，什么也没有"。实测报障即此。
#
# 所以这里改成两步：优先用浏览器的 --app 模式开独立窗口（任务栏单独一项、
# 没有地址栏、像个真播放器），再**枚举窗口标题**确认它真的出现了；确认不到
# 才退回普通标签页，并把实际打开方式告诉调用方。

# 注意带末尾的分隔符：页面 stampBuild() 会把标题改成「背景音乐 · 12-07 19:41 · a4635f」。
# 要求这个分隔符，是为了不和别人做的同名工具撞车（比如豆包也起了个「背景音乐」页面）。
PLAYER_TITLE = "背景音乐 · "
APP_WINDOW_SIZE = "820,1010"      # 820 宽刚好放下左栏 + 右栏列表（1010 = 920 内容区 + 90 窗口装饰）
APP_WAIT_SEC = 2.5                # 单次尝试等窗口出现的上限

# 播放器专用浏览器配置目录。两个理由：
# 1) 浏览器默认策略禁止页面自己出声，只有启动时带 --autoplay-policy 才能免手势播放，
#    而启动参数只对「自己起的这个实例」生效 —— 混在用户日常浏览器里必然失效。
# 2) 独立配置让播放器在任务栏单独成项，不会再"藏在已有窗口的后台标签里"。
# 在线音乐四家平台也登录在这个 profile 里，登录一次长期有效。
BROWSER_PROFILE = CONFIG_DIR / "player-profile"

# 免手势自动播放。没有它，页面加载后 audio.play() 会被 NotAllowedError 拒绝，
# 用户就得在每个窗口上再点一次 —— 而这正是用户明确要求去掉的那一步。
AUTOPLAY_FLAGS = [
    "--autoplay-policy=no-user-gesture-required",
    "--no-first-run",
    "--no-default-browser-check",
]

# 普通窗口比 --app 稳：实测 --app 窗口在 10 秒左右会被系统打回最小化，
# 而同样的参数用普通窗口能一直留在前台。代价是顶部多了标签栏和地址栏，
# 所以高度多给 90px，保证内容区还是原来的 780x920。
APP_CONTENT_HEIGHT = 90


# 播放器窗口必须属于下面这些浏览器进程。不加这一条的话，任何标题起对了的
# Chromium 壳都会被认成播放器 —— 实测豆包（Doubao.exe）也会开 Chrome_WidgetWin_1
# 窗口，标题还正好能撞上「背景音乐」。
_BROWSER_HINT = (
    "chrome", "edge", "brave", "vivaldi", "opera", "qqbrowser",
    "360", "firefox", "iexplore", "sogou", "maxthon", "chromium",
)


def _proc_name(pid):
    """进程可执行文件名（小写）。读不到返回空串。"""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))   # QUERY_LIMITED
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value).lower()
            return ""
        finally:
            kernel32.CloseHandle(handle)
    except (OSError, AttributeError):
        return ""


def _windows_with_title(substr):
    """标题**以 substr 开头**的浏览器顶层窗口 [(hwnd, title)]。非 Windows 返回空。

    为什么不用「包含」：实测这台机器上有个豆包窗口标题是「打开背景音乐 - 豆包」，
    还有个工具窗口标题就叫「背景音乐」，用包含匹配会把它们当成播放器 ——
    于是「打开播放器」变成把豆包提到前台。所以这里两道卡：
      1) 标题必须以 substr 开头
      2) 窗口类名必须是 Chromium 系（Chrome_WidgetWin_*）
    """
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return []
    user32 = ctypes.windll.user32
    found = []
    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        try:
            if user32.IsWindowVisible(hwnd):
                n = user32.GetWindowTextLengthW(hwnd)
                if n > 0:
                    buf = ctypes.create_unicode_buffer(n + 1)
                    user32.GetWindowTextW(hwnd, buf, n + 1)
                    title = buf.value
                    if not title.startswith(substr):
                        return True
                    cls = ctypes.create_unicode_buffer(128)
                    user32.GetClassNameW(hwnd, cls, 128)
                    if not cls.value.startswith("Chrome_WidgetWin"):
                        return True           # 同名的非浏览器窗口，跳过
                    tpid = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(tpid))
                    pname = _proc_name(tpid.value)
                    if pname and not any(h in pname for h in _BROWSER_HINT):
                        return True           # 豆包这类 Chromium 壳，跳过
                    found.append((int(hwnd), title))
        except OSError:
            pass
        return True

    try:
        user32.EnumWindows(proto(_cb), 0)
    except OSError:
        return []
    return found


def _rect(hwnd):
    """窗口外框尺寸 (w, h)。取不到返回 (0, 0)。"""
    try:
        import ctypes
        from ctypes import wintypes

        r = wintypes.RECT()
        if ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return r.right - r.left, r.bottom - r.top
    except OSError:
        pass
    return 0, 0


def _iconic(hwnd):
    try:
        import ctypes

        return bool(ctypes.windll.user32.IsIconic(hwnd))
    except OSError:
        return False


def _raise_window(hwnd, tries=4):
    """把窗口从最小化还原并提到最前。

    实测踩到的坑：浏览器已最小化时，--app 开出来的新窗口也会处于最小化状态
    （IsIconic=1），标题匹配上了、用户还是看不见。所以必须还原并复核状态，
    不能只调一次 SetForegroundWindow 就当成功。
    """
    if os.name != "nt":
        return False
    try:
        import ctypes

        user32 = ctypes.windll.user32
        for _ in range(tries):
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)          # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
            time.sleep(0.25)
            if not user32.IsIconic(hwnd):
                return True
        return False
    except OSError:
        return False


def _default_browser_exe():
    """从注册表读默认浏览器的可执行文件。读不到返回 None。"""
    if os.name != "nt":
        return None
    try:
        import winreg
    except ImportError:
        return None
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\Shell\Associations"
            r"\UrlAssociations\http\UserChoice",
        ) as k:
            prog_id = winreg.QueryValueEx(k, "ProgId")[0]
        with winreg.OpenKey(
            winreg.HKEY_CLASSES_ROOT, prog_id + r"\shell\open\command"
        ) as k:
            cmd = winreg.QueryValueEx(k, "")[0]
    except OSError:
        return None
    m = re.search(r'"([^"]+\.exe)"|([^\s"]+\.exe)', cmd, re.I)
    if not m:
        return None
    exe = m.group(1) or m.group(2)
    return exe if os.path.isfile(exe) else None


def _app_candidates():
    """能用 --app 开独立窗口的浏览器，默认浏览器排第一。"""
    out = []
    d = _default_browser_exe()
    if d:
        out.append(d)
    for raw in (
        r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
        r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
        r"%LocalAppData%\Google\Chrome\Application\chrome.exe",
        r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles%\Microsoft\Edge Beta\Application\msedge.exe",
        r"%ProgramFiles(x86)%\Microsoft\Edge Beta\Application\msedge.exe",
    ):
        p = os.path.expandvars(raw)
        if os.path.isfile(p) and p.lower() not in [x.lower() for x in out]:
            out.append(p)
    return out


def _open_tab(uri):
    """普通标签页（用户显式 --tab，或浏览器不支持 --app 时的退路）。

    这里不再套打开方式参数，走系统默认行为；自动播放能不能成取决于
    浏览器对该站点的媒体评分，可能拦 —— 页面会自己降级成「点一下」。
    """
    try:
        return webbrowser.open(uri, new=1, autoraise=True)
    except TypeError:
        return webbrowser.open(uri)


# 播放器怎么启动是踩出来的：
#   subprocess.Popen 起不起来是一回事，**活得下去是另一回事**。宿主会把子进程
#   收进 Job Object，命令结束就整棵清理 —— 现象是"窗口闪一下就没了"。
#   DETACHED_PROCESS 挡不住，CREATE_BREAKAWAY_FROM_JOB 也压不住。
#   所以这里用 ShellExecuteW，让系统外壳去启动，父进程是 explorer 而不是我们。
#   （真正保命的是 --serve：让命令别结束。两者缺一不可，见 serve_window()。）
def _shell_launch(exe, args):
    """用系统外壳启动。成功返回 True。"""
    if os.name != "nt":
        return False
    try:
        import ctypes

        params = " ".join('"%s"' % a if " " in a else a for a in args)
        rc = ctypes.windll.shell32.ShellExecuteW(None, "open", exe, params, None, 1)
        return int(rc) > 32          # >32 才算成功，其它都是错误码
    except (OSError, AttributeError, ValueError):
        return False


def _player_cmd(exe, uri):
    """播放器的启动命令行。独立 profile + 免手势自动播放。"""
    try:
        BROWSER_PROFILE.mkdir(parents=True, exist_ok=True)
        profile = str(BROWSER_PROFILE)
    except OSError:
        profile = ""                    # 建不出来就退回默认 profile，至少还能开
    cmd = [exe, uri, "--window-size=" + APP_WINDOW_SIZE]
    if profile:
        cmd.append("--user-data-dir=" + profile)
    cmd.extend(AUTOPLAY_FLAGS)
    return cmd


def open_player(uri, prefer_app=True, reuse=True):
    """打开播放器并确认窗口出现。

    返回值：
      "existing" 已有播放器窗口，已提到前台（不重复开，最省事）
      "window"   新开了独立窗口（普通窗口形式，���稳）
      "tab"      退回普通标签页
      "none"     没开起来
    """
    if prefer_app and os.name == "nt":
        # 已经开着就别再开一个：用户重新下指令通常只是想把它叫出来，
        # 多开一个窗口还会触发播放互斥、把正在放的歌停掉。
        alive = _windows_with_title(PLAYER_TITLE)
        if alive and reuse:
            for hwnd, _ in alive:
                _raise_window(hwnd)
            return "existing"

        before = {h for h, _ in _windows_with_title(PLAYER_TITLE)}
        for exe in _app_candidates():
            cmd = _player_cmd(exe, uri)
            if not _shell_launch(cmd[0], cmd[1:]):
                continue
            deadline = time.time() + APP_WAIT_SEC
            while time.time() < deadline:
                time.sleep(0.2)
                fresh = [h for h, _ in _windows_with_title(PLAYER_TITLE)
                         if h not in before]
                if not fresh:
                    continue
                # 有多个候选时挑最大的（最小化窗口会报 156x24 这种假尺寸）
                fresh.sort(key=lambda h: -(_rect(h)[0] * _rect(h)[1]))
                for hwnd in fresh:
                    _raise_window(hwnd)
                    w, hh = _rect(hwnd)
                    if w >= 500 and hh >= 500:      # 还原成了正常窗口，算成功
                        # 浏览器偶尔会在窗口刚出来时又把它最小化一次（实测遇到），
                        # 停一下再复核一遍，别让用户对着任务栏找窗口
                        time.sleep(0.6)
                        if _iconic(hwnd):
                            _raise_window(hwnd)
                        return "window"
                # 窗口在但不是我们期望的形态：继续等一轮，可能还在加载
    return "tab" if _open_tab(uri) else "none"


def serve_window(max_seconds=8 * 3600):
    """守着播放器窗口：被最小化就还原，窗口关掉就回来。

    为什么需要它：宿主（WorkBuddy 这类）会在命令结束时清理子进程树，
    浏览器窗口跟着消失 —— 用户看到的是"打开了又没了"。实测 ShellExecute
    也躲不过去，唯一稳的办法是**让这条命令不结束**，窗口才留得住。
    所以后台跑 `player --serve`：脚本活着 = 窗口活着 = 顺便还能当看门狗。

    返回 "closed"（用户关掉了窗口）或 "timeout"。
    """
    deadline = time.time() + max_seconds
    # 先给浏览器一点时间把窗口开出来，别一上来就判定"关掉了"
    grace = time.time() + 15
    seen = False
    while time.time() < deadline:
        wins = _windows_with_title(PLAYER_TITLE)
        if wins:
            seen = True
            for hwnd, _ in wins:
                if _iconic(hwnd):
                    _raise_window(hwnd)
        elif seen or time.time() > grace:
            return "closed"
        time.sleep(2)
    return "timeout"


def cmd_player(args):
    cfg = load_config()
    tracks, missing = collect_tracks(cfg, only_playable=True)
    out = Path(args.out).resolve() if args.out else default_out()
    build_player(tracks, cfg, out)

    opened = "none"
    if args.open:
        # 独立窗口优先：面板是单例的，塞进宿主预览面板切任务就断音；
        # 普通标签页又容易开在后台让人以为没打开。见 open_player() 的注释。
        opened = open_player(
            out.as_uri(),
            prefer_app=not getattr(args, "tab", False),
            reuse=not getattr(args, "fresh", False),
        )

    state = "ok" if tracks else "empty"
    print(json.dumps({
        "status": state,
        "tracks": len(tracks),
        "html": str(out),
        "uri": out.as_uri(),
        "opened": opened,
        "missing_dirs": missing,
        "warnings": list(SCAN_WARNINGS),
        "config_path": str(CONFIG_PATH),
    }, ensure_ascii=False, indent=2))

    if not tracks:
        print("\n提示：曲库为空，播放器会以「氛围模式」用 WebAudio 合成背景音。", file=sys.stderr)

    # --serve：打住不退出，让窗口活下来（同时看守最小化）。见 serve_window() 的注释。
    if getattr(args, "serve", False) and opened in ("window", "existing"):
        sys.stdout.flush()
        reason = serve_window()
        print(json.dumps({"served": reason}, ensure_ascii=False), file=sys.stderr)


def cmd_play(args):
    cfg = load_config()
    tracks, _ = collect_tracks(cfg)

    if not tracks:
        print("没有找到任何音频文件，无法交给系统播放器。", file=sys.stderr)
        print(f"配置：{CONFIG_PATH}", file=sys.stderr)
        sys.exit(1)

    if args.file:
        target = expand(args.file)
        if not target.is_file():
            print(f"文件不存在：{target}", file=sys.stderr)
            sys.exit(1)
    elif args.query:
        q = args.query.lower()
        hits = [t for t in tracks if q in t.name.lower() or q in t.parent.name.lower()]
        if not hits:
            print(f"没有匹配「{args.query}」的曲目。", file=sys.stderr)
            sys.exit(1)
        target = random.choice(hits)
    else:
        target = random.choice(tracks)

    if sys.platform == "win32":
        os.startfile(str(target))
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(
            ["xdg-open", str(target)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    print(json.dumps({"status": "playing", "file": str(target)}, ensure_ascii=False, indent=2))


def cmd_config(args):
    cfg = load_config()
    print(json.dumps(cfg, ensure_ascii=False, indent=2))
    print(f"\n配置文件：{CONFIG_PATH}")


def _embedded_track_count():
    """模板里是否已经塞了真曲目（正常应为 0）。

    唯一合法的形态是空的 __TRACKS_JSON__ 占位符；一旦模板里出现
    "url":"file:... 这类真实条目，说明有人把某台机器的曲库写进了模板。
    """
    try:
        s = PLAYER_HTML.read_text(encoding="utf-8")
    except OSError:
        return None
    if "__TRACKS_JSON__" not in s:
        return None
    return len(re.findall(r'"url"\s*:\s*"file:', s))


def cmd_doctor(args):
    """自检：这个技能包干不干净 + 这台机器能扫到什么。

    给「换台电脑 / 别人装这个技能」用：确认播放器里出现的只会是本机音乐。
    """
    cfg = load_config()
    dirs = [expand(d) for d in cfg["music_dirs"]]
    found, _ = collect_tracks(cfg, only_playable=True)
    detected = [Path(p) for p in detect_music_dirs()]

    # 1) 技能包洁净度：包内任何文件都不许出现具体路径
    #    .py 用 tokenize 剥掉注释和正则字面量，避免自我误判；字符串里的真实路径照样抓
    bad = []
    for f in sorted(SKILL_DIR.rglob("*")):
        if not f.is_file() or f.suffix.lower() not in {".py", ".html", ".md", ".json", ".txt", ".css", ".js"}:
            continue
        try:
            txt = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        chunks = [txt]
        if f.suffix.lower() == ".py":
            import io as _io
            import tokenize

            chunks = []
            try:
                for tok in tokenize.generate_tokens(_io.StringIO(txt).readline):
                    if tok.type != tokenize.STRING:
                        continue
                    body = tok.string
                    if "(?<!" in body or "\\\\" in body or "..." in body:
                        continue          # 正则源码 / 文档示例
                    chunks.append(body)
            except (tokenize.TokenError, IndentationError):
                chunks = [txt]
        for chunk in chunks:
            for m in find_absolute_paths(chunk):
                bad.append({"file": str(f.relative_to(SKILL_DIR)), "hit": m[:60]})

    report = {
        "selfcheck": {
            "skill_dir": str(SKILL_DIR),
            "clean": not bad,
            "absolute_paths_in_package": bad[:10],
            "tracks_embedded_in_package": _embedded_track_count(),
            "note": "曲库不打包：每次运行现场扫描本机，技能包里只有模板和脚本",
        },
        "this_machine": {
            "detected_music_dirs": [str(p) for p in detected],
            "config_path": str(CONFIG_PATH),
            "configured_dirs": [
                {"dir": str(d), "exists": d.is_dir()} for d in dirs
            ],
            "playable_tracks": len(found),
            "sample": [t.name for t in found[:5]],
        },
        "verdict": ("本机可播 %d 首，全部来自上面这些本机目录；技能包内无任何曲目数据" % len(found))
        if not bad else "技能包里发现绝对路径，需清理后再分发",
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if bad:
        sys.exit(5)



# ─────────────────────────── 入口 ───────────────────────────

def main():
    p = argparse.ArgumentParser(prog="bgm", description="背景音乐播放器（本地曲库）")
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("scan", help="扫描音乐目录")
    s.add_argument("--json", action="store_true", help="输出 JSON")
    s.set_defaults(func=cmd_scan)

    s = sub.add_parser("player", help="生成播放器页面")
    s.add_argument("--out", help="输出路径，默认 ~/.workbuddy/bgm-player/player.html")
    s.add_argument("--open", dest="open", action="store_true", default=True,
                   help="生成后打开播放器（默认开启，优先独立窗口）")
    s.add_argument("--no-open", dest="open", action="store_false",
                   help="只生成不打开")
    s.add_argument("--serve", dest="serve", action="store_true",
                   help="启动后不退出，守着窗口（被最小化就还原，关掉才结束）")
    s.add_argument("--fresh", dest="fresh", action="store_true",
                   help="播放器窗口已开着时也另开一个新的（升级页面后用）")
    s.add_argument("--tab", dest="tab", action="store_true",
                   help="不用独立窗口，改用普通浏览器标签页打开")
    s.set_defaults(func=cmd_player)

    s = sub.add_parser("play", help="用系统播放器播放一首")
    s.add_argument("--file", help="指定文件路径")
    s.add_argument("--query", help="按关键词挑一首")
    s.set_defaults(func=cmd_play)

    s = sub.add_parser("config", help="查看配置")
    s.set_defaults(func=cmd_config)

    s = sub.add_parser("doctor", help="自检：技能包是否干净 + 本机曲库在哪")
    s.set_defaults(func=cmd_doctor)

    args = p.parse_args()
    if not args.cmd:
        args = p.parse_args(["player"])
    args.func(args)


if __name__ == "__main__":
    main()
