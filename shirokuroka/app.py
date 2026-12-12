# -*- coding: utf-8 -*-
"""
白黒化 — フォルダに画像を入れるだけで、白と黒の2色に自動変換するアプリ

・このフォルダ（app.py と同じ場所）に画像を入れると自動で変換
・変換結果は「出力」フォルダに「元の名前_bw.png」で保存
・スライダーで「グレーを黒にするか白にするか」を調整できる
・出力はグレーのない1bit画像（白 0/0/0 と 黒 255/255/255 のみ）
"""

import json
import os
import queue
import shutil
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path

import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox

from PIL import Image, ImageDraw, ImageOps, ImageTk

try:  # ドラッグ＆ドロップ用（無くてもアプリは動く）
    from tkinterdnd2 import COPY, DND_FILES, TkinterDnD
    HAS_DND = True
except Exception:  # pragma: no cover - 環境依存
    COPY = None
    DND_FILES = None
    TkinterDnD = None
    HAS_DND = False

Image.MAX_IMAGE_PIXELS = 200_000_000  # 異常に巨大な画像で固まらないための上限

APP_DIR = Path(__file__).resolve().parent
OUT_DIR = APP_DIR / "出力"
SETTINGS_PATH = APP_DIR / "設定.json"
LOG_PATH = APP_DIR / "エラー.log"

IMAGE_EXTS = {
    ".png", ".jpg", ".jpeg", ".jpe", ".jfif",
    ".bmp", ".gif", ".webp", ".tif", ".tiff",
}

# ---- 配色（白黒テーマ） ----------------------------------------------------
BG = "#f1f2f4"
CARD = "#ffffff"
CANVAS_BG = "#fafbfc"
INK = "#101114"
MUTED = "#7a7f89"
LINE = "#e3e5e9"
HOVER = "#edeff2"
OK_GREEN = "#16a34a"
BUSY_AMBER = "#c2760a"


# ---- ログ -----------------------------------------------------------------
def log_error(msg: str) -> None:
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except OSError:
        pass


# ---- 画像処理 -------------------------------------------------------------
def open_image(path: Path) -> Image.Image:
    with Image.open(path) as im:
        im.load()
        out = ImageOps.exif_transpose(im)
        out.load()
    return out


def flatten(im: Image.Image) -> Image.Image:
    """透過画像は白背景に合成して RGB にする"""
    if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        return bg
    if im.mode == "CMYK":
        return im.convert("RGB")
    if im.mode not in ("RGB", "L"):
        return im.convert("RGB")
    return im


def make_bw(im: Image.Image, threshold: int = 128, dither: bool = False) -> Image.Image:
    """グレーを残さず、白(255)と黒(0)だけの 1bit 画像を返す"""
    im = flatten(im)
    g = im.convert("L")
    if dither:
        return g.convert("1", dither=Image.Dither.FLOYDSTEINBERG)
    lut = [255 if v >= threshold else 0 for v in range(256)]
    return g.point(lut, mode="L").convert("1", dither=Image.Dither.NONE)


def output_path_for(src: Path) -> Path:
    return OUT_DIR / (src.stem + "_bw.png")


def save_bw(bw: Image.Image, dest: Path) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    bw.save(tmp, format="PNG", optimize=True)
    os.replace(tmp, dest)


# ---- 設定 -----------------------------------------------------------------
def load_settings() -> dict:
    try:
        return json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_settings(threshold: int, dither: bool) -> None:
    try:
        SETTINGS_PATH.write_text(
            json.dumps({"threshold": threshold, "dither": dither},
                       ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        log_error("設定を保存できませんでした\n" + traceback.format_exc())


# ---- カスタム部品 ---------------------------------------------------------
class Button(tk.Label):
    """フラットなボタン（ホバー付き）"""

    def __init__(self, master, text, command=None, primary=False,
                 font=None, padx=14, pady=7, **kw):
        self.base = INK if primary else CARD
        self.hover = "#2c2e33" if primary else HOVER
        self.fg = "#ffffff" if primary else INK
        self.command = command
        super().__init__(
            master, text=text, bg=self.base, fg=self.fg,
            font=font, padx=padx, pady=pady, bd=0, cursor="hand2",
            highlightthickness=1,
            highlightbackground=INK if primary else LINE,
            **kw,
        )
        self.bind("<Enter>", lambda e: self.configure(bg=self.hover))
        self.bind("<Leave>", lambda e: self.configure(bg=self.base))
        self.bind("<ButtonRelease-1>", self._click)

    def _click(self, event):
        if 0 <= event.x <= self.winfo_width() and 0 <= event.y <= self.winfo_height():
            if self.command:
                self.command()


class Slider(tk.Canvas):
    """白→黒のグラデーションが見えるしきい値スライダー"""

    def __init__(self, master, lo=0, hi=255, value=128, command=None, **kw):
        super().__init__(master, height=46, bg=CARD, bd=0,
                         highlightthickness=0, cursor="hand2", **kw)
        self.lo, self.hi = lo, hi
        self.value = int(value)
        self.command = command
        self._photo = None
        self._track_w = 0
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Button-1>", self._press)
        self.bind("<B1-Motion>", self._drag)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<MouseWheel>", self._wheel)
        self.bind("<Left>", lambda e: self._step(-1))
        self.bind("<Right>", lambda e: self._step(1))
        self.bind("<Shift-Left>", lambda e: self._step(-10))
        self.bind("<Shift-Right>", lambda e: self._step(10))

    # --- 座標計算 ---
    def _geom(self):
        w = max(self.winfo_width(), 60)
        return 16, w - 16

    def _x_for(self, v):
        x0, x1 = self._geom()
        return x0 + (x1 - x0) * (v - self.lo) / (self.hi - self.lo)

    def _value_for(self, x):
        x0, x1 = self._geom()
        t = (x - x0) / max(x1 - x0, 1)
        t = min(1.0, max(0.0, t))
        return int(round(self.lo + t * (self.hi - self.lo)))

    # --- 描画 ---
    def _build_track(self, w, h):
        gw = max(w - 32, 2)
        grad = Image.new("L", (gw, 1))
        if gw > 1:
            grad.putdata([int(round(255 * i / (gw - 1))) for i in range(gw)])
        else:
            grad.putdata([128])
        grad = grad.resize((gw, h), Image.NEAREST).convert("RGB")
        mask = Image.new("L", (gw, h), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            [0, 0, gw - 1, h - 1], radius=max(1, h // 2), fill=255
        )
        base = Image.new("RGB", (gw, h), CARD)
        base.paste(grad, (0, 0), mask)
        ImageDraw.Draw(base).rounded_rectangle(
            [0, 0, gw - 1, h - 1], radius=max(1, h // 2),
            outline="#cfd3da", width=1
        )
        return ImageTk.PhotoImage(base)

    def _draw(self):
        w, h = self.winfo_width(), self.winfo_height()
        if w < 60 or h < 16:
            return
        self.delete("all")
        th = 12
        y = h / 2 - 3
        if self._photo is None or self._track_w != w:
            self._photo = self._build_track(w, th)
            self._track_w = w
        self.create_image(16, y, image=self._photo, anchor="w")

        x = self._x_for(self.value)
        r = 10
        # 影
        self.create_oval(x - r + 1, y - r + 2, x + r + 1, y + r + 2,
                         fill="#d7dae0", outline="")
        # つまみ
        self.create_oval(x - r, y - r, x + r, y + r,
                         fill="#ffffff", outline=INK, width=2)

    # --- 操作 ---
    def _set_value(self, v, notify=True):
        v = max(self.lo, min(self.hi, int(round(v))))
        changed = v != self.value
        self.value = v
        self._draw()
        if notify and changed and self.command:
            self.command(v)

    def set(self, v):
        self._set_value(v, notify=True)

    def _step(self, delta):
        self._set_value(self.value + delta)

    def _press(self, e):
        self.focus_set()
        self._set_value(self._value_for(e.x))

    def _drag(self, e):
        self._set_value(self._value_for(e.x))

    def _release(self, e):
        self.focus_set()
        self._set_value(self._value_for(e.x))

    def _wheel(self, e):
        self._set_value(self.value + (1 if e.delta > 0 else -1))


# ---- アプリ本体 -----------------------------------------------------------
class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        settings = load_settings()
        self.threshold = int(settings.get("threshold", 128))
        self.dither = bool(settings.get("dither", False))

        self.files: dict[Path, tuple] = {}
        self.attempts: dict[Path, tuple] = {}
        self.bad_files: set[str] = set()
        self.order: list[Path] = []
        self.selected: Path | None = None
        self._preview_cache: dict[Path, tuple] = {}

        self.stop_flag = threading.Event()
        self.req_q: queue.Queue = queue.Queue()
        self.ui_q: queue.Queue = queue.Queue()
        self._busy = False

        self._preview_job = None
        self._save_job = None
        self._resize_job = None

        self.font = self._pick_font()
        self._build_ui()
        self._setup_dnd()
        self._start_worker()
        self.root.after(80, self._poll)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---- フォント ----
    def _pick_font(self) -> str:
        try:
            families = set(tkfont.families(self.root))
        except tk.TclError:
            families = set()
        for name in ("Yu Gothic UI", "Meiryo UI", "Hiragino Sans", "Segoe UI"):
            if name in families:
                return name
        return "TkDefaultFont"

    # ---- UI 構築 ----
    def _build_ui(self):
        r = self.root
        f = self.font
        r.title("白黒化")
        sw, sh = r.winfo_screenwidth(), r.winfo_screenheight()
        w = max(760, min(1060, sw - 120))
        h = max(560, min(740, sh - 120))
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2 - 24)
        r.geometry(f"{w}x{h}+{x}+{y}")
        r.minsize(760, 560)
        r.configure(bg=BG)

        # ヘッダー
        header = tk.Frame(r, bg=BG)
        header.pack(fill="x", padx=24, pady=(18, 4))

        titles = tk.Frame(header, bg=BG)
        titles.pack(side="left")
        tk.Label(titles, text="白黒化", bg=BG, fg=INK,
                 font=(f, 20, "bold")).pack(anchor="w")
        self.lbl_dir = tk.Label(
            titles,
            text=(
                f"画像をこのフォルダに入れるか、ドラッグ＆ドロップで自動変換　—　{APP_DIR}"
                if HAS_DND else
                f"画像をこのフォルダに入れると自動で変換します　—　{APP_DIR}"
            ),
            bg=BG, fg=MUTED, font=(f, 9),
        )
        self.lbl_dir.pack(anchor="w", pady=(2, 0))

        btns = tk.Frame(header, bg=BG)
        btns.pack(side="right")
        Button(btns, "画像を追加", command=self._add_images,
               font=(f, 9), padx=14, pady=7).pack(side="left", padx=(0, 8))
        Button(btns, "フォルダを開く", command=lambda: self._open_dir(APP_DIR),
               font=(f, 9), primary=True, padx=14, pady=7).pack(side="left")

        # コントロールカード
        card = tk.Frame(r, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        card.pack(fill="x", padx=24, pady=(10, 0))
        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="x", padx=18, pady=(12, 10))

        row = tk.Frame(inner, bg=CARD)
        row.pack(fill="x")
        tk.Label(row, text="しきい値", bg=CARD, fg=INK,
                 font=(f, 10, "bold")).pack(side="left")
        self.lbl_val = tk.Label(row, text=str(self.threshold), bg=CARD, fg=INK,
                                font=(f, 16, "bold"), width=4, anchor="e")
        self.lbl_val.pack(side="right")
        tk.Label(row, text="（← → キーで1ずつ）", bg=CARD, fg=MUTED,
                 font=(f, 8)).pack(side="right", padx=(0, 10))

        self.slider = Slider(inner, value=self.threshold, command=self._on_threshold)
        self.slider.pack(fill="x", pady=(4, 0))

        hint = tk.Frame(inner, bg=CARD)
        hint.pack(fill="x")
        tk.Label(hint, text="黒", bg=CARD, fg=MUTED, font=(f, 8)).pack(side="left")
        tk.Label(hint, text="この明るさより暗い部分が黒、明るい部分が白になります",
                 bg=CARD, fg=MUTED, font=(f, 8)).pack(side="left", expand=True)
        tk.Label(hint, text="白", bg=CARD, fg=MUTED, font=(f, 8)).pack(side="right")

        opts = tk.Frame(inner, bg=CARD)
        opts.pack(fill="x", pady=(8, 0))
        self.var_dither = tk.BooleanVar(value=self.dither)
        tk.Checkbutton(
            opts, text=" ディザ（網点）を使う — グラデーションを黒白の点で表現",
            variable=self.var_dither, command=self._on_toggle_dither,
            bg=CARD, fg=INK, activebackground=CARD, activeforeground=INK,
            selectcolor="#ffffff", font=(f, 9), bd=0, highlightthickness=0,
            cursor="hand2", anchor="w",
        ).pack(side="left")

        # 本体（左：一覧 / 右：プレビュー）
        body = tk.Frame(r, bg=BG)
        body.pack(fill="both", expand=True, padx=24, pady=(10, 0))
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(1, weight=1)

        left = tk.Frame(body, bg=CARD, width=248,
                        highlightbackground=LINE, highlightthickness=1)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        left.grid_propagate(False)

        lh = tk.Frame(left, bg=CARD)
        lh.pack(fill="x", padx=14, pady=(12, 6))
        tk.Label(lh, text="画像", bg=CARD, fg=INK,
                 font=(f, 10, "bold")).pack(side="left")
        self.lbl_count = tk.Label(lh, text="0", bg=CARD, fg=MUTED, font=(f, 9))
        self.lbl_count.pack(side="right")

        self.listbox = tk.Listbox(
            left, bd=0, highlightthickness=0, bg=CARD, fg=INK,
            selectbackground=INK, selectforeground="#ffffff",
            activestyle="none", font=(f, 9), exportselection=False,
        )
        self.listbox.pack(fill="both", expand=True, padx=(10, 8), pady=(0, 2))
        self.listbox.bind("<<ListboxSelect>>", self._on_select)

        tk.Label(left, text="ホイールでスクロール", bg=CARD, fg=MUTED,
                 font=(f, 8)).pack(side="bottom", pady=(0, 8))

        right = tk.Frame(body, bg=BG)
        right.grid(row=0, column=1, sticky="nsew")
        right.grid_rowconfigure(0, weight=1)
        right.grid_columnconfigure(0, weight=1)
        right.grid_columnconfigure(1, weight=1)

        self.cv_before = self._preview_card(right, 0, "元の画像")
        self.cv_after = self._preview_card(right, 1, "白黒（出力）", ratio=True)

        # ステータスバー
        bar = tk.Frame(r, bg=BG)
        bar.pack(fill="x", padx=26, pady=(8, 14))
        self.lbl_status = tk.Label(bar, text="● 監視中", bg=BG, fg=OK_GREEN,
                                   font=(f, 9))
        self.lbl_status.pack(side="left")
        self.lbl_info = tk.Label(bar, text="", bg=BG, fg=MUTED, font=(f, 9))
        self.lbl_info.pack(side="left", padx=(8, 0))
        Button(bar, "出力フォルダを開く", command=lambda: self._open_dir(OUT_DIR),
               font=(f, 8), padx=10, pady=5).pack(side="right")
        Button(bar, "HTML版を開く", command=self._open_html,
               font=(f, 8), padx=10, pady=5).pack(side="right", padx=(0, 8))

        self._update_status()

    def _preview_card(self, parent, col, title, ratio=False):
        f = self.font
        frame = tk.Frame(parent, bg=CARD, highlightbackground=LINE,
                         highlightthickness=1)
        frame.grid(row=0, column=col, sticky="nsew",
                   padx=(0, 12) if col == 1 else (0, 0))
        frame.grid_rowconfigure(1, weight=1)
        frame.grid_columnconfigure(0, weight=1)

        hdr = tk.Frame(frame, bg=CARD)
        hdr.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 0))
        tk.Label(hdr, text=title, bg=CARD, fg=MUTED,
                 font=(f, 9, "bold")).pack(side="left")
        if ratio:
            self.lbl_ratio = tk.Label(hdr, text="", bg=CARD, fg=MUTED,
                                      font=(f, 8))
            self.lbl_ratio.pack(side="right")

        cv = tk.Canvas(frame, bg=CANVAS_BG, highlightthickness=0, bd=0)
        cv.grid(row=1, column=0, sticky="nsew", padx=8, pady=8)
        cv.bind("<Configure>", self._on_canvas_resize)
        return cv

    # ---- ワーカースレッド ----
    def _start_worker(self):
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        t = threading.Thread(target=self._worker, daemon=True)
        t.start()

    def _worker(self):
        try:
            self._scan_once()
        except Exception:
            log_error("初回スキャン失敗\n" + traceback.format_exc())

        while not self.stop_flag.is_set():
            try:
                msg = self.req_q.get(timeout=0.7)
            except queue.Empty:
                msg = None

            if msg == "stop":
                return
            try:
                if msg == "reprocess":
                    # たまっている再変換要求は最新の設定1回でまかなえる
                    try:
                        while True:
                            self.req_q.get_nowait()
                    except queue.Empty:
                        pass
                    self._reprocess_all()
                    self._scan_once()
                else:
                    self._scan_once()
            except Exception:
                log_error("処理中にエラー\n" + traceback.format_exc())
                time.sleep(0.5)

    def _scan_once(self):
        current = {}
        try:
            with os.scandir(APP_DIR) as it:
                for entry in it:
                    try:
                        if not entry.is_file():
                            continue
                        name = entry.name
                        if name.startswith((".", "~$")):
                            continue
                        if Path(name).suffix.lower() not in IMAGE_EXTS:
                            continue
                        st = entry.stat()
                        current[Path(entry.path)] = (st.st_mtime_ns, st.st_size)
                    except OSError:
                        continue
        except OSError:
            return

        for path, sig in current.items():
            if self.files.get(path) == sig:
                continue
            tried = self.attempts.get(path)
            if tried is not None and tried[0] == sig and tried[1] >= 3:
                continue  # 読めないファイルはこれ以上くり返さない
            dest = self._convert(path)
            if dest is None:
                tries = tried[1] + 1 if tried is not None and tried[0] == sig else 1
                self.attempts[path] = (sig, tries)
                if tries >= 3:
                    self.ui_q.put(("bad", str(path)))
                continue  # 次回もう一度試す（コピー中の可能性）
            self.attempts.pop(path, None)
            self.files[path] = sig
            self.ui_q.put(("add", str(path), str(dest)))

        for path in [p for p in list(self.files) if p not in current]:
            del self.files[path]
            self.attempts.pop(path, None)
            self.ui_q.put(("remove", str(path)))

    def _convert(self, path: Path):
        try:
            im = open_image(path)
            try:
                bw = make_bw(im, self.threshold, self.dither)
            finally:
                im.close()
            try:
                dest = output_path_for(path)
                save_bw(bw, dest)
            finally:
                bw.close()
            return dest
        except Exception:
            log_error(f"変換できませんでした: {path}\n" + traceback.format_exc())
            return None

    def _reprocess_all(self):
        self.ui_q.put(("busy", True))
        try:
            for path in list(self.files):
                if not path.exists():
                    continue
                dest = self._convert(path)
                if dest is not None:
                    self.ui_q.put(("refresh", str(path)))
        finally:
            self.ui_q.put(("busy", False))

    # ---- UI 側のイベント処理 ----
    def _poll(self):
        try:
            while True:
                self._handle(self.ui_q.get_nowait())
        except queue.Empty:
            pass
        if not self.stop_flag.is_set():
            self.root.after(80, self._poll)

    def _handle(self, msg):
        kind = msg[0]
        if kind == "add":
            path = Path(msg[1])
            if path not in self.order:
                self.order.append(path)
                self.listbox.insert("end", "  " + path.name)
                self.lbl_count.configure(text=str(len(self.order)))
            self._update_status()
            self._select(path)
            self._render_preview()
        elif kind == "remove":
            path = Path(msg[1])
            if path in self.order:
                idx = self.order.index(path)
                self.order.remove(path)
                self._preview_cache.pop(path, None)
                self.listbox.delete(idx)
                self.lbl_count.configure(text=str(len(self.order)))
                if self.selected == path:
                    self.selected = None
                    if self.order:
                        self._select(self.order[min(idx, len(self.order) - 1)])
                    else:
                        self._render_preview()
            self._update_status()
        elif kind == "refresh":
            if self.selected is not None and str(self.selected) == msg[1]:
                self._render_preview()
        elif kind == "bad":
            self.bad_files.add(msg[1])
            self._update_status()
        elif kind == "busy":
            self._busy = bool(msg[1])
            self._update_status()

    def _update_status(self):
        n = len(self.order)
        if self._busy:
            self.lbl_status.configure(text="● 変換中…", fg=BUSY_AMBER)
            self.lbl_info.configure(text="しきい値を反映しています")
        else:
            self.lbl_status.configure(text="● 監視中", fg=OK_GREEN)
            if self.bad_files:
                name = sorted(self.bad_files)[0]
                self.lbl_info.configure(
                    text=f"⚠ 読み込めない画像があります: {name}（形式を確認してください）"
                )
            elif n:
                self.lbl_info.configure(
                    text=f"{n}枚を変換済み ・ 保存先: 出力フォルダ"
                )
            else:
                self.lbl_info.configure(
                    text="フォルダに画像を入れると自動で変換します"
                )

    def _select(self, path: Path):
        if path not in self.order:
            return
        idx = self.order.index(path)
        self.listbox.selection_clear(0, "end")
        self.listbox.selection_set(idx)
        self.listbox.activate(idx)
        self.listbox.see(idx)
        self.selected = path

    def _on_select(self, _event=None):
        sel = self.listbox.curselection()
        if not sel:
            return
        idx = sel[0]
        if idx < len(self.order):
            self.selected = self.order[idx]
            self._render_preview()

    def _on_canvas_resize(self, _event):
        if self._resize_job is not None:
            try:
                self.root.after_cancel(self._resize_job)
            except tk.TclError:
                pass
        self._resize_job = self.root.after(120, self._resize_done)

    def _resize_done(self):
        self._resize_job = None
        self._render_preview()

    # ---- プレビュー ----
    def _preview_source(self, path: Path):
        try:
            sig = path.stat().st_mtime_ns
        except OSError:
            return None
        hit = self._preview_cache.get(path)
        if hit is not None and hit[0] == sig:
            return hit[1]
        try:
            im = open_image(path)
            im.thumbnail((1200, 1200), Image.LANCZOS)
            im = flatten(im).convert("RGB")
        except Exception:
            log_error(f"プレビューできませんでした: {path}\n" + traceback.format_exc())
            return None
        if len(self._preview_cache) > 40:
            self._preview_cache.clear()
        self._preview_cache[path] = (sig, im)
        return im

    def _render_preview(self):
        self._preview_job = None
        if self.selected is None:
            self._draw_empty(self.cv_before,
                             "画像ファイルをフォルダに入れると\nここに表示されます")
            self._draw_empty(self.cv_after, "白黒に変換した結果")
            self.lbl_ratio.configure(text="")
            return

        if self.cv_before.winfo_width() < 40:
            self._preview_job = self.root.after(120, self._render_preview)
            return

        src = self._preview_source(self.selected)
        if src is None:
            self._draw_empty(self.cv_before, "読み込めませんでした")
            self._draw_empty(self.cv_after, "")
            return

        self._draw_image(self.cv_before, src)
        bw = make_bw(src, self.threshold, self.dither)
        self._draw_image(self.cv_after, bw)

        hist = bw.convert("L").histogram()
        total = bw.width * bw.height
        black = hist[0]
        pct = (black / total * 100) if total else 0
        self.lbl_ratio.configure(text=f"黒 {pct:.0f}% / 白 {100 - pct:.0f}%")

    def _draw_empty(self, canvas, text):
        canvas.delete("all")
        w, h = canvas.winfo_width(), canvas.winfo_height()
        if w < 10 or h < 10:
            return
        if text:
            canvas.create_text(w / 2, h / 2, text=text, fill=MUTED,
                               font=(self.font, 9), justify="center")

    def _draw_image(self, canvas, im):
        canvas.delete("all")
        w, h = canvas.winfo_width(), canvas.winfo_height()
        if w < 20 or h < 20:
            return
        pad = 10
        avail_w, avail_h = w - pad * 2, h - pad * 2
        scale = min(avail_w / im.width, avail_h / im.height, 1.0)
        if scale < 1.0:
            size = (max(1, int(im.width * scale)), max(1, int(im.height * scale)))
            disp = im.resize(size, Image.LANCZOS)
        else:
            disp = im
        if disp.mode == "1":
            disp = disp.convert("L")
        photo = ImageTk.PhotoImage(disp)
        canvas._photo = photo  # 参照保持
        cx, cy = w / 2, h / 2
        canvas.create_image(cx, cy, image=photo)
        hw, hh = disp.width / 2, disp.height / 2
        canvas.create_rectangle(cx - hw - 0.5, cy - hh - 0.5,
                                cx + hw + 0.5, cy + hh + 0.5,
                                outline="#d9dce1")

    # ---- 操作 ----
    def _on_threshold(self, value: int):
        self.threshold = int(value)
        self.lbl_val.configure(text=str(self.threshold))
        if self._preview_job is not None:
            try:
                self.root.after_cancel(self._preview_job)
            except tk.TclError:
                pass
        self._preview_job = self.root.after(25, self._render_preview)

        if self._save_job is not None:
            try:
                self.root.after_cancel(self._save_job)
            except tk.TclError:
                pass
        self._save_job = self.root.after(400, self._apply_threshold)

    def _apply_threshold(self):
        self._save_job = None
        save_settings(self.threshold, self.dither)
        if self.order:
            self.req_q.put("reprocess")

    def _on_toggle_dither(self):
        self.dither = bool(self.var_dither.get())
        self._apply_threshold()
        self._render_preview()

    # ---- ドラッグ＆ドロップ ----
    def _setup_dnd(self) -> None:
        if not HAS_DND:
            return

        def register(widget) -> None:
            try:
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<Drop>>", self._on_drop)
            except Exception:
                pass
            for child in widget.winfo_children():
                register(child)

        register(self.root)

    def _paths_from_drop(self, data: str) -> list[Path]:
        try:
            parts = self.root.tk.splitlist(data)
        except tk.TclError:
            parts = (data,)
        paths: list[Path] = []
        for part in parts:
            s = str(part).strip()
            if len(s) >= 2 and s[0] == "{" and s[-1] == "}":
                s = s[1:-1]
            if s:
                paths.append(Path(s))
        return paths

    def _on_drop(self, event):
        try:
            paths = self._paths_from_drop(event.data)
        except Exception:
            log_error("ドロップされた内容を読めませんでした\n" + traceback.format_exc())
            paths = []
        if paths:
            self._accept_dropped(paths)
        return COPY

    def _collect_dropped_images(
        self, paths: list[Path]
    ) -> tuple[list[Path], int, list[str]]:
        images: list[Path] = []
        skipped = 0
        examples: list[str] = []
        limit = 500

        def note(name: str) -> None:
            nonlocal skipped
            skipped += 1
            if len(examples) < 2:
                examples.append(name)

        for src in paths:
            if len(images) >= limit:
                break
            try:
                if src.is_dir():
                    try:
                        for f in sorted(src.rglob("*")):
                            try:
                                if f.is_file() and f.suffix.lower() in IMAGE_EXTS:
                                    images.append(f)
                                    if len(images) >= limit:
                                        break
                                elif f.is_file():
                                    note(f.name)
                            except OSError:
                                note(f.name)
                    except OSError:
                        note(src.name + "（中身を読めません）")
                elif src.is_file():
                    if src.suffix.lower() in IMAGE_EXTS:
                        images.append(src)
                    else:
                        note(src.name)
                else:
                    note(src.name)
            except OSError:
                note(src.name)
        return images, skipped, examples

    def _copy_into_app_dir(self, src: Path) -> bool:
        if src.parent == APP_DIR:
            return True
        try:
            dest = APP_DIR / src.name
            n = 1
            while dest.exists():
                dest = APP_DIR / f"{src.stem} ({n}){src.suffix}"
                n += 1
            shutil.copy2(src, dest)
            return True
        except OSError:
            log_error(f"追加できませんでした: {src}\n" + traceback.format_exc())
            return False

    def _accept_dropped(self, paths: list[Path]) -> None:
        try:
            images, skipped, examples = self._collect_dropped_images(paths)
        except Exception:
            log_error("ドロップされた画像を調べられませんでした\n" + traceback.format_exc())
            images, skipped, examples = [], len(paths), []

        if not images:
            extra = f"（例: {examples[0]}）" if examples else ""
            self.lbl_info.configure(
                text=f"⚠ 画像が見つかりません{extra} — PNG / JPEG / WebP / BMP / GIF をドロップしてください"
            )
            self.root.after(5000, self._update_status)
            return

        added = 0
        failed = 0
        for src in images:
            if self._copy_into_app_dir(src):
                added += 1
            else:
                failed += 1

        self.req_q.put("scan")
        parts = []
        if added:
            parts.append(f"＋{added}枚を追加しました")
        if skipped:
            ex = f"（{examples[0]} など）" if examples else ""
            parts.append(f"画像以外の{skipped}件は無視しました{ex}")
        if failed:
            parts.append(f"⚠ {failed}枚は追加できませんでした")
        self.lbl_info.configure(text=" / ".join(parts) or "画像を追加しました")
        self.root.after(5000, self._update_status)

    def _add_images(self):
        paths = filedialog.askopenfilenames(
            title="追加する画像を選ぶ",
            filetypes=[
                ("画像ファイル", "*.png *.jpg *.jpeg *.bmp *.gif *.webp *.tif *.tiff"),
                ("すべてのファイル", "*.*"),
            ],
        )
        for s in paths:
            src = Path(s)
            if src.parent == APP_DIR:
                continue
            self._copy_into_app_dir(src)
        if paths:
            self.req_q.put("scan")

    def _open_dir(self, path: Path):
        try:
            path.mkdir(parents=True, exist_ok=True)
            os.startfile(str(path))
        except Exception:
            log_error("フォルダを開けませんでした\n" + traceback.format_exc())

    def _open_html(self):
        html = APP_DIR / "index.html"
        if not html.exists():
            messagebox.showinfo("白黒化", "index.html が見つかりません。")
            return
        try:
            webbrowser.open(html.as_uri())
        except Exception:
            log_error("HTML版を開けませんでした\n" + traceback.format_exc())

    def _on_close(self):
        self.stop_flag.set()
        save_settings(self.threshold, self.dither)
        try:
            self.req_q.put_nowait("stop")
        except Exception:
            pass
        self.root.destroy()


def make_icon() -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([3, 3, 61, 61], radius=15, fill=INK)
    d.ellipse([16, 16, 48, 48], fill="#ffffff")
    d.pieslice([16, 16, 48, 48], 90, 270, fill=INK)
    return img


def main():
    global HAS_DND
    try:
        if HAS_DND:
            try:
                root = TkinterDnD.Tk()
            except Exception:
                log_error("ドラッグ＆ドロップを初期化できませんでした（D&Dなしで起動）\n"
                          + traceback.format_exc())
                HAS_DND = False
                root = tk.Tk()
        else:
            root = tk.Tk()
    except Exception:
        log_error("Tk を起動できません\n" + traceback.format_exc())
        return
    try:
        app_icon = ImageTk.PhotoImage(make_icon())
        root.iconphoto(True, app_icon)
        app = App(root)
        root._icon_ref = app_icon  # 参照保持
        root.mainloop()
        _ = app
    except Exception:
        log_error("起動中にエラー\n" + traceback.format_exc())
        try:
            messagebox.showerror(
                "白黒化",
                "起動中にエラーが発生しました。\n「エラー.log」を確認してください。",
            )
        except Exception:
            pass


if __name__ == "__main__":
    main()

