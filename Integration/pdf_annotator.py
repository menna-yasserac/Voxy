#!/usr/bin/env python3
"""Lightweight PDF Pen & Highlighter Annotator for Voxy.

Uses ``pdftoppm`` + ``Pillow`` + ``Tkinter`` so lecturers/users can open a PDF
inside Home, scroll naturally, draw freehand pen/highlighter annotations with
selectable colors, and save the annotated PDF. Also polls an IPC JSON file so
voice commands can switch colors/tools, undo, clear, save, or close live.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from PIL import Image, ImageDraw

PEN_COLORS = {
    "red": "#E11D48",
    "blue": "#2563EB",
    "green": "#16A34A",
    "black": "#111827",
    "yellow": "#FACC15",
    "orange": "#F97316",
    "purple": "#9333EA",
    "pink": "#EC4899",
}

COLOR_ALIASES = {
    "احمر": "red", "أحمر": "red",
    "ازرق": "blue", "أزرق": "blue",
    "اخضر": "green", "أخضر": "green",
    "اسود": "black", "أسود": "black",
    "اصفر": "yellow", "أصفر": "yellow",
    "برتقالي": "orange", "اورنج": "orange",
    "بنفسجي": "purple", "موف": "purple",
    "وردي": "pink", "بمبي": "pink", "بينك": "pink",
}


def normalize_pen_color(color_name, default="red"):
    """Normalize English/Arabic/hex pen colors into a valid color key or hex."""
    raw = str(color_name or "").strip()
    if not raw:
        return default
    low = raw.casefold()
    if low in PEN_COLORS:
        return low
    if low in COLOR_ALIASES:
        return COLOR_ALIASES[low]
    if raw.startswith("#") and len(raw) in (4, 7):
        return raw
    return default


def color_hex(color_name, default="red"):
    key = normalize_pen_color(color_name, default=default)
    return PEN_COLORS.get(key, key)


def render_pdf_pages(pdf_path: Path, out_dir: Path, dpi: int = 140) -> list[Path]:
    """Render PDF pages to PNG files using pdftoppm."""
    pdftoppm = shutil.which("pdftoppm")
    if not pdftoppm:
        raise RuntimeError("pdftoppm is not installed (install poppler-utils).")
    prefix = out_dir / "page"
    res = subprocess.run(
        [pdftoppm, "-png", "-r", str(dpi), str(pdf_path), str(prefix)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or "pdftoppm failed to render PDF.")
    pages = sorted(out_dir.glob("page-*.png"))
    if not pages:
        raise RuntimeError("No pages rendered from PDF.")
    return pages


def export_annotated_pdf(page_images: list[Path], strokes_by_page: dict[int, list[dict]], output_pdf: Path) -> Path:
    """Composite freehand pen/highlighter strokes onto rendered pages and save as PDF."""
    rendered = []
    for idx, img_path in enumerate(page_images):
        base = Image.open(img_path).convert("RGBA")
        overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        for stroke in strokes_by_page.get(idx, []):
            pts = stroke.get("points") or []
            if len(pts) < 2:
                continue
            hex_c = color_hex(stroke.get("color", "red"))
            mode = stroke.get("mode", "pen")
            width = int(stroke.get("width", 18 if mode == "highlighter" else 4))
            alpha = 95 if mode == "highlighter" else 255
            rgb = tuple(int(hex_c.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
            rgba = rgb + (alpha,)
            flat = [tuple(p) for p in pts]
            draw.line(flat, fill=rgba, width=width, joint="curve")
        merged = Image.alpha_composite(base, overlay).convert("RGB")
        rendered.append(merged)

    if not rendered:
        raise RuntimeError("No rendered pages available to save.")

    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    rendered[0].save(
        str(output_pdf),
        "PDF",
        resolution=140.0,
        save_all=True,
        append_images=rendered[1:],
    )
    return output_pdf


def write_annotator_command(cmd_file: Path, payload: dict):
    """Write a timestamped command JSON for a running PDF annotator window."""
    cmd_file.parent.mkdir(parents=True, exist_ok=True)
    data = dict(payload)
    data["ts"] = time.time()
    cmd_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def run_annotator(pdf_path: Path, initial_color="red", initial_mode="pen", cmd_file: Path | None = None):
    import tkinter as tk
    from tkinter import messagebox
    from PIL import ImageTk

    pdf_path = Path(pdf_path).resolve()
    tmp_dir = Path(tempfile.mkdtemp(prefix="voxy_pdf_"))
    try:
        page_paths = render_pdf_pages(pdf_path, tmp_dir)
    except Exception as err:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise err

    root = tk.Tk()
    root.title(f"Voxy PDF Annotator - {pdf_path.name}")
    root.geometry("1020x760")
    root.configure(bg="#18181B")

    state = {
        "color": normalize_pen_color(initial_color, "red"),
        "mode": initial_mode if initial_mode in ("pen", "highlighter") else "pen",
        "strokes": {},          # page_idx -> list of stroke dicts
        "history": [],          # stack of (page_idx, stroke_dict, canvas_item_ids)
        "active_stroke": None,
        "last_cmd_ts": 0.0,
        "page_offsets": [],     # list of (y_start, y_end, width, height)
        "photo_refs": [],
    }

    toolbar = tk.Frame(root, bg="#27272A", pady=6, padx=10)
    toolbar.pack(fill="x")

    status_var = tk.StringVar()

    def refresh_status():
        status_var.set(f"Tool: {state['mode'].title()}  |  Color: {state['color'].title()}")

    refresh_status()

    def set_tool(mode):
        state["mode"] = mode if mode in ("pen", "highlighter") else "pen"
        if state["mode"] == "highlighter" and state["color"] == "black":
            state["color"] = "yellow"
        refresh_status()

    def set_color(c):
        state["color"] = normalize_pen_color(c, "red")
        refresh_status()

    tk.Button(toolbar, text="Pen", command=lambda: set_tool("pen"),
              bg="#3F3F46", fg="white", relief="flat", padx=10, pady=4).pack(side="left", padx=3)
    tk.Button(toolbar, text="Highlighter", command=lambda: set_tool("highlighter"),
              bg="#3F3F46", fg="white", relief="flat", padx=10, pady=4).pack(side="left", padx=3)

    for cname, chex in PEN_COLORS.items():
        tk.Button(
            toolbar,
            text="  ",
            bg=chex,
            activebackground=chex,
            relief="raised",
            bd=2,
            command=lambda c=cname: set_color(c),
        ).pack(side="left", padx=2)

    canvas_frame = tk.Frame(root, bg="#18181B")
    canvas_frame.pack(fill="both", expand=True)

    vscroll = tk.Scrollbar(canvas_frame, orient="vertical")
    vscroll.pack(side="right", fill="y")
    hscroll = tk.Scrollbar(canvas_frame, orient="horizontal")
    hscroll.pack(side="bottom", fill="x")

    canvas = tk.Canvas(
        canvas_frame,
        bg="#27272A",
        yscrollcommand=vscroll.set,
        xscrollcommand=hscroll.set,
        highlightthickness=0,
    )
    canvas.pack(side="left", fill="both", expand=True)
    vscroll.configure(command=canvas.yview)
    hscroll.configure(command=canvas.xview)

    y_cursor = 16
    max_w = 0
    for idx, ppath in enumerate(page_paths):
        img = Image.open(ppath)
        photo = ImageTk.PhotoImage(img)
        state["photo_refs"].append(photo)
        canvas.create_image(16, y_cursor, anchor="nw", image=photo)
        state["page_offsets"].append((y_cursor, y_cursor + img.height, img.width, img.height))
        max_w = max(max_w, img.width + 32)
        y_cursor += img.height + 20

    canvas.configure(scrollregion=(0, 0, max_w, y_cursor))

    def _find_page(cy):
        for idx, (y0, y1, w, h) in enumerate(state["page_offsets"]):
            if y0 <= cy <= y1:
                return idx, 16, y0
        return None, 0, 0

    def undo_stroke():
        if not state["history"]:
            return
        page_idx, stroke_dict, item_ids = state["history"].pop()
        for cid in item_ids:
            canvas.delete(cid)
        lst = state["strokes"].get(page_idx, [])
        if stroke_dict in lst:
            lst.remove(stroke_dict)

    def clear_annotations():
        for _, _, item_ids in state["history"]:
            for cid in item_ids:
                canvas.delete(cid)
        state["history"].clear()
        state["strokes"].clear()

    def save_pdf(out_path=None):
        dest = Path(out_path) if out_path else pdf_path.with_name(f"{pdf_path.stem}_annotated.pdf")
        try:
            export_annotated_pdf(page_paths, state["strokes"], dest)
            status_var.set(f"Saved: {dest.name}")
        except Exception as err:
            messagebox.showerror("Save Error", str(err), parent=root)

    tk.Button(toolbar, text="Undo", command=undo_stroke,
              bg="#3F3F46", fg="white", relief="flat", padx=10, pady=4).pack(side="left", padx=(10, 3))
    tk.Button(toolbar, text="Clear", command=clear_annotations,
              bg="#3F3F46", fg="white", relief="flat", padx=10, pady=4).pack(side="left", padx=3)
    tk.Button(toolbar, text="Save PDF", command=save_pdf,
              bg="#F97316", fg="white", relief="flat", padx=12, pady=4).pack(side="left", padx=6)
    tk.Label(toolbar, textvariable=status_var, bg="#27272A", fg="#E4E4E7", padx=10).pack(side="right")

    def on_press(event):
        cx = canvas.canvasx(event.x)
        cy = canvas.canvasy(event.y)
        page_idx, ox, oy = _find_page(cy)
        if page_idx is None:
            return
        stroke = {
            "color": state["color"],
            "mode": state["mode"],
            "width": 16 if state["mode"] == "highlighter" else 3,
            "points": [(cx - ox, cy - oy)],
        }
        state["active_stroke"] = {
            "page_idx": page_idx,
            "ox": ox,
            "oy": oy,
            "last_cx": cx,
            "last_cy": cy,
            "stroke": stroke,
            "items": [],
        }

    def on_drag(event):
        act = state["active_stroke"]
        if not act:
            return
        cx = canvas.canvasx(event.x)
        cy = canvas.canvasy(event.y)
        kw = {
            "fill": color_hex(act["stroke"]["color"]),
            "width": act["stroke"]["width"],
            "capstyle": tk.ROUND,
            "smooth": True,
        }
        if act["stroke"]["mode"] == "highlighter":
            kw["stipple"] = "gray50"
        cid = canvas.create_line(act["last_cx"], act["last_cy"], cx, cy, **kw)
        act["items"].append(cid)
        act["stroke"]["points"].append((cx - act["ox"], cy - act["oy"]))
        act["last_cx"] = cx
        act["last_cy"] = cy

    def on_release(_event):
        act = state["active_stroke"]
        state["active_stroke"] = None
        if not act or len(act["stroke"]["points"]) < 2:
            return
        pidx = act["page_idx"]
        state["strokes"].setdefault(pidx, []).append(act["stroke"])
        state["history"].append((pidx, act["stroke"], act["items"]))

    canvas.bind("<ButtonPress-1>", on_press)
    canvas.bind("<B1-Motion>", on_drag)
    canvas.bind("<ButtonRelease-1>", on_release)

    # Standard Linux mouse-wheel scrolling compatibility (works with pyautogui.scroll too)
    canvas.bind_all("<Button-4>", lambda _e: canvas.yview_scroll(-3, "units"))
    canvas.bind_all("<Button-5>", lambda _e: canvas.yview_scroll(3, "units"))
    canvas.bind_all("<MouseWheel>", lambda e: canvas.yview_scroll(int(-1 * (e.delta / 120)), "units"))

    def poll_ipc():
        if cmd_file and cmd_file.exists():
            try:
                data = json.loads(cmd_file.read_text(encoding="utf-8"))
                ts = float(data.get("ts", 0.0))
                if ts > state["last_cmd_ts"]:
                    state["last_cmd_ts"] = ts
                    act = str(data.get("action") or "").lower()
                    if data.get("mode"):
                        set_tool(data["mode"])
                    if data.get("color"):
                        set_color(data["color"])
                    if act == "undo":
                        undo_stroke()
                    elif act == "clear":
                        clear_annotations()
                    elif act == "save":
                        save_pdf(data.get("output_path"))
                    elif act == "scroll":
                        amt = int(data.get("amount", 3))
                        direction = -amt if data.get("direction") == "up" else amt
                        canvas.yview_scroll(direction, "units")
                    elif act == "close":
                        on_close()
                        return
            except Exception:
                pass
        root.after(250, poll_ipc)

    def on_close():
        shutil.rmtree(tmp_dir, ignore_errors=True)
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    if cmd_file:
        root.after(250, poll_ipc)
    root.mainloop()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: pdf_annotator.py <pdf_path> [color] [mode] [cmd_file]", file=sys.stderr)
        sys.exit(1)
    p = Path(sys.argv[1])
    c = sys.argv[2] if len(sys.argv) > 2 else "red"
    m = sys.argv[3] if len(sys.argv) > 3 else "pen"
    cf = Path(sys.argv[4]) if len(sys.argv) > 4 and sys.argv[4] else None
    run_annotator(p, initial_color=c, initial_mode=m, cmd_file=cf)
