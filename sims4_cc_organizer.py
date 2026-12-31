"""심즈4 CC / 트레이 파일 정리기 (Python 3.9 이상, 추가 설치 없음)"""
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from email.message import Message
from pathlib import Path

VERSION = "1.1.0"  # 새 버전을 올릴 때마다 이 숫자를 올린다
UPDATE_URL = ("https://raw.githubusercontent.com/whdzla/sims4-cc-organizer/"
              "main/sims4_cc_organizer.py")

TRAY_EXT = {".trayitem", ".householdbinary", ".hhi", ".sgi", ".blueprint",
            ".bpi", ".room", ".rmi"}
MOD_EXT = {".package", ".ts4script"}
ARCHIVE_EXT = {".zip", ".rar", ".7z"}
WANTED = TRAY_EXT | MOD_EXT | ARCHIVE_EXT


def shell_folder(value, fallback):
    """Windows에 등록된 실제 위치를 읽는다 (옮긴 폴더, OneDrive 포함)."""
    try:
        import winreg
        key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            return Path(os.path.expandvars(winreg.QueryValueEx(k, value)[0]))
    except (ImportError, OSError):
        return Path.home() / fallback


def downloads_dir():
    return shell_folder("{374DE290-123F-4565-9164-39C4925E467B}", "Downloads")


def sims_dir():
    """여러 위치의 'Electronic Arts'에서 심즈4 폴더를 찾는다."""
    home = Path.home()
    bases = [shell_folder("Personal", "Documents"), home / "Documents"]
    for cloud in [home / "OneDrive", *home.glob("OneDrive - *")]:
        bases += [cloud / "Documents", cloud / "문서"]
    bases += [Path(f"{d}:/{sub}") for d in "DEF" for sub in ("Documents", "문서")]
    found = []
    for base in dict.fromkeys(bases):
        try:
            for f in (base / "Electronic Arts").iterdir():
                if ("Sims 4" in f.name or "심즈 4" in f.name) and (
                        (f / "Mods").is_dir() or (f / "Tray").is_dir()):
                    found.append(f)
        except OSError:
            pass
    if found:  # 여러 개면 가장 최근에 게임이 설정을 저장한 폴더
        def used(f):
            options = f / "Options.ini"
            return options.stat().st_mtime if options.is_file() else 0
        return max(found, key=used)
    return bases[0] / "Electronic Arts" / "The Sims 4"


SETTINGS = Path.home() / ".sims4_cc_organizer.json"


def detect_folders():
    game = sims_dir()
    return {"mods": game / "Mods", "tray": game / "Tray", "down": downloads_dir()}


def load_folders():
    """저장해 둔 폴더가 아직 있으면 쓰고, 없으면 자동으로 찾은 폴더를 쓴다."""
    folders = detect_folders()
    try:
        saved = json.loads(SETTINGS.read_text(encoding="utf-8"))
        for key in folders:
            if saved.get(key) and Path(saved[key]).is_dir():
                folders[key] = Path(saved[key])
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return folders


def save_folders(folders):
    try:
        SETTINGS.write_text(json.dumps({k: str(v) for k, v in folders.items()},
                                       ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def safe_name(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return name or "file"


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def place(src, folder, rename, log):
    folder.mkdir(parents=True, exist_ok=True)
    name = safe_name(src.name)
    dest = folder / name
    n = 2
    while dest.exists():
        if digest(dest) == digest(src):
            log(f"  이미 있음: {name}")
            return
        if not rename:
            # 트레이 파일은 이름에 고유 ID가 있어 바꾸면 게임이 인식하지 못한다
            log(f"  ! 같은 이름의 다른 파일이 있어 건너뜀: {name}")
            return
        dest = folder / f"{Path(name).stem}_{n}{Path(name).suffix}"
        n += 1
    shutil.copy2(src, dest)
    log(f"  저장: {dest}")


def extract(archive, out, log):
    if archive.suffix.lower() == ".zip":
        with zipfile.ZipFile(archive) as z:
            for i, info in enumerate(z.infolist()):
                if info.is_dir():
                    continue
                name = info.filename
                if not info.flag_bits & 0x800:  # 한글 파일명 깨짐 보정
                    try:
                        name = name.encode("cp437").decode("cp949")
                    except UnicodeError:
                        pass
                name = safe_name(name.replace("\\", "/").split("/")[-1])
                if Path(name).suffix.lower() not in WANTED:
                    continue
                target = out / str(i) / name  # 압축 안의 경로는 쓰지 않는다
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as s, open(target, "wb") as d:
                    shutil.copyfileobj(s, d)
        return True
    seven = shutil.which("7z") or next(
        (p for p in (r"C:\Program Files\7-Zip\7z.exe",
                     r"C:\Program Files (x86)\7-Zip\7z.exe") if os.path.exists(p)), None)
    if not seven:
        log(f"  ! {archive.name}: rar/7z는 7-Zip을 설치해야 풀 수 있음")
        return False
    r = subprocess.run([seven, "x", "-y", "-p-", f"-o{out}", str(archive)],
                       stdin=subprocess.DEVNULL, capture_output=True)
    if r.returncode != 0:
        log(f"  ! 압축 해제 실패(암호 또는 손상): {archive.name}")
    return r.returncode == 0


def install(path, mods, tray, set_name, log, depth=0):
    """파일 하나를 종류에 맞는 폴더에 넣는다. 처리한 심즈 파일 수를 돌려준다."""
    ext = path.suffix.lower()
    if ext in TRAY_EXT:
        place(path, tray, False, log)  # Tray는 하위 폴더를 만들면 안 됨
    elif ext == ".package":
        place(path, mods / "CC" / set_name, True, log)
    elif ext == ".ts4script":
        place(path, mods / set_name, True, log)  # 스크립트는 1단계 폴더까지만 인식
    elif ext in ARCHIVE_EXT and depth < 3:
        count = 0
        with tempfile.TemporaryDirectory() as tmp:
            try:
                if extract(path, Path(tmp), log):
                    for f in sorted(Path(tmp).rglob("*")):
                        if f.is_file() and not f.is_symlink():
                            count += install(f, mods, tray, set_name, log, depth + 1)
            except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError) as e:
                log(f"  ! 압축 해제 실패: {path.name} ({e})")
        return count
    else:
        return 0
    return 1


def direct_url(url):
    p = urllib.parse.urlparse(url)
    host = p.netloc.lower()
    if host == "drive.google.com":
        m = re.search(r"/file/d/([\w-]+)", p.path) or re.search(r"[?&]id=([\w-]+)", url)
        if m:
            return f"https://drive.google.com/uc?export=download&id={m[1]}"
    if host in ("dropbox.com", "www.dropbox.com"):
        q = dict(urllib.parse.parse_qsl(p.query))
        q["dl"] = "1"
        return urllib.parse.urlunparse(p._replace(query=urllib.parse.urlencode(q)))
    return url


def download(url, folder):
    """바로 받을 수 있으면 파일 경로, 웹페이지면 None."""
    url = urllib.parse.quote(direct_url(url), safe=":/?&=#%+,;@!$'()*[]~-._")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        msg = Message()
        msg["content-disposition"] = r.headers.get("content-disposition", "")
        name = msg.get_filename()
        if name:
            try:
                name = name.encode("latin-1").decode("utf-8")
            except UnicodeError:
                pass
        else:
            name = urllib.parse.unquote(urllib.parse.urlparse(r.geturl()).path.split("/")[-1])
        name = safe_name(name)
        if Path(name).suffix.lower() not in WANTED:
            return None
        if "text/html" in r.headers.get("content-type", ""):
            return None
        target = Path(folder) / name
        with open(target, "wb") as f:
            shutil.copyfileobj(r, f)
        length = r.headers.get("content-length")
        if length and target.stat().st_size != int(length):
            raise OSError("다운로드가 중간에 끊김")
    return target


def find_urls(text):
    urls = (u.rstrip(".,;)]>") for u in re.findall(r"https?://[^\s<>\"']+", text))
    return list(dict.fromkeys(urls))


def snapshot(folder):
    result = {}
    for f in Path(folder).glob("*"):
        try:
            if f.is_file() and f.suffix.lower() in WANTED:
                s = f.stat()
                result[f] = (s.st_size, s.st_mtime)
        except OSError:
            pass
    return result


def watch(folder, before, stop, handle, interval=2):
    """새로 생기고 크기 변화가 멈춘 파일을 handle에 넘긴다."""
    done, last = dict(before), {}
    while not stop.wait(interval):
        now = snapshot(folder)
        for f, state in now.items():
            if state[0] > 0 and done.get(f) != state and last.get(f) == state:
                done[f] = state
                handle(f)
        last = now


def version_tuple(text):
    return tuple(int(n) for n in text.split("."))


def check_update(url=UPDATE_URL):
    """더 높은 버전이 있으면 (버전, 코드), 없으면 None."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        code = r.read()
    m = re.search(rb'^VERSION = "(\d+(?:\.\d+)*)"', code, re.M)
    if not m or version_tuple(m[1].decode()) <= version_tuple(VERSION):
        return None
    compile(code, "update", "exec")  # 잘렸거나 문법이 깨진 파일은 적용하지 않는다
    return m[1].decode(), code


def apply_update(code, path):
    """기존 파일을 .bak으로 백업한 뒤 새 코드로 바꾼다."""
    path = Path(path)
    shutil.copy2(path, path.with_name(path.name + ".bak"))
    new = path.with_name(path.name + ".new")
    new.write_bytes(code)
    os.replace(new, path)


def main():
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext

    root = tk.Tk()
    root.title("심즈4 CC 정리기")
    messages, stop = queue.Queue(), threading.Event()
    log = messages.put

    def browse(var, label):
        current = Path(var.get())
        # 현재 경로가 없으면 가장 가까운 상위 폴더에서 탐색을 시작한다
        start_dir = next((p for p in (current, *current.parents) if p.is_dir()), Path.home())
        chosen = filedialog.askdirectory(title=f"{label} 선택", initialdir=str(start_dir))
        if chosen:  # 취소하면 기존 경로 유지
            var.set(str(Path(chosen)))

    def row(r, label, value, folder=True):
        tk.Label(root, text=label).grid(row=r, column=0, sticky="w", padx=8)
        var = tk.StringVar(value=str(value))
        tk.Entry(root, textvariable=var, width=70).grid(row=r, column=1, sticky="we", pady=2)
        if folder:
            tk.Button(root, text="찾아보기", command=lambda: browse(var, label)).grid(
                row=r, column=2, padx=8, pady=2)
        return var

    folders = load_folders()
    mods_v = row(0, "Mods 폴더", folders["mods"])
    tray_v = row(1, "Tray 폴더", folders["tray"])
    down_v = row(2, "다운로드 폴더", folders["down"])

    def auto_find():
        found = detect_folders()
        for key, var in (("mods", mods_v), ("tray", tray_v), ("down", down_v)):
            var.set(str(found[key]))
            state = "찾음" if found[key].is_dir() else "못 찾음 - '찾아보기'로 선택하세요"
            log(f"{state}: {found[key]}")
    name_v = row(3, "세트 이름", time.strftime("%Y-%m-%d"), folder=False)

    tk.Label(root, text="CC 링크 (목록을 통째로 붙여넣어도 됨)").grid(
        row=4, column=0, columnspan=3, sticky="w", padx=8)
    links = scrolledtext.ScrolledText(root, height=8)
    links.grid(row=5, column=0, columnspan=3, sticky="nsew", padx=8)
    output = scrolledtext.ScrolledText(root, height=12, state="disabled")
    output.grid(row=7, column=0, columnspan=3, sticky="nsew", padx=8, pady=8)
    root.columnconfigure(1, weight=1)
    root.rowconfigure(7, weight=1)
    files, worker = [], [None]

    def pick():
        chosen = filedialog.askopenfilenames(title="트레이 파일 / 압축 파일 / CC 선택")
        files.extend(Path(c) for c in chosen)
        log(f"파일 {len(chosen)}개 추가 (총 {len(files)}개)")

    def run(urls, local, mods, tray, down, name):
        def handle(f):
            log(f"처리: {f.name}")
            try:
                if not install(f, mods, tray, name, log):
                    log("  심즈 파일이 없음")
            except Exception as e:
                log(f"  ! 실패: {e}")

        for f in local:
            handle(f)
        manual = []
        before = snapshot(down)
        with tempfile.TemporaryDirectory() as tmp:
            for i, url in enumerate(urls, 1):
                if stop.is_set():
                    return
                log(f"[{i}/{len(urls)}] {url}")
                try:
                    sub = Path(tmp) / str(i)
                    sub.mkdir()
                    got = download(url, sub)
                    handle(got) if got else manual.append(url)
                except Exception as e:
                    log(f"  자동 다운로드 실패: {e}")
                    manual.append(url)
        if not manual:
            log("== 완료 ==")
            return
        log(f"== 직접 받아야 하는 링크 {len(manual)}개를 브라우저로 엽니다 ==")
        log("각 페이지에서 다운로드만 누르세요. 다 받으면 '감시 중지'를 누르세요.")
        for url in manual:
            if stop.is_set():
                return
            log(f"  열기: {url}")
            webbrowser.open(url)
            time.sleep(1.5)
        watch(down, before, stop, handle)
        log("== 감시 종료 ==")

    def start():
        if worker[0] and worker[0].is_alive():
            return messagebox.showinfo("알림", "작업 중입니다. 먼저 '감시 중지'를 누르세요.")
        urls = find_urls(links.get("1.0", "end"))
        if not urls and not files:
            return messagebox.showinfo("알림", "링크를 붙여넣거나 파일을 추가하세요.")
        mods, tray, down = Path(mods_v.get()), Path(tray_v.get()), Path(down_v.get())
        if not (mods.parent.is_dir() and tray.parent.is_dir() and down.is_dir()):
            return messagebox.showerror("폴더 확인", "Mods, Tray, 다운로드 폴더 경로를 확인하세요.")
        save_folders({"mods": mods, "tray": tray, "down": down})
        stop.clear()
        local = files[:]
        files.clear()
        worker[0] = threading.Thread(
            target=run, daemon=True,
            args=(urls, local, mods, tray, down, safe_name(name_v.get())))
        worker[0].start()

    bar = tk.Frame(root)
    bar.grid(row=6, column=0, columnspan=3, pady=6)
    for text, cmd in (("폴더 자동 찾기", auto_find), ("파일 추가", pick), ("시작", start), ("감시 중지", stop.set)):
        tk.Button(bar, text=text, command=cmd, width=14).pack(side="left", padx=4)

    def pump():
        while not messages.empty():
            output.config(state="normal")
            output.insert("end", messages.get() + "\n")
            output.see("end")
            output.config(state="disabled")
        root.after(200, pump)

    updates = queue.Queue()

    def check():
        try:
            updates.put(check_update())
        except Exception as e:  # 인터넷이 안 돼도 프로그램은 계속 사용 가능
            log(f"업데이트 확인 실패: {e}")

    def offer():
        busy = worker[0] and worker[0].is_alive()
        if updates.empty() or busy:  # 작업 중에는 작업이 끝난 뒤 묻는다
            return root.after(500, offer)
        found = updates.get()
        if not found:
            return
        version, code = found
        if not messagebox.askyesno(
                "업데이트", f"새 버전 {version}이 있습니다 (현재 {VERSION}).\n"
                "업데이트하고 다시 시작할까요?\n(입력한 링크와 추가한 파일은 지워집니다)"):
            return
        try:
            apply_update(code, __file__)
            subprocess.Popen([sys.executable, str(Path(__file__).resolve())])
        except OSError as e:
            return messagebox.showerror("업데이트 실패", str(e))
        root.destroy()

    root.title(f"심즈4 CC 정리기 {VERSION}")
    threading.Thread(target=check, daemon=True).start()
    offer()
    pump()
    root.mainloop()


if __name__ == "__main__":
    main()
