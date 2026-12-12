"""Load documents and resample only the visible part of a zoomed page."""
from concurrent.futures import ThreadPoolExecutor
import tkinter as tk

from PIL import Image, ImageTk


class PreviewCanvas(tk.Canvas):
    def __init__(self, parent):
        super().__init__(parent, background="#e4ebef", highlightthickness=0)
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.request = None
        self.load_future = None
        self.paint_future = None
        self.paint_key = None
        self.displayed = None
        self.source = None
        self.zoom = 1
        self.fit_page = True
        self.photo = None
        self.tile = self.create_image(0, 0, anchor="nw")
        self.message = self.create_text(16, 16, anchor="nw", fill="#495e69",
                                        font=("Microsoft YaHei UI", 10))
        self.tick = None
        self.region = None
        self.bind("<Configure>", lambda event: self.schedule())

    def load(self, key, reader, ready, placeholder):
        if key is not None and key == self.request:
            return
        self.request = key
        if self.load_future is not None:
            self.load_future.cancel()
        self.load_future = None
        self.source = self.photo = self.displayed = None
        self.itemconfigure(self.tile, image="")
        self.itemconfigure(self.message, text=placeholder)
        self.xview_moveto(0)
        self.yview_moveto(0)
        if reader:
            self.ready = ready
            self.load_future = self.pool.submit(reader)
        else:
            ready(None, 0, "")
        self.schedule()

    def schedule(self):
        if self.tick is None:
            self.tick = self.after(12, self.update_tile)

    def update_tile(self):
        self.tick = None
        if self.load_future is not None:
            if not self.load_future.done():
                self.schedule()
                return
            future, self.load_future = self.load_future, None
            try:
                self.source, pages = future.result()
            except Exception as exc:
                self.request = None  # Allow a retry of the same page.
                self.itemconfigure(self.message, text=f"无法读取预览：{exc}")
                self.ready(None, 0, str(exc))
            else:
                self.itemconfigure(self.message, text="")
                self.ready(self.source, pages, "")
        width, height = self.winfo_width(), self.winfo_height()
        if self.source is None:
            self.configure_region((0, 0, width, height))
            return
        source = self.source
        scale = max(1, width - 24) / source.width
        if self.fit_page:
            scale = min(scale, max(1, height - 24) / source.height)
        scale *= self.zoom
        w, h = max(1, round(source.width * scale)), max(1, round(source.height * scale))
        x = max(12, (width - w) // 2)
        self.configure_region((0, 0, max(width, w + 24), max(height, h + 24)))
        left = max(0, min(w - 1, int(self.canvasx(0)) - x))
        top = max(0, min(h - 1, int(self.canvasy(0)) - 12))
        right, bottom = min(w, left + width), min(h, top + height)
        key = (self.request, w, h, left, top, right, bottom)
        if self.paint_future is not None:
            if not self.paint_future.done():
                self.schedule()
                return
            result = self.paint_future.result()
            self.paint_future = None
            if self.paint_key == key:
                self.photo = ImageTk.PhotoImage(result, master=self)
                self.itemconfigure(self.tile, image=self.photo)
                self.displayed = key
        if self.displayed == key:
            self.coords(self.tile, x + left, 12 + top)
            return
        box = (left * source.width / w, top * source.height / h,
               right * source.width / w, bottom * source.height / h)
        self.paint_key = key
        self.paint_future = self.pool.submit(source.resize, (right - left, bottom - top),
                                             Image.Resampling.LANCZOS, box)
        self.schedule()

    def configure_region(self, region):
        if self.region != region:
            self.region = region
            self.configure(scrollregion=region)

    def destroy(self):
        if self.tick is not None:
            self.after_cancel(self.tick)
        self.pool.shutdown(wait=False, cancel_futures=True)
        super().destroy()
