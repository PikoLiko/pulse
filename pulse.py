from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import http.server
import importlib.metadata
import json
import os
import re
import shutil
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import zipfile
import zlib

HAS_NODE = shutil.which("node") is not None
IS_TERMUX = os.path.exists("/data/data/com.termux")
IS_IOS = (not IS_TERMUX) and (sys.platform == "ios" or os.path.exists("/private/var/mobile"))
REQUIRED_PACKAGES = ["yt-dlp", "mutagen", "requests"] + (["yt-dlp-ejs"] if HAS_NODE else [])

STATE_DIR = os.path.expanduser("~/Documents/.pulse_engine" if IS_IOS else "~/.config/pulse_engine")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
UPDATE_INTERVAL_SECONDS = 7 * 24 * 60 * 60

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
SKY_LIGHT = "\033[38;2;125;211;252m"
SKY_MAIN = "\033[38;2;56;189;248m"
SKY_DEEP = "\033[38;2;14;165;233m"
WHITE = "\033[38;2;248;250;252m"
GRAY = "\033[38;2;148;163;184m"
DARK_GRAY = "\033[38;2;51;65;85m"
GREEN = "\033[38;2;52;211;153m"
YELLOW = "\033[38;2;250;204;21m"
RED = "\033[38;2;248;113;113m"

SPINNER_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
REJECT_KEYWORDS = [
    "live", "remix", "cover", "sped up", "speed up",
    "slowed", "reverb", "karaoke", "instrumental",
    "acoustic", "nightcore", "8d", "mashup", "reaction",
    "gameplay", "roblox", "1 hour", "10 hours",
]
PRINT_LOCK = threading.Lock()


def clear_screen():
    sys.stdout.write("\033[H\033[2J\033[3J")
    sys.stdout.flush()


def rgb(r, g, b):
    return f"\033[38;2;{int(r)};{int(g)};{int(b)}m"


def gradient_color(pct):
    p = max(0.0, min(100.0, pct)) / 100.0
    if p < 0.5:
        t = p * 2.0
        r, g, b = 56 + (14 - 56) * t, 189 + (116 - 189) * t, 248 + (233 - 248) * t
    else:
        t = (p - 0.5) * 2.0
        r, g, b = 14 + (248 - 14) * t, 116 + (250 - 116) * t, 233 + (252 - 233) * t
    return rgb(r, g, b)


def format_eta(seconds):
    if seconds is None or seconds < 0:
        return "--:--"
    m, sec = divmod(int(seconds), 60)
    return f"{m}:{sec:02d}"


def trunc(text, max_len=28):
    text = str(text or "")
    return text if len(text) <= max_len else text[: max_len - 1] + "…"


def draw_progress_line(frame_idx, pct, label, eta_sec=None, extra=""):
    spin = SPINNER_FRAMES[frame_idx % len(SPINNER_FRAMES)]
    width = 16
    filled = int(round((max(0.0, min(100.0, pct)) / 100.0) * width))
    bar_str = "".join(
        f"{gradient_color((i / max(1, width - 1)) * max(pct, 10.0))}━{RESET}" if i < filled else f"{DARK_GRAY}━{RESET}"
        for i in range(width)
    )
    pct_col = gradient_color(pct)
    eta_txt = format_eta(eta_sec) if eta_sec is not None else ""
    with PRINT_LOCK:
        sys.stdout.write(f"\r  {SKY_MAIN}{spin}{RESET} {bar_str} {pct_col}{pct:3.0f}%{RESET} {GRAY}{label} {eta_txt}{extra}{RESET}\033[K")
        sys.stdout.flush()


class LiveSpinner:
    def __init__(self, text):
        self.text = text
        self._stop = threading.Event()
        self._thread = None

    def __enter__(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def _run(self):
        idx = 0
        while not self._stop.is_set():
            spin = SPINNER_FRAMES[idx % len(SPINNER_FRAMES)]
            with PRINT_LOCK:
                sys.stdout.write(f"\r  {SKY_MAIN}{spin}{RESET} {GRAY}{self.text}{RESET}\033[K")
                sys.stdout.flush()
            idx += 1
            time.sleep(0.1)

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=0.5)
        with PRINT_LOCK:
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()


def load_state():
    try:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}


def save_state(state):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception:
        pass


def ensure_packages():
    missing = []
    for pkg in REQUIRED_PACKAGES:
        try:
            importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            missing.append(pkg)
    if not missing:
        return False
    try:
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", *missing], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        st = load_state()
        st["last_ytdlp_update"] = time.time()
        save_state(st)
        return True
    except subprocess.CalledProcessError as e:
        print(f"{RED}Failed to install packages: {e.stderr.strip() if e.stderr else e}{RESET}")
        sys.exit(1)


def background_update_ytdlp():
    state = load_state()
    if time.time() - state.get("last_ytdlp_update", 0) < UPDATE_INTERVAL_SECONDS:
        return

    def _run():
        try:
            pkgs = ["yt-dlp", "yt-dlp-ejs"] if HAS_NODE else ["yt-dlp"]
            subprocess.run([sys.executable, "-m", "pip", "install", "--upgrade", "--quiet", "--disable-pip-version-check", *pkgs], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            st = load_state()
            st["last_ytdlp_update"] = time.time()
            save_state(st)
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()


def get_storage_dirs():
    if IS_TERMUX:
        shared = os.path.expanduser("~/storage/shared")
        if not os.path.isdir(shared):
            shared = "/sdcard" if os.path.isdir("/sdcard") else os.path.expanduser("~")
        base_dir = os.path.join(shared, "Music Engine")
    elif IS_IOS:
        base_dir = os.path.expanduser("~/Documents/Music Engine")
    else:
        base_dir = os.path.join(os.path.expanduser("~/Music"), "Music Engine")

    music_dir = os.path.join(base_dir, "Music")
    videos_dir = os.path.join(base_dir, "Videos")
    try:
        os.makedirs(music_dir, exist_ok=True)
        os.makedirs(videos_dir, exist_ok=True)
    except PermissionError:
        msg = "Run: termux-setup-storage" if IS_TERMUX else "Permission denied for Music Engine folder"
        print(f"{RED}{msg}{RESET}")
        sys.exit(1)
    return base_dir, music_dir, videos_dir


def ydl_base_opts():
    opts = {"quiet": True, "no_warnings": True, "logger": SilentLogger()}
    if HAS_NODE:
        opts["js_runtimes"] = {"node": {}}
    else:
        opts["extractor_args"] = {"youtube": {"player_client": ["ios", "android", "web"]}}
    return opts


def open_folder(path):
    try:
        if sys.platform.startswith("win"):
            os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif IS_TERMUX:
            rel = "Music%20Engine"
            if "/Music/" in path:
                sub = path.split("/Music/", 1)[1].replace(" ", "%20").replace("/", "%2F")
                rel = f"Music%20Engine%2FMusic%2F{sub}"
            elif path.endswith("/Music"):
                rel = "Music%20Engine%2FMusic"
            elif path.endswith("/Videos"):
                rel = "Music%20Engine%2FVideos"
            uri = f"content://com.android.externalstorage.documents/document/primary%3A{rel}"
            subprocess.Popen(["am", "start", "-a", "android.intent.action.VIEW", "-d", uri], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif IS_IOS:
            print(f"  {GRAY}Open Files app > On My iPhone > a-Shell > Music Engine{RESET}")
            time.sleep(1.5)
        else:
            subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False


def log_error(base_dir, context, err_obj):
    try:
        with open(os.path.join(base_dir, "pulse.log"), "a", encoding="utf-8") as f:
            ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            f.write(f"\n[{ts}] {context}: {err_obj}\n{traceback.format_exc()}")
    except Exception:
        pass


def test_soxr_once():
    state = load_state()
    if "soxr_supported" in state:
        return bool(state["soxr_supported"])
    supported = False
    try:
        res = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "4", "-af", "aresample=resampler=soxr", "-ar", "44100", "-f", "null", "-"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        supported = res.returncode == 0
    except Exception:
        supported = False
    state["soxr_supported"] = supported
    save_state(state)
    return supported


def looks_like_shell_command(text):
    low = text.lower().strip()
    prefixes = ("mkdir ", "pkg ", "pip ", "python ", "cat ", "cd ", "ls ", "chmod ", "printf ", "rm ", "cp ", "mv ")
    return low.startswith(prefixes) or "&&" in text or "~/" in text or "> /" in text


def draw_home_header():
    state = load_state()
    songs = int(state.get("downloaded_songs", 0))
    playlists = int(state.get("downloaded_playlists", 0))
    clear_screen()
    logo = [
        (SKY_LIGHT, "  █████  ██  ██ ██     █████ █████"),
        (SKY_MAIN,  "  ██  ██ ██  ██ ██     ██    ██   "),
        (SKY_DEEP,  "  █████  ██  ██ ██     █████ ████ "),
        (SKY_MAIN,  "  ██     ██  ██ ██        ██ ██   "),
        (WHITE,     "  ██      ████  ██████ █████ █████"),
    ]
    print()
    for col, line in logo:
        print(f"{BOLD}{col}{line}{RESET}")
    print(f"{DIM}{GRAY}  music · videos · playlists · lyrics  v6.0{RESET}")
    stats = f" Skëlt │ ♪ {songs} songs │ ≣ {playlists} lists"
    pad = max(0, 34 - len(stats))
    print(f"{SKY_DEEP}  ╭──────────────────────────────────╮{RESET}")
    print(f"{SKY_DEEP}  │{RESET}{WHITE}{stats}{' ' * pad}{SKY_DEEP}│{RESET}")
    print(f"{SKY_DEEP}  ╰──────────────────────────────────╯{RESET}\n")


def draw_compact_header():
    clear_screen()
    print(f"\n  {SKY_MAIN}♪{RESET} {BOLD}{WHITE}PULSE{RESET} {GRAY}v6.0{RESET}")
    print(f"  {DARK_GRAY}──────────────────────────────────{RESET}\n")


def create_pulse_icon(icon_path):
    w, h = 128, 128
    rows = []
    bars = [(34, 46, 52, 76), (50, 62, 36, 92), (66, 78, 24, 104), (82, 94, 40, 88)]
    for y in range(h):
        row = bytearray([0])
        for x in range(w):
            in_bar = any(x0 <= x <= x1 and y0 <= y <= y1 for (x0, x1, y0, y1) in bars)
            row.extend((56, 189, 248, 255) if in_bar else (15, 23, 42, 255))
        rows.append(bytes(row))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    idat = zlib.compress(b"".join(rows), 9)
    with open(icon_path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b""))


def run_setup():
    draw_compact_header()
    if not IS_TERMUX:
        print(f"  {SKY_MAIN}iPhone / Desktop Mode{RESET}\n")
        print(f"  {GRAY}Files save directly to Music Engine/Music & Videos.{RESET}")
        if IS_IOS:
            print(f"  {GRAY}Tip: In Apple Shortcuts, use 'Run Script' in a-Shell!{RESET}")
        input(f"\n{GRAY}  Press Enter to continue...{RESET}")
        return

    print(f"  {WHITE}Android Integration Setup{RESET}\n")
    bin_dir, sc_dir = os.path.expanduser("~/bin"), os.path.expanduser("~/.shortcuts")
    icon_dir, termux_dir = os.path.join(sc_dir, "icons"), os.path.expanduser("~/.termux")
    os.makedirs(bin_dir, exist_ok=True)
    os.makedirs(icon_dir, exist_ok=True)
    os.makedirs(termux_dir, exist_ok=True)

    opener = os.path.join(bin_dir, "termux-url-opener")
    with open(opener, "w", encoding="utf-8") as f:
        f.write('#!/data/data/com.termux/files/usr/bin/bash\npython ~/music.py "$1"\n')
    os.chmod(opener, 0o755)
    print(f"  {GREEN}✓{RESET} {WHITE}Share link opener:{RESET} {GRAY}~/bin/termux-url-opener{RESET}")

    shortcut = os.path.join(sc_dir, "PULSE")
    with open(shortcut, "w", encoding="utf-8") as f:
        f.write("#!/data/data/com.termux/files/usr/bin/bash\npython ~/music.py\n")
    os.chmod(shortcut, 0o755)
    create_pulse_icon(os.path.join(icon_dir, "PULSE.png"))
    print(f"  {GREEN}✓{RESET} {WHITE}Widget + Icon:{RESET} {GRAY}~/.shortcuts/PULSE{RESET}")

    props = os.path.join(termux_dir, "termux.properties")
    try:
        existing = open(props, "r", encoding="utf-8").read() if os.path.exists(props) else ""
        if "allow-external-apps" not in existing:
            with open(props, "a", encoding="utf-8") as f:
                f.write("\nallow-external-apps = true\n")
            subprocess.run(["termux-reload-settings"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    print(f"\n  {SKY_MAIN}Ready!{RESET} {GRAY}Share links from YouTube/Spotify directly to Termux.{RESET}")
    input(f"\n{GRAY}  Press Enter to continue...{RESET}")


def run_report(base_dir):
    draw_compact_header()
    out_zip = os.path.join(base_dir, "pulse_report.zip")
    info_lines = [f"Time: {datetime.datetime.now().isoformat()}", f"Python: {sys.version}", f"Platform: {sys.platform} | Termux={IS_TERMUX} | iOS={IS_IOS}"]
    for cmd in (["ffmpeg", "-version"], ["yt-dlp", "--version"], ["node", "-v"]):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            info_lines.append(f"{cmd[0]}: {r.stdout.splitlines()[0] if r.stdout else 'ok'}")
        except Exception as e:
            info_lines.append(f"{cmd[0]}: unavailable ({e})")
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("system_info.txt", "\n".join(info_lines))
        if os.path.exists(STATE_FILE): zf.write(STATE_FILE, "state.json")
        log_path = os.path.join(base_dir, "pulse.log")
        if os.path.exists(log_path): zf.write(log_path, "pulse.log")
    print(f"  {GREEN}✓ Report created:{RESET} {WHITE}Music Engine/pulse_report.zip{RESET}")
    input(f"\n{GRAY}  Press Enter to continue...{RESET}")


def run_wireless_send(base_dir):
    draw_compact_header()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
    except Exception:
        ip = "127.0.0.1"
    os.chdir(base_dir)

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format, *args): pass

    class ThreadedHTTPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        allow_reuse_address = True

    print(f"  {WHITE}Wireless Send (iPhone / PC){RESET}\n")
    print(f"  {GRAY}Open in Safari or browser on same Wi-Fi:{RESET}")
    print(f"  {SKY_MAIN}http://{ip}:8080{RESET}\n")
    print(f"  {GRAY}Press CTRL + C to stop.{RESET}")
    try:
        with ThreadedHTTPServer(("0.0.0.0", 8080), QuietHandler) as httpd:
            httpd.serve_forever()
    except KeyboardInterrupt:
        print(f"\n  {GRAY}Stopped.{RESET}")
        time.sleep(0.5)
    except Exception as e:
        print(f"\n  {RED}✗ Error: {e}{RESET}")
        input(f"\n{GRAY}  Press Enter...{RESET}")


class SilentLogger:
    def debug(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass


def show_history():
    draw_compact_header()
    history = load_state().get("history", [])
    print(f"  {WHITE}Download History{RESET}\n")
    if not history:
        print(f"  {GRAY}No downloads yet.{RESET}")
    else:
        for i, item in enumerate(reversed(history[-15:]), 1):
            ts, name, fmt = item.get("time", ""), trunc(item.get("name", "Unknown"), 24), item.get("fmt", "").upper()
            lyr = f" {GREEN}♫{RESET}" if item.get("lyrics") else ""
            print(f"  {SKY_MAIN}{i:>2}{RESET}  {WHITE}{name}{RESET} {GRAY}[{fmt} · {ts}]{RESET}{lyr}")
    print(f"\n  {GRAY}0  back{RESET}")
    try:
        input(f"\n{SKY_MAIN}  › {RESET}")
    except (KeyboardInterrupt, EOFError):
        pass


def sanitize_filename(name):
    return re.sub(r'[\\/*?:"<>|]', "", name).strip() or "Unknown Track"


def clean_search_query(raw_title, uploader=""):
    text = re.sub(r"\((?:official|music|lyric|audio|hd|4k|feat\.?|ft\.?)[^)]*\)", "", raw_title, flags=re.I)
    text = re.sub(r"\[(?:official|music|lyric|audio|hd|4k)[^\]]*\]", "", text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip()
    if uploader and "-" not in text:
        up = re.sub(r"\s*-\s*Topic$", "", uploader, flags=re.I).strip()
        if up: return f"{up} {text}"
    return text


def tokenize(s):
    return set(re.findall(r"[a-z0-9\u0600-\u06FF]+", s.lower()))


def search_itunes_list(query, limit=8):
    import requests
    try:
        resp = requests.get("https://itunes.apple.com/search", params={"term": query, "media": "music", "entity": "song", "limit": limit}, timeout=10)
        resp.raise_for_status()
        return resp.json().get("results", [])
    except Exception:
        return []


def match_itunes(query_text, target_duration_sec=None, user_raw_query=""):
    results = search_itunes_list(query_text, limit=15)
    if not results: return None, False
    req_lower = (user_raw_query + " " + query_text).lower()
    allowed_versions = {kw for kw in REJECT_KEYWORDS if kw in req_lower}
    q_tokens = tokenize(query_text)
    best_item, best_score, is_perfect = None, -9999.0, False

    for item in results:
        track, artist = item.get("trackName", ""), item.get("artistName", "")
        combined = f"{track} {artist}".lower()
        if any(kw not in allowed_versions and re.search(rf"\b{re.escape(kw)}\b", combined) for kw in REJECT_KEYWORDS):
            continue
        overlap = len(q_tokens & tokenize(f"{track} {artist}"))
        score = overlap * 10.0
        dur_ms = item.get("trackTimeMillis")
        dur_diff = None
        if target_duration_sec and dur_ms:
            dur_diff = abs((dur_ms / 1000.0) - target_duration_sec)
            score += 25.0 if dur_diff <= 4 else (10.0 if dur_diff <= 10 else -dur_diff * 0.5)
        if score > best_score:
            best_score, best_item = score, item
            if overlap >= max(1, min(3, len(q_tokens) // 2)) and (dur_diff is None or dur_diff <= 8):
                is_perfect = True
    if best_item is None: best_item, is_perfect = results[0], False
    return best_item, is_perfect


def smart_pick_youtube_url(query, expected_dur=None):
    import yt_dlp
    req_low = query.lower()
    allowed = {kw for kw in REJECT_KEYWORDS if kw in req_low}
    opts = {**ydl_base_opts(), "extract_flat": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch5:{query} official audio", download=False)
    entries = [e for e in (info.get("entries") or []) if e]
    if not entries:
        return f"ytsearch1:{query}"
    best_url, best_score = None, -9999.0
    for e in entries:
        title = (e.get("title") or "").lower()
        uploader = (e.get("uploader") or e.get("channel") or "").lower()
        dur = e.get("duration")
        score = 0.0
        if "- topic" in uploader or "official audio" in title: score += 30.0
        for kw in REJECT_KEYWORDS:
            if kw not in allowed and kw in title: score -= 50.0
        if expected_dur and dur:
            diff = abs(dur - expected_dur)
            score += 25.0 if diff <= 6 else (-diff * 0.8 if diff > 20 else 5.0)
        if score > best_score:
            best_score = score
            eid = e.get("id") or e.get("url")
            best_url = eid if str(eid).startswith("http") else f"https://www.youtube.com/watch?v={eid}"
    return best_url or f"ytsearch1:{query}"


def fetch_lyrics(title, artist, album="", duration_sec=None):
    import requests
    clean_t = re.sub(r"\s*[\(\[](?:feat\.?|ft\.?|with|remaster)[^\)\]]*[\)\]]", "", title, flags=re.I).strip()
    clean_a = re.split(r"\s*(?:,|&|feat\.?|ft\.?)\s*", artist, flags=re.I)[0].strip()

    for t_try, a_try in [(title, artist), (clean_t, clean_a), (clean_t, "")]:
        if not t_try: continue
        try:
            if a_try:
                params = {"track_name": t_try, "artist_name": a_try}
                if album: params["album_name"] = album
                if duration_sec: params["duration"] = int(round(duration_sec))
                r = requests.get("https://lrclib.net/api/get", params=params, timeout=7)
                if r.status_code == 200:
                    d = r.json()
                    if d.get("syncedLyrics") or d.get("plainLyrics"):
                        return d.get("syncedLyrics", "") or "", d.get("plainLyrics", "") or ""
            r2 = requests.get("https://lrclib.net/api/search", params={"q": f"{a_try} {t_try}".strip()}, timeout=7)
            if r2.status_code == 200 and isinstance(r2.json(), list) and r2.json():
                arr = r2.json()
                for item in arr:
                    if item.get("syncedLyrics"):
                        return item["syncedLyrics"], item.get("plainLyrics", "") or ""
                if arr[0].get("plainLyrics"):
                    return "", arr[0]["plainLyrics"]
        except Exception:
            pass

    if clean_a and clean_t:
        try:
            r3 = requests.get(f"https://api.lyrics.ovh/v1/{clean_a}/{clean_t}", timeout=6)
            if r3.status_code == 200 and r3.json().get("lyrics"):
                return "", r3.json()["lyrics"].strip()
        except Exception:
            pass
    return "", ""


def parse_lrc_for_sylt(synced_lrc):
    entries = []
    for line in synced_lrc.splitlines():
        m = re.match(r"\[(\d+):(\d+(?:\.\d+)?)\]\s*(.*)", line.strip())
        if m and m.group(3).strip():
            entries.append((m.group(3).strip(), int(round((int(m.group(1)) * 60 + float(m.group(2))) * 1000))))
    return entries


def strip_lrc_timestamps(synced_lrc):
    return "\n".join(re.sub(r"\[\d+:\d+(?:\.\d+)?\]\s*", "", l).strip() for l in synced_lrc.splitlines() if re.sub(r"\[\d+:\d+(?:\.\d+)?\]\s*", "", l).strip())


def prepare_ipod_cover(artwork_url, temp_dir):
    import requests
    if not artwork_url: return None
    raw_path, out_path = os.path.join(temp_dir, "cover_raw.jpg"), os.path.join(temp_dir, "cover_640.jpg")
    try:
        r = requests.get(re.sub(r"\d+x\d+bb", "640x640bb", artwork_url), timeout=10)
        r.raise_for_status()
        with open(raw_path, "wb") as f: f.write(r.content)
        res = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", raw_path, "-vf", "scale=640:640:force_original_aspect_ratio=increase,crop=640:640,format=rgb24", "-map_metadata", "-1", "-q:v", "2", out_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
        if res.returncode == 0 and os.path.exists(out_path):
            return open(out_path, "rb").read()
    except Exception:
        pass
    return None


def measure_itunnorm(audio_path):
    try:
        res = subprocess.run(["ffmpeg", "-i", audio_path, "-af", "ebur128", "-f", "null", "-"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=60)
        matches = re.findall(r"I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", res.stderr)
        if not matches: return None
        gain_db = max(-20.0, min(20.0, -16.0 - float(matches[-1])))
        v1 = max(1, min(65535, int(round(1000.0 * (10.0 ** (-gain_db / 10.0))))))
        v2 = max(1, min(65535, int(round(2500.0 * (10.0 ** (-gain_db / 10.0))))))
        return f" {v1:08X} {v1:08X} {v2:08X} {v2:08X} 00024CA8 00024CA8 00007FFF 00007FFF 00024CA8 00024CA8"
    except Exception:
        return None


def run_ffmpeg_with_progress(cmd, total_duration_sec, label="convert", show_bar=True):
    proc = subprocess.Popen(cmd[:1] + ["-progress", "pipe:1", "-nostats"] + cmd[1:], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    frame_idx, start_t = 0, time.time()
    try:
        while True:
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None: break
                continue
            line = line.strip()
            if show_bar and line.startswith("out_time_us="):
                try:
                    cur_sec = int(line.split("=", 1)[1]) / 1_000_000.0
                    pct = min(99.0, (cur_sec / total_duration_sec) * 100.0) if (total_duration_sec and total_duration_sec > 0) else 50.0
                    eta = ((time.time() - start_t) * (100.0 - pct) / pct) if (total_duration_sec and pct > 1.0) else None
                    draw_progress_line(frame_idx, pct, label, eta)
                    frame_idx += 1
                except ValueError: pass
            elif line == "progress=end":
                if show_bar: draw_progress_line(frame_idx, 100.0, label, 0)
                break
        proc.wait()
        if show_bar:
            with PRINT_LOCK:
                sys.stdout.write("\r\033[K")
                sys.stdout.flush()
        if proc.returncode != 0: raise RuntimeError((proc.stderr.read() if proc.stderr else "").strip() or "FFmpeg failed")
    except KeyboardInterrupt:
        proc.terminate()
        try: proc.wait(timeout=2)
        except Exception: proc.kill()
        with PRINT_LOCK:
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()
        raise


def convert_audio(src_path, dst_path, fmt_choice, src_acodec, use_soxr, duration_sec, show_bar=True):
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", src_path, "-vn"]
    if fmt_choice == "m4a":
        if src_acodec and "aac" in src_acodec.lower():
            cmd += ["-c:a", "copy", "-movflags", "+faststart", dst_path]
        else:
            if use_soxr: cmd += ["-af", "aresample=resampler=soxr"]
            cmd += ["-c:a", "aac", "-b:a", "256k", "-ar", "44100", "-movflags", "+faststart", dst_path]
    else:
        if use_soxr: cmd += ["-af", "aresample=resampler=soxr"]
        cmd += ["-c:a", "libmp3lame", "-b:a", "320k", "-compression_level", "2", "-ar", "44100", dst_path]
    run_ffmpeg_with_progress(cmd, duration_sec, "convert", show_bar=show_bar)


def convert_video_ipod(src_path, dst_path, duration_sec):
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", src_path, "-vf", "scale='min(640,iw)':'min(480,ih)':force_original_aspect_ratio=decrease,fps=30", "-c:v", "libx264", "-profile:v", "baseline", "-level", "3.0", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-movflags", "+faststart", dst_path]
    run_ffmpeg_with_progress(cmd, duration_sec, "ipod .m4v", show_bar=True)


def tag_mp3(path, meta, cover_bytes, synced_lrc, plain_lrc, itunnorm=None):
    from mutagen.id3 import APIC, COMM, ID3, SYLT, TALB, TCOM, TCON, TCOP, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK, TSRC, TXXX, TYER, USLT
    tags = ID3()
    tags.add(TIT2(encoding=3, text=meta["title"]))
    tags.add(TPE1(encoding=3, text=meta["artist"]))
    if meta["album"]: tags.add(TALB(encoding=3, text=meta["album"]))
    if meta["album_artist"]: tags.add(TPE2(encoding=3, text=meta["album_artist"]))
    if meta["year"]: tags.add(TDRC(encoding=3, text=meta["year"])); tags.add(TYER(encoding=3, text=meta["year"][:4]))
    if meta["genre"]: tags.add(TCON(encoding=3, text=meta["genre"]))
    if meta["composer"]: tags.add(TCOM(encoding=3, text=meta["composer"]))
    if meta["track_str"]: tags.add(TRCK(encoding=3, text=meta["track_str"]))
    if meta["disc_str"]: tags.add(TPOS(encoding=3, text=meta["disc_str"]))
    if meta["copyright"]: tags.add(TCOP(encoding=3, text=meta["copyright"]))
    if meta["isrc"]: tags.add(TSRC(encoding=3, text=meta["isrc"]))
    if meta["explicit"] is not None: tags.add(TXXX(encoding=3, desc="ITUNESADVISORY", text="1" if meta["explicit"] else "0"))
    if itunnorm: tags.add(COMM(encoding=0, lang="eng", desc="iTunNORM", text=itunnorm))
    clean_text = plain_lrc or (strip_lrc_timestamps(synced_lrc) if synced_lrc else "")
    if clean_text: tags.add(USLT(encoding=3, lang="eng", desc="", text=clean_text))
    if synced_lrc:
        sylt_data = parse_lrc_for_sylt(synced_lrc)
        if sylt_data: tags.add(SYLT(encoding=3, lang="eng", format=2, type=1, desc="", text=sylt_data))
    if cover_bytes: tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover_bytes))
    tags.save(path, v1=0, v2_version=3)


def tag_m4a(path, meta, cover_bytes, synced_lrc, plain_lrc, itunnorm=None):
    from mutagen.mp4 import MP4, MP4Cover
    audio = MP4(path)
    audio["\xa9nam"] = [meta["title"]]
    audio["\xa9ART"] = [meta["artist"]]
    if meta["album"]: audio["\xa9alb"] = [meta["album"]]
    if meta["album_artist"]: audio["aART"] = [meta["album_artist"]]
    if meta["year"]: audio["\xa9day"] = [meta["year"]]
    if meta["genre"]: audio["\xa9gen"] = [meta["genre"]]
    if meta["composer"]: audio["\xa9wrt"] = [meta["composer"]]
    if meta["track_num"]: audio["trkn"] = [(meta["track_num"], meta["track_total"] or 0)]
    if meta["disc_num"]: audio["disk"] = [(meta["disc_num"], meta["disc_total"] or 0)]
    if meta["copyright"]: audio["cprt"] = [meta["copyright"]]
    if meta["explicit"] is not None: audio["rtng"] = [1 if meta["explicit"] else 2]
    if itunnorm: audio["----:com.apple.iTunes:iTunNORM"] = [itunnorm.encode("utf-8")]
    clean_text = plain_lrc or (strip_lrc_timestamps(synced_lrc) if synced_lrc else "")
    if clean_text: audio["\xa9lyr"] = [clean_text]
    if cover_bytes: audio["covr"] = [MP4Cover(cover_bytes, imageformat=MP4Cover.FORMAT_JPEG)]
    audio.save()


def extract_metadata(itunes_item, yt_info):
    if itunes_item:
        tn, tt = itunes_item.get("trackNumber") or 0, itunes_item.get("trackCount") or 0
        dn, dt = itunes_item.get("discNumber") or 0, itunes_item.get("discCount") or 0
        rel, exp = itunes_item.get("releaseDate") or "", itunes_item.get("trackExplicitness", "")
        artist = itunes_item.get("artistName") or yt_info.get("uploader") or "Unknown"
        return {
            "title": itunes_item.get("trackName") or yt_info.get("title") or "Unknown",
            "artist": artist, "album": itunes_item.get("collectionName") or "",
            "album_artist": itunes_item.get("collectionArtistName") or artist,
            "year": rel[:4] if len(rel) >= 4 else "", "genre": itunes_item.get("primaryGenreName") or "",
            "composer": "", "track_num": tn, "track_total": tt,
            "track_str": f"{tn}/{tt}" if tn and tt else (str(tn) if tn else ""),
            "disc_num": dn, "disc_total": dt,
            "disc_str": f"{dn}/{dt}" if dn and dt else (str(dn) if dn else ""),
            "copyright": "", "isrc": itunes_item.get("isrc") or "",
            "explicit": True if exp == "explicit" else (False if exp == "notExplicit" else None),
            "artwork": itunes_item.get("artworkUrl100") or itunes_item.get("artworkUrl60") or "",
            "duration": (itunes_item.get("trackTimeMillis") or 0) / 1000.0 or yt_info.get("duration"),
        }
    return {
        "title": yt_info.get("title") or "Unknown",
        "artist": re.sub(r"\s*-\s*Topic$", "", yt_info.get("uploader") or "Unknown", flags=re.I),
        "album": yt_info.get("album") or "", "album_artist": "",
        "year": str(yt_info.get("release_year") or "")[:4],
        "genre": "", "composer": "", "track_num": 0, "track_total": 0,
        "track_str": "", "disc_num": 0, "disc_total": 0, "disc_str": "",
        "copyright": "", "isrc": "", "explicit": None,
        "artwork": yt_info.get("thumbnail") or "", "duration": yt_info.get("duration"),
    }


def parse_selection(raw, total):
    raw = raw.strip()
    if not raw: return list(range(total))
    indices = set()
    for part in raw.split(","):
        part = part.strip()
        if "-" in part:
            try:
                a, b = part.split("-", 1)
                for x in range(int(a), int(b) + 1):
                    if 1 <= x <= total: indices.add(x - 1)
            except ValueError: pass
        else:
            try:
                x = int(part)
                if 1 <= x <= total: indices.add(x - 1)
            except ValueError: pass
    return sorted(indices)


def is_already_downloaded(target_dir, base_name, ext):
    path = os.path.join(target_dir, f"{base_name}.{ext}")
    return os.path.exists(path) and os.path.getsize(path) > 10000, path


def download_audio_track(target, fmt_choice, target_dir, use_soxr, sound_check=False, itunes_override=None, fallback_query=None, show_bar=True):
    import yt_dlp
    ext = "m4a" if fmt_choice == "m4a" else "mp3"
    if itunes_override:
        pre_name = sanitize_filename(f"{itunes_override.get('artistName', '')} - {itunes_override.get('trackName', '')}")
        exists, existing_path = is_already_downloaded(target_dir, pre_name, ext)
        if exists:
            return pre_name, ext, True, os.path.exists(os.path.join(target_dir, f"{pre_name}.lrc")), True, existing_path, True

    frame_counter = [0]

    def hook(d):
        if show_bar and d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            draw_progress_line(frame_counter[0], ((d.get("downloaded_bytes") or 0) / total * 100.0) if total else 0.0, "download", d.get("eta"))
            frame_counter[0] += 1
        elif show_bar and d.get("status") == "finished":
            with PRINT_LOCK:
                sys.stdout.write("\r\033[K")
                sys.stdout.flush()

    with tempfile.TemporaryDirectory() as tmp_dir:
        ydl_opts = {
            **ydl_base_opts(), "format": "bestaudio/best",
            "outtmpl": os.path.join(tmp_dir, "raw.%(ext)s"),
            "noplaylist": True, "windowsfilenames": True, "progress_hooks": [hook],
        }
        if show_bar: print(f"  {SKY_MAIN}⠋{RESET} {GRAY}connecting...{RESET}", end="\r")
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl: info = ydl.extract_info(target, download=True)
        except Exception:
            if fallback_query:
                alt_url = smart_pick_youtube_url(fallback_query)
                with yt_dlp.YoutubeDL(ydl_opts) as ydl: info = ydl.extract_info(alt_url, download=True)
            else: raise

        if "entries" in info and info["entries"]: info = info["entries"][0]
        downloaded = [os.path.join(tmp_dir, f) for f in os.listdir(tmp_dir) if f.startswith("raw.")]
        if not downloaded: raise RuntimeError("Audio download failed")
        raw_path = downloaded[0]

        if itunes_override:
            itunes_item, is_perfect = itunes_override, True
        elif show_bar:
            with LiveSpinner("finding exact recording..."):
                itunes_item, is_perfect = match_itunes(clean_search_query(info.get("title", target), info.get("uploader", "")), info.get("duration"), target)
        else:
            itunes_item, is_perfect = match_itunes(clean_search_query(info.get("title", target), info.get("uploader", "")), info.get("duration"), target)

        meta = extract_metadata(itunes_item, info)
        base_name = sanitize_filename(f"{meta['artist']} - {meta['title']}")
        exists, existing_path = is_already_downloaded(target_dir, base_name, ext)
        if exists:
            return base_name, ext, True, os.path.exists(os.path.join(target_dir, f"{base_name}.lrc")), is_perfect, existing_path, True

        final_path = os.path.join(target_dir, f"{base_name}.{ext}")
        convert_audio(raw_path, final_path, fmt_choice, info.get("acodec", ""), use_soxr, info.get("duration"), show_bar=show_bar)
        itunnorm = measure_itunnorm(final_path) if sound_check else None
        cover_bytes = prepare_ipod_cover(meta["artwork"], tmp_dir)
        synced_lrc, plain_lrc = fetch_lyrics(meta["title"], meta["artist"], meta["album"], meta["duration"])

        if ext == "mp3": tag_mp3(final_path, meta, cover_bytes, synced_lrc, plain_lrc, itunnorm=itunnorm)
        else: tag_m4a(final_path, meta, cover_bytes, synced_lrc, plain_lrc, itunnorm=itunnorm)
        if synced_lrc:
            with open(os.path.join(target_dir, f"{base_name}.lrc"), "w", encoding="utf-8") as f:
                f.write(synced_lrc)

    state = load_state()
    state["downloaded_songs"] = int(state.get("downloaded_songs", 0)) + 1
    hist = state.get("history", [])
    hist.append({"name": base_name, "fmt": ext, "lyrics": bool(synced_lrc), "time": datetime.datetime.now().strftime("%m-%d %H:%M")})
    state["history"] = hist[-100:]
    save_state(state)
    return base_name, ext, bool(cover_bytes), bool(synced_lrc), is_perfect, final_path, False


def download_playlist_parallel(entries, chosen_indices, pl_url, pl_title, fmt_choice, sound_check, pl_dir, use_soxr, base_dir):
    os.makedirs(pl_dir, exist_ok=True)
    total, done_count, m3u_files = len(chosen_indices), [0], []
    print(f"  {GRAY}downloading {total} tracks (3x parallel)...{RESET}\n")

    def worker(idx):
        entry = entries[idx]
        e_url = entry.get("url") or entry.get("webpage_url") or ""
        if e_url and not e_url.startswith("http"): e_url = f"https://www.youtube.com/watch?v={e_url}"
        e_title = entry.get("title") or f"Track {idx+1}"
        return idx, e_title, download_audio_track(e_url, fmt_choice, pl_dir, use_soxr, sound_check=sound_check, fallback_query=e_title, show_bar=False)

    with ThreadPoolExecutor(max_workers=3) as ex:
        for fut in as_completed([ex.submit(worker, idx) for idx in chosen_indices]):
            try:
                idx, e_title, res = fut.result()
                name, ext, has_cov, has_lyr, ok, fpath, skipped = res
                m3u_files.append((idx, os.path.basename(fpath)))
                done_count[0] += 1
                badge = f"{YELLOW}exists{RESET}" if skipped else (f"{GREEN}Lyrics ✓{RESET}" if has_lyr else f"{GRAY}✓{RESET}")
                with PRINT_LOCK:
                    sys.stdout.write("\r\033[K")
                    print(f"  {GREEN}✓{RESET} {WHITE}{trunc(name, 28)}{RESET} {badge}")
            except Exception as err:
                done_count[0] += 1
                log_error(base_dir, "Playlist track error", err)
                with PRINT_LOCK:
                    sys.stdout.write("\r\033[K")
                    print(f"  {RED}✗ Skipped track{RESET}")
            draw_progress_line(done_count[0], (done_count[0] / total) * 100.0, f"{done_count[0]}/{total}")

    sys.stdout.write("\r\033[K")
    if m3u_files:
        m3u_files.sort(key=lambda x: x[0])
        with open(os.path.join(pl_dir, f"{pl_title}.m3u8"), "w", encoding="utf-8") as mf:
            mf.write("#EXTM3U\n" + "\n".join(x[1] for x in m3u_files) + "\n")
        st = load_state()
        saved = st.get("saved_playlists", {})
        if pl_url not in saved: st["downloaded_playlists"] = int(st.get("downloaded_playlists", 0)) + 1
        saved[pl_url] = {"title": pl_title, "fmt": fmt_choice, "sound_check": sound_check, "dir": pl_dir}
        st["saved_playlists"] = saved
        save_state(st)
    if shutil.which("termux-media-scan"):
        subprocess.run(["termux-media-scan", "-r", pl_dir], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return pl_dir


def sync_saved_playlists(use_soxr, base_dir):
    import yt_dlp
    draw_compact_header()
    saved = load_state().get("saved_playlists", {})
    if not saved:
        print(f"  {GRAY}No saved playlists to sync yet.{RESET}")
        input(f"\n{GRAY}  Press Enter to continue...{RESET}")
        return
    print(f"  {WHITE}Syncing {len(saved)} playlist(s)...{RESET}\n")
    for url, cfg in saved.items():
        title = cfg.get("title", "Playlist")
        print(f"  {SKY_MAIN}≣{RESET} {WHITE}{title}{RESET}")
        with LiveSpinner("checking for new tracks..."):
            with yt_dlp.YoutubeDL({**ydl_base_opts(), "extract_flat": "in_playlist"}) as ydl:
                info = ydl.extract_info(url, download=False)
        entries = [e for e in (info.get("entries") or []) if e]
        if entries:
            download_playlist_parallel(entries, list(range(len(entries))), url, title, cfg.get("fmt", "mp3"), cfg.get("sound_check", False), cfg["dir"], use_soxr, base_dir)
    input(f"\n{GRAY}  Sync done! Press Enter...{RESET}")


def download_video_flow(url, videos_dir):
    import yt_dlp
    with LiveSpinner("reading video qualities..."):
        with yt_dlp.YoutubeDL({**ydl_base_opts(), "noplaylist": True}) as ydl:
            info = ydl.extract_info(url, download=False)
            if "entries" in info and info["entries"]: info = info["entries"][0]
    heights = sorted({f.get("height") for f in info.get("formats", []) if f.get("height") and f.get("vcodec") != "none"}, reverse=True)
    heights = [h for h in heights if h >= 240][:6] or [1080, 720, 480]

    print(f"\n  {WHITE}Video Quality{RESET}")
    for i, h in enumerate(heights, 1): print(f"  {SKY_MAIN if i == 1 else WHITE}{i}{RESET}  {h}p MP4")
    print(f"  {GRAY}0  back{RESET}")
    q_raw = input(f"\n{SKY_MAIN}  › {RESET}").strip()
    if q_raw == "0": return
    chosen_h = heights[int(q_raw) - 1 if q_raw.isdigit() and 1 <= int(q_raw) <= len(heights) else 0]

    print(f"\n  {WHITE}Also create iPod nano 7 copy (.m4v)?{RESET}")
    print(f"  {SKY_MAIN}1{RESET}  No   {WHITE}2{RESET}  Yes   {GRAY}0  back{RESET}")
    ipod_raw = input(f"\n{SKY_MAIN}  › {RESET}").strip()
    if ipod_raw == "0": return
    make_ipod = ipod_raw == "2"

    title_clean = sanitize_filename(info.get("title", "Video"))
    out_mp4 = os.path.join(videos_dir, f"{title_clean} [{chosen_h}p].mp4")
    frame_c = [0]

    def vhook(d):
        if d.get("status") == "downloading":
            tot = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            draw_progress_line(frame_c[0], ((d.get("downloaded_bytes") or 0) / tot * 100.0) if tot else 0.0, "video", d.get("eta"))
            frame_c[0] += 1
        elif d.get("status") == "finished":
            sys.stdout.write("\r\033[K")

    print(f"\n  {GRAY}stop anytime: CTRL + C{RESET}\n")
    with yt_dlp.YoutubeDL({
        **ydl_base_opts(),
        "format": f"bestvideo[height<={chosen_h}][ext=mp4]+bestaudio[ext=m4a]/best[height<={chosen_h}][ext=mp4]/best[height<={chosen_h}]",
        "outtmpl": out_mp4, "merge_output_format": "mp4", "noplaylist": True, "progress_hooks": [vhook],
    }) as ydl:
        ydl.download([url])
    print(f"  {GREEN}✓{RESET} {WHITE}{trunc(os.path.basename(out_mp4), 34)}{RESET}")
    if make_ipod:
        out_m4v = os.path.join(videos_dir, f"{title_clean} [iPod].m4v")
        convert_video_ipod(out_mp4, out_m4v, info.get("duration"))
        print(f"  {GREEN}✓{RESET} {WHITE}{trunc(os.path.basename(out_m4v), 34)}{RESET}")
    if shutil.which("termux-media-scan"):
        subprocess.run(["termux-media-scan", "-r", videos_dir], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ans = input(f"\n{GRAY}  [o + Enter] open folder  ·  Enter to continue... {RESET}").strip().lower()
    if ans == "o": open_folder(videos_dir)


def main():
    if not ensure_packages():
        background_update_ytdlp()
    base_dir, music_dir, videos_dir = get_storage_dirs()
    use_soxr = test_soxr_once()
    cli_url = sys.argv[1].strip() if len(sys.argv) > 1 else ""

    while True:
        try:
            if cli_url:
                user_input, cli_url = cli_url, ""
            else:
                draw_home_header()
                print(f"{WHITE}  Paste a link or type a song name{RESET}")
                print(f"{GRAY}  s · sync   w · send   h · history   q · quit{RESET}")
                if IS_TERMUX:
                    print(f"{DIM}{GRAY}  setup · android shortcuts   report · zip logs{RESET}")
                else:
                    print(f"{DIM}{GRAY}  report · zip logs{RESET}")
                user_input = input(f"\n{SKY_MAIN}  › {RESET}").strip()

            if not user_input: continue
            low = user_input.lower()
            if low == "q":
                print(f"\n{GRAY}  Bye!{RESET}")
                break
            if low == "h": show_history(); continue
            if low == "s": sync_saved_playlists(use_soxr, base_dir); continue
            if low == "w": run_wireless_send(base_dir); continue
            if low == "setup": run_setup(); continue
            if low == "report": run_report(base_dir); continue
            if len(user_input) == 1 or looks_like_shell_command(user_input):
                print(f"\n{YELLOW}  ⚠ Ignored.{RESET}")
                time.sleep(1.2)
                continue

            is_url = user_input.startswith("http://") or user_input.startswith("https://")
            selected_itunes, target_url, playlist_entries, playlist_title = None, user_input, None, None

            draw_compact_header()
            if not is_url:
                with LiveSpinner("searching songs..."):
                    results = search_itunes_list(user_input, limit=8)
                if not results:
                    print(f"  {YELLOW}⚠ No iTunes matches — picking best YouTube audio.{RESET}\n")
                    with LiveSpinner("verifying best stream..."):
                        target_url = smart_pick_youtube_url(user_input)
                else:
                    print(f"  {WHITE}Which song?{RESET}\n")
                    for idx, item in enumerate(results, 1):
                        yr = (item.get("releaseDate") or "")[:4]
                        dur = format_eta((item.get("trackTimeMillis") or 0) / 1000.0)
                        label = trunc(f"{item.get('trackName')} - {item.get('artistName')}", 31)
                        print(f"  {SKY_MAIN if idx == 1 else WHITE}{idx}{RESET}  {label} {GRAY}[{yr}·{dur}]{RESET}")
                    print(f"  {GRAY}0  back{RESET}")
                    pick = input(f"\n{SKY_MAIN}  › {RESET}").strip()
                    if pick == "0": continue
                    selected_itunes = results[int(pick) - 1 if pick.isdigit() and 1 <= int(pick) <= len(results) else 0]
                    q_str = f"{selected_itunes.get('artistName', '')} - {selected_itunes.get('trackName', '')}"
                    exp_d = (selected_itunes.get("trackTimeMillis") or 0) / 1000.0
                    with LiveSpinner("matching official audio..."):
                        target_url = smart_pick_youtube_url(q_str, exp_d)
                    print(f"\n  {SKY_MAIN}♪{RESET} {WHITE}{q_str}{RESET}")
            else:
                import yt_dlp
                with LiveSpinner("reading link..."):
                    with yt_dlp.YoutubeDL({**ydl_base_opts(), "extract_flat": "in_playlist"}) as ydl:
                        info = ydl.extract_info(user_input, download=False)
                if info and info.get("_type") == "playlist" and info.get("entries"):
                    playlist_entries = [e for e in info["entries"] if e]
                    playlist_title = sanitize_filename(info.get("title") or "Playlist")
                    print(f"  {SKY_MAIN}≣{RESET} {WHITE}{playlist_title}{RESET} {GRAY}({len(playlist_entries)} tracks){RESET}")
                else:
                    print(f"  {SKY_MAIN}♪{RESET} {WHITE}{trunc(info.get('title', 'Track'), 36)}{RESET}")

            if not playlist_entries and is_url:
                print(f"\n  {SKY_MAIN}1{RESET}  Audio   {WHITE}2{RESET}  Video   {GRAY}0  back{RESET}")
                mode = input(f"\n{SKY_MAIN}  › {RESET}").strip()
                if mode == "0": continue
                if mode == "2":
                    download_video_flow(target_url, videos_dir)
                    continue

            if playlist_entries:
                print(f"\n  {WHITE}Tracks{RESET} {GRAY}(Enter = all, e.g. 1-5,8, 0 back){RESET}")
                sel_raw = input(f"\n{SKY_MAIN}  › {RESET}").strip()
                if sel_raw == "0": continue
                chosen_indices = parse_selection(sel_raw, len(playlist_entries))
                if not chosen_indices: continue

            print(f"\n  {WHITE}Format{RESET}")
            print(f"  {SKY_MAIN}1{RESET}  MP3 320 · 44.1 kHz · iPod")
            print(f"  {WHITE}2{RESET}  M4A AAC 256k · iPhone & Android")
            print(f"  {WHITE}3{RESET}  MP3 320 + Sound Check")
            print(f"  {WHITE}4{RESET}  M4A AAC + Sound Check")
            print(f"  {GRAY}0  back{RESET}")
            fmt_raw = input(f"\n{SKY_MAIN}  › {RESET}").strip()
            if fmt_raw == "0": continue
            fmt_choice = "m4a" if fmt_raw in ("2", "4") else "mp3"
            sound_check = fmt_raw in ("3", "4")

            print(f"\n  {GRAY}stop anytime: CTRL + C{RESET}\n")
            open_target = music_dir

            if playlist_entries:
                open_target = download_playlist_parallel(playlist_entries, chosen_indices, user_input, playlist_title, fmt_choice, sound_check, os.path.join(music_dir, playlist_title), use_soxr, base_dir)
                print(f"\n  {GREEN}✓ Playlist saved:{RESET} {WHITE}Music Engine/Music/{playlist_title}{RESET}")
            else:
                name, ext, has_cov, has_lyr, ok, fpath, skipped = download_audio_track(target_url, fmt_choice, music_dir, use_soxr, sound_check=sound_check, itunes_override=selected_itunes)
                if shutil.which("termux-media-scan"):
                    subprocess.run(["termux-media-scan", "-r", music_dir], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if skipped:
                    print(f"  {YELLOW}✓ Already in library:{RESET} {WHITE}{trunc(name, 30)}.{ext}{RESET}")
                else:
                    warn = "" if ok else f" {YELLOW}⚠{RESET}"
                    lyr_b = f"{GREEN}Lyrics ✓{RESET}" if has_lyr else f"{GRAY}Lyrics ✗{RESET}"
                    cov_b = f"{GREEN}Cover ✓{RESET}" if has_cov else f"{GRAY}Cover ✗{RESET}"
                    print(f"  {GREEN}✓ Saved:{RESET} {WHITE}{trunc(name, 30)}.{ext}{RESET}{warn}")
                    print(f"    {cov_b} {GRAY}·{RESET} {lyr_b}")

            ans = input(f"\n{GRAY}  [o + Enter] open folder  ·  Enter to continue... {RESET}").strip().lower()
            if ans == "o": open_folder(open_target)

        except KeyboardInterrupt:
            print(f"\n\n{YELLOW}  ■ Stopped. Returning home...{RESET}")
            time.sleep(0.8)
        except Exception as err:
            log_error(base_dir, "Main error", err)
            print(f"\n{RED}  ✗ Error:{RESET} {WHITE}{err}{RESET}")
            input(f"\n{GRAY}  Press Enter to continue...{RESET}")


if __name__ == "__main__":
    main()
