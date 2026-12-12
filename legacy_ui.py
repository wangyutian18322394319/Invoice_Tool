"""Project-based invoice organizer with a six-step desktop workflow."""
from __future__ import annotations

import copy
import ctypes
import hashlib
import json
import logging
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from functools import partial
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter import font as tkfont

from PIL import Image, ImageDraw, ImageFont, ImageTk

from preview_canvas import PreviewCanvas

from core import (
    Invoice, Item, Project, decimal, display_item_name, is_blank, is_discount_item,
    money, quantity_text,
)
from exporter import EXPORT_RULE_VERSION, export_group, safe_name
from packet import assemble_packet
from recognition import (
    Cancelled, call_api, endpoint, extract_reimbursement_pdf_text, read_xml,
    recognize_payment_record, recognize_pdf, recognize_reimbursement_pdf_image,
    unique_partial_payment_groups,
    render_page, render_payment_page,
)
import settings as preferences

APP_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
HOME_DIR = APP_DIR.parent if APP_DIR.name in ("invoice_tool", "发票整理工具") else APP_DIR


def default_template() -> Path | None:
    for candidate in (HOME_DIR / "验收单.xls", RESOURCE_DIR / "验收单.xls", APP_DIR / "_internal" / "验收单.xls"):
        if candidate.is_file():
            return candidate
    return None
STEPS = (
    "项目与导入",
    "识别明细",
    "核对明细",
    "发票分组",
    "单据预览",
    "生成文件",
)
STEP_HINTS = (
    "导入学校报销单和发票；系统按报销单上的发票号码自动归组。",
    "逐页识别 PDF 发票；XML 明细可直接读取。",
    "对照原票检查每一项、数量、金额和税额。",
    "确认报销单与发票分组，并将付款记录图片多对多关联到发票。",
    "按参考模板检查分组内容与实际打印分页。",
    "将核对完成的验收单保存到项目输出目录。",
)


class Form(tk.Toplevel):
    def __init__(self, parent, title, fields, initial, commit, multiline=(), boolean_fields=()):
        super().__init__(parent)
        self.title(title)
        self.transient(parent)
        self.resizable(True, True)
        self.inputs = {}
        self.boolean_inputs = {}
        self.columnconfigure(1, weight=1)
        for row, (key, label) in enumerate(fields):
            ttk.Label(self, text=label).grid(row=row, column=0, sticky="w", padx=16, pady=8)
            if key in boolean_fields:
                variable = tk.BooleanVar(self, value=bool(initial.get(key)))
                self.boolean_inputs[key] = variable
                widget = ttk.Checkbutton(self, variable=variable)
            elif key in multiline:
                widget = tk.Text(self, height=3, width=52, font=("Microsoft YaHei UI", 10), wrap="word")
                widget.insert("1.0", initial.get(key) or "")
            else:
                widget = ttk.Entry(self, width=52)
                widget.insert(0, str(initial.get(key) if initial.get(key) is not None else ""))
            widget.grid(row=row, column=1, sticky="ew", padx=(0, 16), pady=8)
            self.inputs[key] = widget

        def save():
            values = {
                key: (widget.get("1.0", "end-1c") if isinstance(widget, tk.Text) else widget.get()).strip()
                for key, widget in self.inputs.items()
                if key not in self.boolean_inputs
            }
            values.update({key: value.get() for key, value in self.boolean_inputs.items()})
            try:
                commit(values)
            except Exception as exc:
                messagebox.showerror("无法保存", str(exc), parent=self)
                return
            self.destroy()

        buttons = ttk.Frame(self)
        buttons.grid(row=len(fields), column=0, columnspan=2, sticky="e", padx=16, pady=16)
        ttk.Button(buttons, text="取消", command=self.destroy).pack(side="left", padx=6)
        ttk.Button(buttons, text="保存修改", command=save, style="Accent.TButton").pack(side="left")
        self.bind("<Escape>", lambda event: self.destroy())
        self.grab_set()


class App(tk.Tk):
    def __init__(self, project_path=None):
        super().__init__()
        self.title("发票整理工具")
        self.geometry("1440x940")
        self.minsize(1040, 740)
        self.state("zoomed")
        self.configure(background="#f4f6f5")
        self.data_dir = Path(os.environ.get("LOCALAPPDATA", str(APP_DIR))) / "InvoiceOrganizer"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_path = self.data_dir / "settings.json"
        self.recent_path = self.data_dir / "recent_projects.json"
        self.settings = preferences.load(self.settings_path)
        legacy_settings = APP_DIR / "data" / "settings.json"
        if not self.settings_path.exists() and legacy_settings.is_file():
            self.settings = preferences.load(legacy_settings)
        self.project: Project | None = None
        self.busy = False
        self.cancel = threading.Event()
        self.events = queue.Queue()
        self.selected_id: str | None = None
        self.current_step = 1
        self.dirty = False
        self.page = 0
        self.page_count = 0
        self.preview_image = None
        self.payment_preview_image = None
        self.payment_preview_page = 0
        self.payment_preview_pages = 0
        self.payment_preview_record_id = ""
        self.payment_preview_zoom = 1.0
        self.linked_invoice_preview_zoom = 1.0
        self.linked_invoice_preview_image = None
        self.linked_invoice_preview_page = 0
        self.linked_invoice_preview_pages = 0
        self.linked_invoice_preview_id = ""
        self.zoom = 1.0
        self.view_mode = tk.StringVar(value="适合宽度")
        self.selected_group = tk.StringVar()
        self.invoice_tree: ttk.Treeview | None = None
        self.form_tree: ttk.Treeview | None = None
        self.payment_tree: ttk.Treeview | None = None
        self.detail_tree: ttk.Treeview | None = None
        self.stage_body: ttk.Frame | None = None
        self.nav_buttons = []
        self.nav_motion = None
        self.resize_timer = None
        self.log_messages = []
        self._closing = False
        self._close_after_task = False
        self.setup_style()
        self.build_shell()
        self._review_narrow = None
        self.bind("<Configure>", self.on_resize, add="+")
        self.protocol("WM_DELETE_WINDOW", self.close)
        self._poll_after_id = self.after(100, self.poll)
        if project_path:
            self.open_project(Path(project_path))
        else:
            self.show_home()

    def setup_style(self):
        self.option_add("*Font", ("Microsoft YaHei UI", 10))
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure(".", font=("Microsoft YaHei UI", 10), background="#f4f6f5", foreground="#1f2927")
        style.configure("TFrame", background="#f4f6f5")
        style.configure("TLabel", background="#f4f6f5", foreground="#1f2927")
        style.configure("TButton", padding=(11, 7), background="#ffffff", bordercolor="#cbd3cf")
        style.map("TButton", background=[("active", "#eaf0ed"), ("disabled", "#e8ecea")])
        style.configure("Accent.TButton", background="#176c53", foreground="#ffffff", bordercolor="#176c53")
        style.map("Accent.TButton", background=[("active", "#125941"), ("disabled", "#91ada2")])
        style.configure("Danger.TButton", foreground="#9a3929")
        style.configure("Treeview", rowheight=34, background="#ffffff", fieldbackground="#ffffff",
                        foreground="#1f2927", borderwidth=0)
        style.configure("Treeview.Heading", background="#e8edeb", foreground="#25322e", padding=(9, 9),
                        font=("Microsoft YaHei UI", 10, "bold"))
        style.map("Treeview", background=[("selected", "#d7ebe2")], foreground=[("selected", "#144a39")])
        style.configure("Rail.TFrame", background="#19333c")
        style.configure("Rail.TLabel", background="#19333c", foreground="#b5ced2")
        style.configure("RailTitle.TLabel", background="#19333c", foreground="#f4faf9",
                        font=("Microsoft YaHei UI", 11, "bold"))
        style.configure("Nav.TButton", anchor="w", padding=(12, 9), background="#19333c",
                        borderwidth=0, relief="flat", foreground="#e3efed")
        style.map("Nav.TButton", background=[("active", "#294952")],
                  foreground=[("disabled", "#9ab1b5")])
        style.configure("Active.Nav.TButton", foreground="#ffffff", background="#345b62",
                        font=("Microsoft YaHei UI", 10, "bold"))
        style.map("Active.Nav.TButton", background=[("active", "#39636a")])
        style.configure("Paper.TFrame", background="#ffffff")
        style.configure("Paper.TLabel", background="#ffffff", foreground="#203e44")
        style.configure("Title.TLabel", background="#ffffff", font=("Microsoft YaHei UI", 15, "bold"))
        style.configure("StepTitle.TLabel", foreground="#203e44", font=("Microsoft YaHei UI", 18, "bold"))
        style.configure("TNotebook.Tab", padding=(13, 7))
        style.configure("Horizontal.TProgressbar", background="#238877", troughcolor="#dae5e5")

    def build_shell(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        top = ttk.Frame(self, style="Paper.TFrame", padding=(18, 9, 18, 9))
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(1, weight=1)
        brand = ttk.Frame(top, style="Paper.TFrame")
        brand.grid(row=0, column=0, rowspan=2, sticky="w", padx=(0, 28))
        mark = tk.Canvas(brand, width=38, height=38, highlightthickness=0, background="#176c60")
        mark.pack(side="left", padx=(0, 10))
        mark.create_polygon(10, 7, 28, 7, 28, 31, 25, 29, 22, 31, 19, 29, 16, 31, 13, 29, 10, 31,
                            fill="#ffffff")
        for y, end in ((13, 24), (17, 21), (22, 24)):
            mark.create_line(14, y, end, y, fill="#176c60", width=2)
        ttk.Label(brand, text="发票整理", style="Title.TLabel").pack(side="left")
        self.project_title = tk.StringVar(value="未打开项目")
        ttk.Label(top, textvariable=self.project_title, style="Paper.TLabel", font=("Microsoft YaHei UI", 11, "bold")).grid(
            row=0, column=1, sticky="w")
        self.autosave_label = tk.StringVar(value="选择或新建一个报销项目")
        ttk.Label(top, textvariable=self.autosave_label, style="Paper.TLabel", foreground="#596760").grid(
            row=1, column=1, sticky="w", pady=(3, 0))
        actions = ttk.Frame(top, style="Paper.TFrame")
        actions.grid(row=0, column=2, rowspan=2, sticky="e")
        ttk.Button(actions, text="项目 ▾", command=self.project_menu).pack(side="left", padx=3)
        self.template_button = ttk.Button(actions, text="模板", command=self.choose_template, state="disabled")
        self.template_button.pack(side="left", padx=3)
        ttk.Button(actions, text="API 设置", command=self.api_dialog).pack(side="left", padx=3)
        self.shell = ttk.Frame(self)
        self.shell.grid(row=1, column=0, sticky="nsew")
        self.shell.columnconfigure(1, weight=1)
        self.shell.rowconfigure(0, weight=1)
        self.sidebar = ttk.Frame(self.shell, width=210, padding=(12, 20, 12, 12), style="Rail.TFrame")
        self.sidebar.grid(row=0, column=0, sticky="ns")
        self.sidebar.pack_propagate(False)
        ttk.Label(self.sidebar, text="项目流程", style="RailTitle.TLabel").pack(
            anchor="w", padx=8, pady=(2, 10))
        self.nav_area = ttk.Frame(self.sidebar, style="Rail.TFrame")
        self.nav_area.pack(fill="x")
        for index, title in enumerate(STEPS, 1):
            button = ttk.Button(self.nav_area, text=title, style="Nav.TButton",
                                command=lambda target=index: self.go_step(target))
            button.pack(fill="x", padx=(6, 0), pady=2)
            self.nav_buttons.append(button)
        self.nav_cursor = tk.Frame(self.nav_area, background="#83e2c9", width=3, height=20)
        ttk.Separator(self.sidebar).pack(fill="x", padx=8, pady=16)
        self.sidebar_summary = tk.StringVar(value="")
        ttk.Label(self.sidebar, textvariable=self.sidebar_summary, wraplength=180,
                  style="Rail.TLabel", justify="left").pack(anchor="w", padx=8)
        self.workspace = ttk.Frame(self.shell, padding=(8, 6, 18, 0))
        self.workspace.grid(row=0, column=1, sticky="nsew")
        self.workspace.columnconfigure(0, weight=1)
        self.workspace.rowconfigure(1, weight=1)
        self.status = tk.StringVar(value="就绪")
        self.progress = ttk.Progressbar(self, mode="indeterminate", length=140)
        self.status_bar = ttk.Frame(self, padding=(20, 7))
        self.status_bar.grid(row=2, column=0, sticky="ew")
        self.status_bar.columnconfigure(0, weight=1)
        ttk.Label(self.status_bar, textvariable=self.status, foreground="#53615b").grid(row=0, column=0, sticky="w")
        self.progress.grid(in_=self.status_bar, row=0, column=1, sticky="e")
        self.stop_button = ttk.Button(self.status_bar, text="停止当前任务", command=self.cancel_job, state="disabled")
        self.stop_button.grid(row=0, column=2, padx=(12, 0))
        self.stop_button.grid_remove()
        self.progress.grid_remove()

    def show_home(self):
        self.project = None
        self.template_button.configure(state="disabled")
        self.project_title.set("未打开项目")
        self.autosave_label.set("每份报销整理任务使用独立项目文件夹")
        for child in self.workspace.winfo_children():
            child.destroy()
        self.sidebar.grid_remove()
        home = ttk.Frame(self.workspace, padding=30)
        home.grid(row=0, column=0, rowspan=2, sticky="nsew")
        home.columnconfigure(0, weight=1)
        ttk.Label(home, text="报销项目", style="StepTitle.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 8))
        ttk.Label(home, text="新建项目，或打开已有项目继续处理。",
                  foreground="#596760").grid(row=1, column=0, sticky="w", pady=(0, 22))
        buttons = ttk.Frame(home)
        buttons.grid(row=2, column=0, sticky="w")
        ttk.Button(buttons, text="新建项目", style="Accent.TButton", command=self.new_project).pack(side="left", padx=(0, 8))
        ttk.Button(buttons, text="打开项目", command=self.open_project_dialog).pack(side="left")
        ttk.Label(home, text="最近打开的项目", font=("Microsoft YaHei UI", 11, "bold")).grid(
            row=3, column=0, sticky="w", pady=(30, 10))
        rows = self.recent_projects()
        self.recent_tree = ttk.Treeview(home, columns=("path", "saved"), show="headings", height=8)
        self.recent_tree.heading("path", text="项目文件夹")
        self.recent_tree.heading("saved", text="最近保存")
        self.recent_tree.column("path", width=660, anchor="w")
        self.recent_tree.column("saved", width=160, anchor="w")
        self.recent_tree.grid(row=4, column=0, sticky="nsew")
        for row in rows:
            if Path(row).is_dir() and (Path(row) / "project.json").is_file():
                stamp = datetime.fromtimestamp((Path(row) / "project.json").stat().st_mtime).strftime("%Y-%m-%d %H:%M")
                self.recent_tree.insert("", "end", iid=str(Path(row)), values=(row, stamp))
        def open_recent(event=None):
            selected = self.recent_tree.selection()
            if selected:
                self.open_project(Path(selected[0]))

        if self.recent_tree.get_children():
            self.recent_tree.bind("<Double-1>", open_recent)
            self.recent_tree.bind("<Return>", open_recent)
            open_button = ttk.Button(home, text="继续所选项目", command=open_recent, state="disabled")
            open_button.grid(row=5, column=0, sticky="e", pady=8)
            self.recent_tree.bind("<<TreeviewSelect>>", lambda event: open_button.configure(
                state="normal" if self.recent_tree.selection() else "disabled"))
        else:
            self.recent_tree.grid_remove()
            ttk.Label(home, text="还没有最近项目。创建或打开项目后，可以在这里继续处理。",
                      foreground="#596760").grid(row=4, column=0, sticky="w")

    def project_menu(self):
        menu = tk.Menu(self, tearoff=False)
        menu.add_command(label="新建项目", command=self.new_project)
        menu.add_command(label="打开项目", command=self.open_project_dialog)
        menu.add_separator()
        menu.add_command(label="保存项目", command=self.commit_project, state="normal" if self.project else "disabled")
        menu.tk_popup(self.winfo_pointerx(), self.winfo_pointery())

    def recent_projects(self):
        try:
            value = json.loads(self.recent_path.read_text(encoding="utf-8"))
            return value if isinstance(value, list) else []
        except (OSError, ValueError):
            return []

    def remember_project(self, path: Path):
        path = str(path.resolve())
        rows = [p for p in self.recent_projects() if p != path and Path(p).is_dir()]
        rows.insert(0, path)
        self.recent_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.recent_path.with_suffix(".tmp")
        temp.write_text(json.dumps(rows[:12], ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, self.recent_path)

    def new_project(self):
        if not self.guard():
            return
        parent = filedialog.askdirectory(parent=self, title="选择项目保存位置", initialdir=HOME_DIR)
        if not parent:
            return
        name = simpledialog.askstring("新建报销项目", "项目名称", parent=self)
        if not name or not name.strip():
            return
        root = Path(parent) / safe_name(name.strip())
        if root.exists():
            messagebox.showerror("项目已存在", "请选择另一个项目名称，或打开已有项目。", parent=self)
            return
        if not self.can_switch_project():
            return
        template = default_template()
        try:
            project = Project.create(root, name.strip(), str(template) if template else "")
        except Exception as exc:
            messagebox.showerror("无法创建项目", str(exc), parent=self)
            return
        self.set_project(project, recover=False)

    def open_project_dialog(self):
        if not self.guard():
            return
        folder = filedialog.askdirectory(parent=self, title="选择包含 project.json 的项目文件夹",
                                         initialdir=HOME_DIR)
        if folder:
            self.open_project(Path(folder))

    def can_switch_project(self):
        if self.busy:
            messagebox.showinfo("任务处理中", "请等待当前任务结束后再切换项目。", parent=self)
            return False
        if not self.dirty:
            return True
        choice = self.ask_exit_choice("切换项目")
        if choice == "save":
            return self.commit_project()
        if choice == "discard":
            self.project = self.project.discard_draft()
            self.dirty = False
            return True
        return False

    def open_project(self, path: Path):
        try:
            path = Path(path)
            project = Project(path)
            if not project.path.is_file():
                raise ValueError("所选文件夹中没有 project.json。")
            if self.project and project.root.resolve() != self.project.root.resolve():
                if not self.can_switch_project():
                    return
            recovered = False
            if project.draft_path.is_file():
                draft_project = None
                try:
                    draft_project, _ = Project.load_draft(project.draft_path)
                    saved_at = json.loads(project.draft_path.read_text(encoding="utf-8")).get("saved_at", "")
                except Exception as exc:
                    raise ValueError(f"自动保存草稿无法读取：{exc}") from exc
                recover = messagebox.askyesno(
                    "发现自动保存草稿",
                    f"项目中有未正式保存的修改。\n自动保存时间：{saved_at}\n\n是否恢复草稿？",
                    parent=self,
                )
                if recover:
                    project = draft_project
                    recovered = True
                else:
                    project = project.discard_draft()
            self.set_project(project, recover=recovered)
        except Exception as exc:
            messagebox.showerror("无法打开项目", str(exc), parent=self)

    def set_project(self, project: Project, recover=False):
        self.project = project
        self.sidebar.grid()
        self.page = 0
        self.zoom = 1.0
        self.template_button.configure(state="normal")
        self.current_step = min(max(int(project.current_step), 1), len(STEPS))
        self.selected_id = project.active_invoice_id or None
        self.selected_group.set(project.active_group)
        self.project_title.set(project.name)
        self.dirty = recover
        if not self.project.template:
            template = default_template()
            if template:
                self.project.install_template(template)
                self.project.autosave()
                self.dirty = True
        self.remember_project(project.root)
        self.render_step()
        self.refresh_autosave_label()
        if recover:
            self.autosave_label.set("已恢复未正式保存的自动保存草稿")

    def update_nav(self):
        if not self.project:
            return
        statuses = self.step_statuses()
        for index, (button, title, state) in enumerate(zip(self.nav_buttons, STEPS, statuses), 1):
            marker = {"complete": "✓", "stale": "!", "active": str(index), "locked": str(index)}[state]
            current = index == self.current_step
            button.configure(text=f"{marker}     {title}",
                             style="Active.Nav.TButton" if current else "Nav.TButton")
            locked = index > self.current_step and not self.can_enter(index)
            button.state(["disabled" if locked or self.busy else "!disabled"])
        total = len(self.project.invoices)
        reviewed = sum(i.reviewed and not self.project.issues(i) for i in self.project.invoices)
        self.sidebar_summary.set(
            f"已核对  {reviewed} / {total} 张发票\\n"
            f"共 {sum(len(i.items) for i in self.project.invoices)} 项明细"
        )
        self.nav_area.after_idle(self.move_nav_cursor)

    def move_nav_cursor(self):
        button = self.nav_buttons[self.current_step - 1]
        target = button.winfo_y() + (button.winfo_height() - 20) // 2
        if target < 0:
            return
        if self.nav_motion is not None:
            self.after_cancel(self.nav_motion)
            self.nav_motion = None
        start = self.nav_cursor.winfo_y() if self.nav_cursor.winfo_ismapped() else target
        began = time.perf_counter()

        def frame():
            progress = min(1, (time.perf_counter() - began) / 0.16)
            position = target + (start - target) * (1 - progress) ** 3
            self.nav_cursor.place(x=0, y=round(position))
            self.nav_motion = self.after(16, frame) if progress < 1 and start != target else None

        frame()

    def step_statuses(self):
        if not self.project:
            return ["locked"] * len(STEPS)
        invoices = self.project.invoices
        imported = bool(invoices) and bool(self.project.reimbursement_forms)
        recognized = imported and all(invoice.state == "recognized" for invoice in invoices)
        reviewed = recognized and all(not self.project.issues(invoice) for invoice in invoices)
        form_ids = [form.id for form in self.project.reimbursement_forms]
        grouped = reviewed and self.all_grouped()
        selected_group = self.selected_group.get() or next(iter(form_ids), "")
        preview = bool(form_ids) and all(self.preview_is_current(name) for name in form_ids)
        exported = bool(selected_group and self.export_is_current(selected_group))
        values = [
            "complete" if imported else "active",
            "complete" if recognized else ("active" if imported else "locked"),
            "complete" if reviewed else ("active" if any(i.state == "recognized" for i in invoices) else "locked"),
            "complete" if grouped else ("active" if reviewed else "locked"),
            "complete" if preview else ("stale" if self.project.previews else ("active" if grouped else "locked")),
            "complete" if exported else ("stale" if self.project.exports else ("active" if preview else "locked")),
        ]
        return values

    def all_reviewed(self):
        return bool(self.project and self.project.invoices) and all(
            not self.project.issues(invoice) for invoice in self.project.invoices
        )

    def all_grouped(self):
        if not self.all_reviewed() or not self.project.reimbursement_forms:
            return False
        assigned = {identifier for form in self.project.reimbursement_forms for identifier in form.invoice_ids}
        return (all(form.invoice_ids for form in self.project.reimbursement_forms)
                and all(invoice.id in assigned for invoice in self.project.invoices))

    def can_enter(self, step: int):
        if step <= 1:
            return True
        if not self.project:
            return False
        if step == 2:
            return bool(self.project.invoices and self.project.reimbursement_forms)
        if step == 3:
            return any(invoice.state == "recognized" for invoice in self.project.invoices)
        if step == 4:
            return self.all_reviewed() and bool(self.project.reimbursement_forms)
        if step == 5:
            return self.all_grouped()
        if step == 6:
            return self.all_grouped() and all(
                self.preview_is_current(form.id) for form in self.project.reimbursement_forms
            )
        return False

    def gate_message(self, step):
        if not self.project or not self.project.invoices or not self.project.reimbursement_forms:
            if self.project and self.project.invoices:
                return "再导入一份学校报销单，即可开始识别。"
            if self.project and self.project.reimbursement_forms:
                return "再导入一张发票，即可开始识别。"
            return "请先导入学校报销单和发票。"
        if step == 2:
            return "先导入至少一张发票。"
        if step == 3:
            return "先完成至少一张发票的识别。"
        if step == 4:
            if any(invoice.state != "recognized" for invoice in self.project.invoices):
                return "请先完成项目中所有发票的识别。"
            return "请先在“核对明细”中逐张确认所有发票。"
        if step == 5:
            return "请完成逐票核对，并为每张发票分配验收单分组。"
        if step == 6:
            return "请先为每个验收单分组生成并确认打印预览。"
        return "请完成前置步骤。"

    def go_step(self, step):
        if not self.project or not 1 <= step <= len(STEPS) or self.busy or step == self.current_step:
            return
        if step > self.current_step and not self.can_enter(step):
            messagebox.showinfo("尚不能进入此步骤", self.gate_message(step), parent=self)
            return
        self.current_step = step
        self.project.current_step = step
        self.page = 0
        self.zoom = 1.0
        self.render_step()
        self.save(refresh=False)

    def refresh_autosave_label(self):
        if not self.project:
            return
        if self.dirty:
            self.autosave_label.set(f"草稿已自动保存 · {datetime.now():%H:%M:%S} · 尚未正式保存")
        else:
            self.autosave_label.set(f"项目已保存 · {self.project.root}")

    def save(self, refresh=True):
        if not self.project:
            return
        self.project.current_step = self.current_step
        self.project.active_group = self.selected_group.get()
        self.project.active_invoice_id = self.selected_id or ""
        self.project.autosave()
        self.dirty = True
        self.refresh_autosave_label()
        if refresh:
            self.update_nav()
            self.refresh_visible_step()

    def mark_changed(self, message="修改已自动保存"):
        if not self.project:
            return
        self.project.revision += 1
        self.project.events.append({"time": datetime.now().isoformat(timespec="seconds"), "action": message})
        self.save()

    def commit_project(self):
        if self.busy:
            messagebox.showinfo("任务处理中", "当前任务结束后再保存项目。", parent=self)
            return False
        if not self.project:
            return False
        try:
            self.project.save()
            self.project.prune_previews()
        except Exception as exc:
            messagebox.showerror("保存失败", f"无法保存项目配置：{exc}", parent=self)
            return False
        self.dirty = False
        self.remember_project(self.project.root)
        self.refresh_autosave_label()
        self.update_nav()
        self.status.set("项目已正式保存")
        return True

    def ask_exit_choice(self, action="退出"):
        dialog = tk.Toplevel(self)
        dialog.title(f"{action}项目")
        dialog.transient(self)
        dialog.resizable(False, False)
        result = {"value": "cancel"}
        ttk.Label(dialog, text="当前项目有尚未正式保存的修改。", style="StepTitle.TLabel").pack(
            anchor="w", padx=22, pady=(20, 6))
        ttk.Label(dialog, text="自动保存草稿仍保留在项目文件夹中。",
                  foreground="#53615b").pack(anchor="w", padx=22, pady=(0, 18))
        buttons = ttk.Frame(dialog, padding=(18, 0, 18, 18))
        buttons.pack(fill="x")

        def choose(value):
            result["value"] = value
            dialog.destroy()

        ttk.Button(buttons, text="放弃本次修改", command=lambda: choose("discard")).pack(side="left")
        ttk.Button(buttons, text="取消", command=lambda: choose("cancel")).pack(side="right", padx=(8, 0))
        ttk.Button(buttons, text="保存并退出", style="Accent.TButton",
                   command=lambda: choose("save")).pack(side="right")
        dialog.protocol("WM_DELETE_WINDOW", lambda: choose("cancel"))
        dialog.grab_set()
        self.wait_window(dialog)
        return result["value"]

    def close(self):
        if self.busy:
            self._close_after_task = True
            self.cancel_job()
            self.status.set("正在停止当前任务，完成后自动关闭")
            return
        if self.dirty and self.project:
            choice = self.ask_exit_choice("退出")
            if choice == "cancel":
                return
            if choice == "save" and not self.commit_project():
                return
            if choice == "discard":
                self.project.discard_draft()
        self._closing = True
        if self._poll_after_id:
            try:
                self.after_cancel(self._poll_after_id)
            except tk.TclError:
                pass
            self._poll_after_id = None
        self.destroy()

    def render_step(self):
        if not self.project:
            return
        for widget in self.workspace.winfo_children():
            widget.destroy()
        self.invoice_tree = None
        self.detail_tree = None
        self.back_button = None
        self.next_button = None
        self.update_nav()
        head = ttk.Frame(self.workspace, padding=(18, 12, 12, 12))
        head.grid(row=0, column=0, sticky="ew")
        head.columnconfigure(0, weight=1)
        ttk.Label(head, text=STEPS[self.current_step - 1], style="StepTitle.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(head, text=STEP_HINTS[self.current_step - 1], foreground="#596760").grid(
            row=1, column=0, sticky="w", pady=(5, 0))
        self.stage_body = ttk.Frame(self.workspace, padding=(18, 4, 12, 10))
        self.stage_body.grid(row=1, column=0, sticky="nsew")
        self.stage_body.columnconfigure(0, weight=1)
        self.stage_body.rowconfigure(1, weight=1)
        if self.current_step == 1:
            self.render_import_step()
        elif self.current_step == 2:
            self.render_recognition_step()
        elif self.current_step == 3:
            self.render_review_step()
        elif self.current_step == 4:
            self.render_group_step()
        elif self.current_step == 5:
            self.render_preview_step()
        else:
            self.render_export_step()
        footer = ttk.Frame(self.workspace, padding=(18, 9, 12, 14))
        footer.grid(row=2, column=0, sticky="ew")
        footer.columnconfigure(1, weight=1)
        self.back_button = ttk.Button(
            footer, text="上一步", command=lambda: self.go_step(self.current_step - 1)
        )
        self.back_button.grid(row=0, column=0, sticky="w")
        self.footer_hint = tk.StringVar()
        ttk.Label(footer, textvariable=self.footer_hint, foreground="#536760", wraplength=380).grid(
            row=0, column=1, padx=10, sticky="w")
        if self.current_step < 6:
            self.next_button = ttk.Button(
                footer, text=f"下一步 · {STEPS[self.current_step]}", style="Accent.TButton",
                command=lambda: self.go_step(self.current_step + 1)
            )
            self.next_button.grid(row=0, column=2)
        self.refresh_visible_step()

    def step_footer_text(self):
        return f"第 {self.current_step} 步，共 {len(STEPS)} 步"

    def refresh_visible_step(self):
        if not self.project or not self.stage_body:
            return
        if self.current_step in (1, 2, 3, 4) and self.invoice_tree:
            self.refresh_invoice_tree()
        if self.current_step == 3 and self.detail_tree:
            self.refresh_detail_tree()
        if self.current_step in (4, 6):
            self.refresh_step_summaries()
        if self.current_step == 5:
            self.update_preview_status()
        self.update_footer_buttons()

    def update_footer_buttons(self):
        hint = self.step_footer_text()
        if self.current_step < len(STEPS) and not self.can_enter(self.current_step + 1):
            hint = self.gate_message(self.current_step + 1)
        self.footer_hint.set(hint)
        if self.back_button and self.back_button.winfo_exists():
            self.back_button.configure(
                state="normal" if self.current_step > 1 and not self.busy else "disabled"
            )
        if self.next_button and self.next_button.winfo_exists():
            self.next_button.configure(
                state="normal"
                if not self.busy and self.can_enter(self.current_step + 1)
                else "disabled"
            )

    def make_tree(self, parent, columns, headings, widths, selectmode="browse", height=12):
        tree = ttk.Treeview(parent, columns=columns, show="headings",
                            selectmode=selectmode, height=height)
        measure = tkfont.Font(self, font=("Microsoft YaHei UI", 10, "bold"))
        for key, label, width in zip(columns, headings, widths):
            tree.heading(key, text=label)
            minimum = min(max(measure.measure(label) + 20, 42), width)
            tree.column(key, width=width, minwidth=minimum, anchor="w" if key in ("source", "name", "number", "group") else "e",
                        stretch=key in ("name", "source"))
        ybar = ttk.Scrollbar(parent, orient="vertical", command=tree.yview)
        xbar = ttk.Scrollbar(parent, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
        xbar.pack(side="bottom", fill="x")
        ybar.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        return tree

    def render_import_step(self):
        body = self.stage_body
        bar = ttk.Frame(body)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        ttk.Button(bar, text="导入学校报销单", style="Accent.TButton", command=self.import_reimbursement_forms).pack(side="left", padx=(0, 7))
        ttk.Button(bar, text="导入发票文件夹", command=self.import_folder).pack(side="left", padx=(0, 7))
        ttk.Button(bar, text="选择发票文件", command=self.import_files).pack(side="left")
        ttk.Button(bar, text="移出项目", style="Danger.TButton", command=self.remove_invoices).pack(side="right")
        panel = ttk.Panedwindow(body, orient="vertical")
        panel.grid(row=1, column=0, sticky="nsew")
        form_panel = ttk.Frame(panel)
        invoice_panel = ttk.Frame(panel)
        panel.add(form_panel, weight=1)
        panel.add(invoice_panel, weight=4)
        form_panel.rowconfigure(1, weight=1)
        form_panel.columnconfigure(0, weight=1)
        form_actions = ttk.Frame(form_panel)
        form_actions.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        ttk.Label(form_actions, text="学校报销单").pack(side="left")
        ttk.Button(form_actions, text="图像识别所选", command=self.recognize_selected_forms).pack(side="right")
        ttk.Button(form_actions, text="修改识别字段", command=self.edit_selected_form).pack(side="right", padx=6)
        form_table = ttk.Frame(form_panel)
        form_table.grid(row=1, column=0, sticky="nsew")
        self.form_tree = self.make_tree(
            form_table, ("name", "date", "code", "invoices", "status"),
            ("报销单", "报销日期", "项目编号", "已匹配发票", "识别状态"),
            (270, 110, 130, 100, 150), "extended",
        )
        self.form_tree.bind("<Double-1>", lambda event: self.edit_selected_form())
        invoice_panel.rowconfigure(0, weight=1)
        invoice_panel.columnconfigure(0, weight=1)
        self.invoice_tree = self.make_tree(
            invoice_panel, ("source", "number", "items", "amount", "state"),
            ("来源文件 / 供应商", "发票号码", "明细数", "价税合计", "状态"),
            (360, 180, 78, 110, 110), "extended",
        )
        self.invoice_tree.bind("<<TreeviewSelect>>", self.select_invoice)
        self.add_table_tags(self.invoice_tree)
        note = ttk.Label(body, text="报销单和发票原件均归档到项目 sources；文本提取失败时可选择图像识别。",
                         foreground="#52615a")
        note.grid(row=2, column=0, sticky="w", pady=(9, 0))

    def render_recognition_step(self):
        body = self.stage_body
        bar = ttk.Frame(body)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        ttk.Button(bar, text="识别所选", command=self.recognize_selected).pack(side="left", padx=(0, 7))
        ttk.Button(bar, text="识别所有待处理", style="Accent.TButton",
                   command=self.recognize_pending).pack(side="left")
        ttk.Button(bar, text="API 设置", command=self.api_dialog).pack(side="right")
        panel = ttk.Frame(body)
        panel.grid(row=1, column=0, sticky="nsew")
        self.invoice_tree = self.make_tree(
            panel, ("source", "number", "pages", "items", "state"),
            ("发票 / 供应商", "发票号码", "页数", "已识别明细", "识别状态"),
            (360, 190, 70, 115, 125), "extended",
        )
        self.invoice_tree.bind("<<TreeviewSelect>>", self.select_invoice)
        self.add_table_tags(self.invoice_tree)
        ttk.Label(body, text="PDF 页面图像会发送到已配置的识别 API；XML 明细直接读取，不消耗图像识别请求。",
                  foreground="#52615a").grid(row=2, column=0, sticky="w", pady=(9, 0))

    def render_review_step(self):
        body = self.stage_body
        narrow = self.winfo_width() < 1220
        self._review_narrow = narrow
        if not self.selected() and self.project.invoices:
            first = next((i for i in self.project.invoices if i.state == "recognized" and not i.reviewed),
                         self.project.invoices[0])
            self.selected_id = first.id
        self.review_invoice_combo = None
        self.review_invoice_labels = {}
        if narrow:
            picker = ttk.Frame(body)
            picker.grid(row=0, column=0, sticky="ew", pady=(0, 8))
            ttk.Label(picker, text="当前发票").pack(side="left", padx=(0, 8))
            self.review_invoice_combo = ttk.Combobox(picker, state="readonly", width=54)
            self.review_invoice_combo.pack(side="left", fill="x", expand=True)
            self.review_invoice_combo.bind("<<ComboboxSelected>>", self.select_invoice_combo)
            right = ttk.Frame(body)
            right.grid(row=1, column=0, sticky="nsew")
            body.rowconfigure(1, weight=1)
        else:
            outer = ttk.Panedwindow(body, orient="horizontal")
            outer.grid(row=0, column=0, sticky="nsew")
            body.rowconfigure(0, weight=1)
            left = ttk.Frame(outer, width=280)
            right = ttk.Frame(outer)
            outer.add(left, weight=2)
            outer.add(right, weight=6)
            ttk.Label(left, text="发票列表", font=("Microsoft YaHei UI", 10, "bold")).pack(
                anchor="w", pady=(0, 7))
            self.invoice_tree = self.make_tree(left, ("name", "state"),
                                               ("发票 / 供应商", "状态"), (205, 110))
            self.invoice_tree.bind("<<TreeviewSelect>>", self.select_invoice)
            self.add_table_tags(self.invoice_tree)
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=3)
        right.rowconfigure(2, weight=3)
        right.rowconfigure(3, weight=0)
        controls = ttk.Frame(right)
        controls.grid(row=0, column=0, sticky="ew", pady=(0, 7))
        self.document_title = tk.StringVar(value="选择一张发票")
        ttk.Label(controls, textvariable=self.document_title, width=1,
                  font=("Microsoft YaHei UI", 10, "bold")).pack(side="left", fill="x", expand=True)
        self.page_label = tk.StringVar(value="0 / 0")
        ttk.Button(controls, text="◀", width=3, command=lambda: self.change_page(-1)).pack(side="left")
        ttk.Label(controls, textvariable=self.page_label, width=8, anchor="center").pack(side="left")
        ttk.Button(controls, text="▶", width=3, command=lambda: self.change_page(1)).pack(side="left")
        ttk.Button(controls, text="原文件", command=self.open_source).pack(side="left", padx=(7, 0))
        self.review_canvas = self.make_preview_canvas(
            right, row=1, zoom_callback=lambda event: self.zoom_preview(event)
        )
        tabs = ttk.Notebook(right)
        tabs.grid(row=2, column=0, sticky="nsew", pady=(8, 0))
        detail = ttk.Frame(tabs)
        problem = ttk.Frame(tabs)
        history = ttk.Frame(tabs)
        tabs.add(detail, text="逐项明细")
        tabs.add(problem, text="核对问题")
        tabs.add(history, text="识别记录")
        self.detail_tree = self.make_tree(detail, ("page", "name", "spec", "unit", "qty", "net", "tax", "gross"),
                                          ("页", "材料名称", "规格型号", "单位", "数量", "不含税金额", "税额", "价税合计"),
                                          (36, 180, 100, 48, 68, 94, 64, 90))
        self.detail_tree.bind("<Double-1>", lambda event: self.edit_item())
        self.issue_text = tk.Text(problem, wrap="word", borderwidth=0, padx=12, pady=12,
                                  background="#ffffff", foreground="#27322e")
        self.issue_text.pack(fill="both", expand=True)
        self.log_text = tk.Text(history, wrap="word", borderwidth=0, padx=12, pady=12,
                                background="#ffffff", foreground="#27322e")
        self.log_text.pack(fill="both", expand=True)
        self.add_table_tags(self.detail_tree)
        review_actions = ttk.Frame(right, padding=(0, 8, 0, 0))
        review_actions.grid(row=3, column=0, sticky="ew")
        for column in range(5):
            review_actions.columnconfigure(column, weight=1, uniform="review-actions")
        for column, (label, command) in enumerate((
            ("编辑明细", self.edit_item),
            ("新增明细", self.add_item),
            ("删除明细", self.delete_item),
            ("票面信息", self.edit_invoice),
        )):
            ttk.Button(review_actions, text=label, command=command, width=8).grid(
                row=0, column=column, sticky="ew", padx=(0, 5)
            )
        ttk.Button(review_actions, text="确认本票核对", style="Accent.TButton",
                   command=self.review, width=11).grid(row=0, column=4, sticky="ew")
        if self.review_invoice_combo:
            choices = []
            for invoice in self.project.invoices:
                label = f"{invoice.number or Path(invoice.sources[0]).name} · {invoice.seller or '待识别'}"
                self.review_invoice_labels[label] = invoice.id
                choices.append(label)
            self.review_invoice_combo["values"] = choices
            selected = next((label for label, identifier in self.review_invoice_labels.items()
                             if identifier == self.selected_id), choices[0] if choices else "")
            self.review_invoice_combo.set(selected)
            if selected:
                self.selected_id = self.review_invoice_labels[selected]
                self.refresh_detail_tree()
                self.load_invoice_preview()

    def on_resize(self, event):
        if event.widget is self and self.project and self.current_step == 3:
            narrow = self.winfo_width() < 1220
            if self.resize_timer is not None:
                self.after_cancel(self.resize_timer)
                self.resize_timer = None
            if self._review_narrow is not None and narrow != self._review_narrow:
                self.resize_timer = self.after(90, self.finish_review_resize)

    def finish_review_resize(self):
        self.resize_timer = None
        if self.current_step == 3 and (self.winfo_width() < 1220) != self._review_narrow:
            self.render_step()

    def make_preview_canvas(self, parent, row=None, zoom_callback=None):
        frame = ttk.Frame(parent)
        if row is None:
            frame.pack(fill="both", expand=True)
        else:
            frame.grid(row=row, column=0, sticky="nsew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        canvas = PreviewCanvas(frame)
        ybar = ttk.Scrollbar(frame, orient="vertical", command=canvas.yview)
        xbar = ttk.Scrollbar(frame, orient="horizontal", command=canvas.xview)
        def scrolled(bar, first, last):
            bar.set(first, last)
            canvas.schedule()

        canvas.configure(yscrollcommand=partial(scrolled, ybar), xscrollcommand=partial(scrolled, xbar))
        canvas.grid(row=0, column=0, sticky="nsew")
        ybar.grid(row=0, column=1, sticky="ns")
        xbar.grid(row=1, column=0, sticky="ew")
        if zoom_callback:
            canvas.bind(
                "<MouseWheel>",
                lambda event: self.handle_preview_wheel(event, canvas, zoom_callback),
            )
        else:
            canvas.bind("<MouseWheel>", lambda event: canvas.yview_scroll(-int(event.delta / 120), "units"))
        return canvas

    @staticmethod
    def handle_preview_wheel(event, canvas, zoom_callback):
        zoom_callback(event)
        return "break"

    def render_group_step(self):
        body = self.stage_body
        controls = ttk.Frame(body)
        controls.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        ttk.Label(controls, text="当前报销单").pack(side="left", padx=(0, 7))
        self.group_assignment = ttk.Combobox(controls, state="readonly", width=30)
        self.group_assignment.pack(side="left")
        self.group_assignment.bind("<<ComboboxSelected>>", self.group_changed)
        ttk.Button(controls, text="导入付款记录图片 / PDF", command=self.import_payment_records).pack(side="right")
        ttk.Button(controls, text="识别付款记录", command=self.recognize_selected_payments).pack(
            side="right", padx=(0, 7))
        panes = ttk.Panedwindow(body, orient="horizontal")
        panes.grid(row=1, column=0, sticky="nsew")
        body.rowconfigure(1, weight=1)
        invoice_panel = ttk.Frame(panes)
        payment_panel = ttk.Frame(panes)
        panes.add(invoice_panel, weight=5)
        panes.add(payment_panel, weight=5)
        invoice_panel.columnconfigure(0, weight=1)
        invoice_panel.rowconfigure(1, weight=1)
        invoice_panel.rowconfigure(3, weight=3)
        invoice_header = ttk.Frame(invoice_panel)
        invoice_header.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(invoice_header, text="发票（多选）", font=("Microsoft YaHei UI", 10, "bold")).pack(
            side="left")
        ttk.Button(invoice_header, text="加入本报销单", command=self.assign_group).pack(side="right")
        ttk.Button(invoice_header, text="从本报销单移除", command=self.unassign_group).pack(
            side="right", padx=(0, 6))
        invoice_list_frame = ttk.Frame(invoice_panel)
        invoice_list_frame.grid(row=1, column=0, sticky="nsew")
        self.group_tree = self.make_tree(
            invoice_list_frame,
            ("number", "seller", "amount", "assigned"),
            ("发票号码", "供应商", "价税合计", "当前报销单"), (150, 180, 82, 82),
            "extended", height=6,
        )
        self.add_table_tags(self.group_tree)
        self.group_tree.bind("<<TreeviewSelect>>", self.on_group_invoice_selected)
        invoice_preview_bar = ttk.Frame(invoice_panel)
        invoice_preview_bar.grid(row=2, column=0, sticky="ew", pady=(7, 4))
        ttk.Label(invoice_preview_bar, text="发票预览", font=("Microsoft YaHei UI", 10, "bold")).pack(side="left")
        ttk.Label(invoice_preview_bar, text="滚轮缩放", foreground="#596760").pack(
            side="left", padx=(8, 0))
        ttk.Button(invoice_preview_bar, text="上一页", width=8,
                   command=lambda: self.change_linked_invoice_preview_page(-1)).pack(side="right")
        self.linked_invoice_preview_page_label = tk.StringVar(value="0 / 0")
        ttk.Label(invoice_preview_bar, textvariable=self.linked_invoice_preview_page_label,
                  width=9, anchor="center").pack(side="right")
        ttk.Button(invoice_preview_bar, text="下一页", width=8,
                   command=lambda: self.change_linked_invoice_preview_page(1)).pack(side="right")
        self.linked_invoice_preview_status = tk.StringVar(value="选择发票以预览")
        ttk.Label(invoice_preview_bar, textvariable=self.linked_invoice_preview_status,
                  foreground="#596760").pack(side="left", padx=(10, 0), fill="x", expand=True)
        self.linked_invoice_preview_canvas = self.make_preview_canvas(
            invoice_panel, row=3,
            zoom_callback=lambda event: self.zoom_payment_preview(event, "invoice"),
        )
        payment_panel.columnconfigure(0, weight=1)
        payment_panel.rowconfigure(1, weight=1)
        payment_panel.rowconfigure(3, weight=3)
        payment_header = ttk.Frame(payment_panel)
        payment_header.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(payment_header, text="付款记录（多选）",
                  font=("Microsoft YaHei UI", 10, "bold")).pack(side="left")
        ttk.Button(payment_header, text="解除关联",
                   command=self.unlink_selected_payments).pack(side="right")
        ttk.Button(payment_header, text="关联所选发票", style="Accent.TButton",
                   command=self.link_selected_payments).pack(side="right", padx=(0, 6))
        payment_list = ttk.Frame(payment_panel)
        payment_list.grid(row=1, column=0, sticky="nsew")
        self.payment_tree = self.make_tree(
            payment_list, ("name", "linked"), ("付款记录文件", "关联"), (210, 60),
            "extended", height=6,
        )
        self.payment_tree.bind("<<TreeviewSelect>>", self.on_payment_selected)
        self.payment_tree.bind("<Double-1>", self.open_payment_source)
        preview_bar = ttk.Frame(payment_panel)
        preview_bar.grid(row=2, column=0, sticky="ew", pady=(7, 4))
        ttk.Label(preview_bar, text="付款记录预览", font=("Microsoft YaHei UI", 10, "bold")).pack(
            side="left", padx=(8, 0))
        ttk.Label(preview_bar, text="滚轮缩放", foreground="#596760").pack(
            side="left", padx=(8, 0))
        ttk.Button(preview_bar, text="上一页", width=8,
                   command=lambda: self.change_payment_preview_page(-1)).pack(side="left")
        self.payment_preview_page_label = tk.StringVar(value="0 / 0")
        ttk.Label(preview_bar, textvariable=self.payment_preview_page_label, width=9,
                  anchor="center").pack(side="left")
        ttk.Button(preview_bar, text="下一页", width=8,
                   command=lambda: self.change_payment_preview_page(1)).pack(side="left")
        self.payment_preview_status = tk.StringVar(value="选择付款记录以预览")
        ttk.Label(preview_bar, textvariable=self.payment_preview_status,
                  foreground="#596760").pack(side="left", padx=(8, 0), fill="x", expand=True)
        self.payment_preview_canvas = self.make_preview_canvas(
            payment_panel, row=3,
            zoom_callback=lambda event: self.zoom_payment_preview(event, "payment"),
        )
        ttk.Label(body, text="报销单和验收单先后装订；每张发票之后放其关联付款记录，共用记录只在最后一张关联发票后附一次。",
                  foreground="#52615a").grid(row=3, column=0, sticky="w", pady=(9, 0))
        self.fill_group_choices()
        self.load_linked_invoice_preview("")
        self.load_payment_preview("")

    def render_preview_step(self):
        body = self.stage_body
        controls = ttk.Frame(body)
        controls.grid(row=0, column=0, sticky="ew", pady=(0, 9))
        ttk.Label(controls, text="验收单分组").pack(side="left", padx=(0, 7))
        self.preview_group_var = tk.StringVar()
        self.preview_group_combo = ttk.Combobox(controls, textvariable=self.preview_group_var, state="readonly", width=42)
        self.preview_group_combo.pack(side="left")
        self.preview_group_combo.bind("<<ComboboxSelected>>", self.preview_group_changed)
        self.preview_status = tk.StringVar(value="生成预览以检查实际打印分页。")
        ttk.Label(controls, textvariable=self.preview_status, foreground="#53615b").pack(
            side="left", padx=12, fill="x", expand=True)
        ttk.Button(controls, text="预览全部分组", command=self.generate_all_previews).pack(side="right", padx=(0, 6))
        ttk.Button(controls, text="生成 / 刷新预览", style="Accent.TButton",
                   command=self.generate_preview).pack(side="right")
        viewer = ttk.Frame(body)
        viewer.grid(row=1, column=0, sticky="nsew")
        body.rowconfigure(1, weight=1)
        viewer.rowconfigure(0, weight=1)
        viewer.columnconfigure(0, weight=1)
        self.preview_canvas = self.make_preview_canvas(
            viewer, zoom_callback=lambda event: self.zoom_preview(event)
        )
        toolbar = ttk.Frame(viewer, padding=(0, 8))
        toolbar.pack(fill="x")
        ttk.Button(toolbar, text="上一页", command=lambda: self.change_page(-1)).pack(side="left")
        self.page_label = tk.StringVar(value="0 / 0")
        ttk.Label(toolbar, textvariable=self.page_label, width=9, anchor="center").pack(side="left")
        ttk.Button(toolbar, text="下一页", command=lambda: self.change_page(1)).pack(side="left")
        self.fill_group_choices()
        self.load_group_preview()

    def render_export_step(self):
        body = self.stage_body
        controls = ttk.Frame(body)
        controls.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        ttk.Label(controls, text="验收单分组").pack(side="left", padx=(0, 7))
        self.export_group_var = tk.StringVar()
        self.export_group_combo = ttk.Combobox(controls, textvariable=self.export_group_var, state="readonly", width=42)
        self.export_group_combo.pack(side="left")
        self.export_group_combo.bind("<<ComboboxSelected>>", self.export_group_changed)
        ttk.Button(controls, text="打开项目输出文件夹", command=self.open_output_folder).pack(side="right")
        summary = ttk.Frame(body)
        summary.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        self.export_summary = tk.StringVar()
        ttk.Label(summary, textvariable=self.export_summary, style="StepTitle.TLabel").pack(anchor="w")
        self.export_subtitle = tk.StringVar()
        ttk.Label(summary, textvariable=self.export_subtitle, foreground="#53615b").pack(anchor="w", pady=(4, 0))
        invoice_panel = ttk.Frame(body)
        invoice_panel.grid(row=2, column=0, sticky="ew")
        self.export_tree = self.make_tree(invoice_panel, ("number", "seller", "count", "amount"),
                                          ("发票号码", "供应商", "明细数", "价税合计"),
                                          (195, 330, 90, 130))
        actions = ttk.Frame(body, padding=(0, 12))
        actions.grid(row=3, column=0, sticky="ew")
        ttk.Button(actions, text="生成当前完整报销册", style="Accent.TButton",
                   command=self.export_current_group).pack(side="left")
        ttk.Button(actions, text="生成全部报销册", command=self.export_all_groups).pack(side="left", padx=8)
        output_panel = ttk.Frame(body)
        output_panel.grid(row=4, column=0, sticky="nsew")
        body.rowconfigure(4, weight=1)
        self.output_tree = self.make_tree(output_panel, ("date", "group", "rows", "total", "path"),
                                          ("生成时间", "分组", "明细数", "合计", "输出文件夹"),
                                          (150, 150, 80, 110, 390))
        ttk.Label(body, text="文件保存于本项目 output 文件夹；每次生成都会建立新的结果目录，历史输出不会覆盖。",
                  foreground="#53615b").grid(row=5, column=0, sticky="w", pady=(9, 0))
        self.fill_group_choices()
        self.refresh_step_summaries()

    def add_table_tags(self, tree):
        tree.tag_configure("ready", foreground="#176c53")
        tree.tag_configure("error", foreground="#a23d2c")
        tree.tag_configure("stale", foreground="#8a5c11")

    def invoice_status(self, invoice):
        if invoice.state == "error":
            return "识别失败"
        if invoice.state != "recognized":
            return "待识别"
        if self.project.issues(invoice):
            return "待核对"
        return "已核对"

    def refresh_invoice_tree(self):
        tree = self.invoice_tree
        if not tree or not self.project:
            return
        selected = list(tree.selection())
        if self.selected_id and self.selected_id in {invoice.id for invoice in self.project.invoices}:
            selected.append(self.selected_id)
        tree.delete(*tree.get_children())
        for invoice in self.project.invoices:
            state = self.invoice_status(invoice)
            total = ""
            try:
                total = money(invoice.total_gross)
            except ValueError:
                pass
            filename = Path(invoice.sources[0]).name if invoice.sources else "(无来源文件)"
            if invoice.hashes:
                filename = filename.removeprefix(invoice.hashes[0][:16] + "_")
            if self.current_step == 1:
                values = (filename, invoice.number or "待识别", len(invoice.items), total, state)
            elif "pages" in tree["columns"]:
                values = (filename, invoice.number or "", invoice.page_count or "PDF", len(invoice.items), state)
            else:
                values = (filename, state)
            if self.current_step == 3:
                values = (invoice.number or filename, state)
            tag = "ready" if state == "已核对" else ("error" if state == "识别失败" else "")
            tree.insert("", "end", iid=invoice.id, values=values, tags=(tag,))
        for identifier in dict.fromkeys(selected):
            if tree.exists(identifier):
                tree.selection_add(identifier)
        if self.selected_id and tree.exists(self.selected_id):
            tree.focus(self.selected_id)
        if self.current_step == 1:
            self.refresh_form_tree()

    def refresh_form_tree(self):
        tree = getattr(self, "form_tree", None)
        if not tree or not tree.winfo_exists() or not self.project:
            return
        selected = set(tree.selection())
        tree.delete(*tree.get_children())
        for form in self.project.reimbursement_forms:
            warnings = bool(form.warnings) or not (form.date and form.project_code and form.invoice_numbers)
            match_count = len(form.invoice_ids)
            label = "待核对" if warnings else ("已匹配" if match_count else "未匹配发票")
            tree.insert("", "end", iid=form.id,
                        values=(form.display_name, form.date, form.project_code,
                                f"{match_count}/{len(form.invoice_numbers)}", label),
                        tags=("stale",) if warnings or not match_count else ("ready",))
        for identifier in selected:
            if tree.exists(identifier):
                tree.selection_add(identifier)

    def refresh_detail_tree(self):
        if not self.detail_tree:
            return
        self.detail_tree.delete(*self.detail_tree.get_children())
        invoice = self.selected()
        if not invoice:
            self.set_text(self.issue_text, "选择一张发票后查看识别明细。")
            self.document_title.set("选择一张发票")
            return
        self.document_title.set(f"{invoice.number or '待识别'}    {invoice.seller or Path(invoice.sources[0]).name}")
        for item_index, item in enumerate(invoice.items):
            try:
                gross = money(item.gross)
            except ValueError:
                gross = "待核对"
            self.detail_tree.insert("", "end", iid=item.id,
                                    values=(item.page, display_item_name(invoice.items, item_index), item.spec, item.unit,
                                            quantity_text(item.quantity), item.net or "", item.tax or "", gross))
        problems = self.project.issues(invoice)
        lines = [
            f"发票号码：{invoice.number or '待识别'}",
            f"供应商：{invoice.seller or '待识别'}",
            f"整票价税合计：{invoice.total_gross or '待识别'}",
            f"识别来源：{invoice.engine or '待识别'}",
            "",
        ]
        lines.extend(problems or ["金额校验通过，等待逐页人工确认。"])
        if any(is_discount_item(item) and (is_blank(item.net) or is_blank(item.tax))
               for item in invoice.items):
            lines.extend(["", "部分折扣仅填写含税金额：已保留缺失的税额拆分，按含税合计核对。"])
        if invoice.warnings:
            lines.extend(["", "识别提示：", *invoice.warnings])
        if invoice.review_note:
            lines.extend(["", "核对备注：" + invoice.review_note])
        self.set_text(self.issue_text, "\n".join(lines))
        history = []
        for entry in invoice.history[-40:]:
            history.append(f"{entry.get('time', '')}  {entry.get('action', '')}")
        self.set_text(self.log_text, "\n".join(history) or "暂无修改记录。")

    @staticmethod
    def set_text(widget, text):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        widget.configure(state="disabled")

    def refresh_step_summaries(self):
        if not self.project:
            return
        if hasattr(self, "group_tree") and self.current_step == 4:
            self.refresh_group_tree()
        if self.current_step == 6 and hasattr(self, "export_tree"):
            self.refresh_export_step()

    def refresh_group_tree(self):
        if not hasattr(self, "group_tree"):
            return
        selected = list(self.group_tree.selection())
        focused = self.group_tree.focus()
        self.group_tree.delete(*self.group_tree.get_children())
        form = self.current_form()
        for invoice in self.project.invoices:
            if invoice.state != "recognized":
                continue
            amount = money(invoice.total_gross)
            self.group_tree.insert("", "end", iid=invoice.id,
                                   values=(invoice.number, invoice.seller, amount,
                                           "已加入" if form and invoice.id in form.invoice_ids else ""))
        for invoice_id in selected:
            if self.group_tree.exists(invoice_id):
                self.group_tree.selection_add(invoice_id)
        if focused and self.group_tree.exists(focused):
            self.group_tree.focus(focused)
        self.refresh_payment_tree()
        if selected:
            self.on_group_invoice_selected()

    def current_form(self):
        if not self.project:
            return None
        return next((form for form in self.project.reimbursement_forms
                     if form.id == self.selected_group.get()), None)

    def group_changed(self, event=None):
        if not hasattr(self, "group_assignment"):
            return
        label = self.group_assignment.get()
        self.selected_group.set(self.group_label_to_id.get(label, ""))
        self.refresh_group_tree()
        self.fill_group_choices()

    def fill_group_choices(self):
        if not self.project:
            return
        forms = self.project.reimbursement_forms
        labels = {form.display_name: form.id for form in forms}
        self.group_label_to_id = labels
        values = list(labels)
        selected_form = self.current_form()
        for name in ("group_assignment", "preview_group_combo", "export_group_combo"):
            combo = getattr(self, name, None)
            if combo and combo.winfo_exists():
                combo["values"] = values
                if name == "group_assignment":
                    combo.set(selected_form.display_name if selected_form else (values[0] if values else ""))
        if not forms:
            self.selected_group.set("")
            return
        if self.selected_group.get() not in {form.id for form in forms}:
            self.selected_group.set(forms[0].id)
        selected_form = self.current_form()
        for name in ("preview_group_combo", "export_group_combo"):
            combo = getattr(self, name, None)
            if combo and combo.winfo_exists():
                combo.set(selected_form.display_name if selected_form else "")
        if hasattr(self, "group_assignment") and self.group_assignment.winfo_exists():
            self.group_assignment.set(selected_form.display_name if selected_form else "")

    def refresh_export_step(self):
        if not hasattr(self, "export_tree"):
            return
        group = self.selected_group.get()
        self.export_tree.delete(*self.export_tree.get_children())
        try:
            invoices = self.project.export_invoices(group)
        except ValueError:
            invoices = []
        for invoice in invoices:
            self.export_tree.insert("", "end", iid=invoice.id,
                                    values=(invoice.number, invoice.seller, len(invoice.items),
                                            money(invoice.total_gross)))
        total_rows = sum(len(invoice.items) for invoice in invoices)
        total = sum((decimal(invoice.total_gross) for invoice in invoices), decimal("0"))
        form = self.current_form()
        self.export_summary.set(f"{form.display_name if form else '未选择报销单'}    {len(invoices)} 张发票    {total_rows} 项明细")
        self.export_subtitle.set(f"验收单合计：{money(total)} 元    ·    项目版本：{self.project.revision}")
        if hasattr(self, "output_tree"):
            self.output_tree.delete(*self.output_tree.get_children())
            for index, record in enumerate(reversed(self.project.exports)):
                if record.get("group") != group:
                    continue
                self.output_tree.insert("", "end", iid=str(index),
                                        values=(record.get("created", ""), record.get("display_name", group), record.get("rows", ""),
                                                record.get("total", ""), record.get("path", "")))

    def refresh_payment_tree(self, event=None):
        tree = getattr(self, "payment_tree", None)
        if not tree or not tree.winfo_exists() or not self.project:
            return
        selected_records = set(tree.selection())
        tree.delete(*tree.get_children())
        for record in self.project.payment_records:
            linked = len(record.invoice_ids)
            recognition = " · 已识别" if record.recognition else ""
            tree.insert("", "end", iid=record.id,
                        values=(record.display_name, f"{linked} 张{recognition}"))
        for record_id in selected_records:
            if tree.exists(record_id):
                tree.selection_add(record_id)

    def on_payment_selected(self, event=None):
        if not self.payment_tree:
            return
        selected = self.payment_tree.selection()
        focused = self.payment_tree.focus()
        record_id = focused if focused in selected else (selected[0] if selected else "")
        self.payment_preview_record_id = record_id
        self.payment_preview_page = 0
        self.payment_preview_zoom = 1.0
        self.load_payment_preview(record_id)
        record = next((item for item in self.project.payment_records if item.id == record_id), None)
        linked = [invoice_id for invoice_id in (record.invoice_ids if record else [])
                  if any(invoice.id == invoice_id for invoice in self.project.invoices)]
        selected_invoice = self.group_tree.focus() if self.group_tree else ""
        invoice_id = selected_invoice if selected_invoice in linked else (linked[0] if linked else "")
        self.load_linked_invoice_preview(invoice_id)

    def on_group_invoice_selected(self, event=None):
        if not self.group_tree:
            return
        selected = self.group_tree.selection()
        focused = self.group_tree.focus()
        invoice_id = focused if focused in selected else (selected[0] if selected else "")
        self.linked_invoice_preview_zoom = 1.0
        self.load_linked_invoice_preview(invoice_id)
        if not invoice_id or not self.project:
            self.load_payment_preview("")
            return
        linked = [record for record in self.project.payment_records if invoice_id in record.invoice_ids]
        selected_records = self.payment_tree.selection() if self.payment_tree else ()
        focused_record = self.payment_tree.focus() if self.payment_tree else ""
        record_id = next((record.id for record in linked if record.id == focused_record), "")
        if not record_id:
            record_id = next((record.id for record in linked if record.id in selected_records), "")
        if not record_id and linked:
            record_id = linked[0].id
        self.payment_preview_record_id = record_id
        self.payment_preview_page = 0
        self.payment_preview_zoom = 1.0
        self.load_payment_preview(record_id)

    def load_linked_invoice_preview(self, invoice_id, page=0):
        self.linked_invoice_preview_id = invoice_id or ""
        self.linked_invoice_preview_page = page
        invoice = next((item for item in self.project.invoices if item.id == invoice_id), None)
        source = None
        message = "选择发票以预览"
        if invoice:
            if any(invoice_id in record.invoice_ids for record in self.project.payment_records):
                source = next((Path(path) for path in invoice.sources
                               if path.lower().endswith(".pdf") and Path(path).is_file()), None)
                message = "该发票没有可预览的 PDF 原件"
            else:
                message = "该发票尚未关联付款记录"
        canvas = self.linked_invoice_preview_canvas
        key = (source, page) if source else None
        canvas.zoom = self.linked_invoice_preview_zoom
        canvas.schedule()
        if key is not None and key == canvas.request:
            return
        self.linked_invoice_preview_image = None
        self.linked_invoice_preview_pages = 0
        self.linked_invoice_preview_page_label.set("0 / 0")
        status = "正在加载发票" if source else message
        self.linked_invoice_preview_status.set(status)

        def ready(image, pages, error):
            self.linked_invoice_preview_image = image
            self.linked_invoice_preview_pages = pages
            self.linked_invoice_preview_page_label.set(f"{page + 1 if pages else 0} / {pages}")
            self.linked_invoice_preview_status.set(error or ("预览就绪" if pages else message))

        canvas.load(key, partial(render_page, source, page, 3000) if source else None, ready, status)

    def zoom_payment_preview(self, event, side):
        if side == "payment":
            canvas = self.payment_preview_canvas
        else:
            canvas = self.linked_invoice_preview_canvas
        canvas.zoom = max(0.5, min(3.0, canvas.zoom * (1.2 if event.delta > 0 else 1 / 1.2)))
        if side == "payment":
            self.payment_preview_zoom = canvas.zoom
        else:
            self.linked_invoice_preview_zoom = canvas.zoom
        canvas.schedule()
        return "break"

    def change_linked_invoice_preview_page(self, offset):
        target = self.linked_invoice_preview_page + offset
        if 0 <= target < self.linked_invoice_preview_pages:
            self.load_linked_invoice_preview(self.linked_invoice_preview_id, target)

    def load_payment_preview(self, record_id):
        self.payment_preview_record_id = record_id or ""
        record = next((item for item in self.project.payment_records if item.id == record_id), None)
        page = self.payment_preview_page
        canvas = self.payment_preview_canvas
        key = (record.source, page) if record else None
        canvas.zoom = self.payment_preview_zoom
        canvas.schedule()
        if key is not None and key == canvas.request:
            return
        self.payment_preview_image = None
        self.payment_preview_pages = 0
        self.payment_preview_page_label.set("0 / 0")
        message = "正在加载预览" if record else "选择付款记录以预览"
        self.payment_preview_status.set(message)

        def ready(image, pages, error):
            self.payment_preview_image = image
            self.payment_preview_pages = pages
            self.payment_preview_page_label.set(f"{page + 1 if pages else 0} / {pages}")
            self.payment_preview_status.set(error or ("预览就绪" if pages else message))

        reader = partial(render_payment_page, Path(record.source), page) if record else None
        canvas.load(key, reader, ready, message)

    def change_payment_preview_page(self, offset):
        target = self.payment_preview_page + offset
        if not 0 <= target < self.payment_preview_pages:
            return
        self.payment_preview_page = target
        self.load_payment_preview(self.payment_preview_record_id)

    def recognize_selected_payments(self):
        if not self.guard() or not self.project or not self.payment_tree:
            return
        record_ids = list(self.payment_tree.selection())
        if not record_ids:
            messagebox.showinfo("选择付款记录", "请先在右侧列表中选择一份或多份付款记录。", parent=self)
            return
        if not self.settings.get("api_key"):
            self.api_dialog()
            return
        form = self.current_form()
        if not form or not form.invoice_ids:
            messagebox.showinfo("先加入发票", "请先将待匹配发票加入当前报销单。", parent=self)
            return
        invoice_lookup = {invoice.id: invoice for invoice in self.project.invoices}
        invoices = [invoice_lookup[identifier] for identifier in form.invoice_ids
                    if identifier in invoice_lookup
                    and invoice_lookup[identifier].state == "recognized"
                    and invoice_lookup[identifier].number]
        if not invoices:
            messagebox.showinfo("没有可比对的发票", "请先识别发票后再分析付款记录。", parent=self)
            return
        if not messagebox.askyesno(
            "AI识别付款记录",
            f"将所选 {len(record_ids)} 份凭证页面发送到当前配置的图像识别 API，"
            "并与项目中的已识别发票进行比较。模型只会提出关联建议，不会直接修改关联。继续吗？",
            parent=self,
        ):
            return
        config = dict(self.settings)
        candidates = [{
            "number": invoice.number,
            "total_gross": invoice.total_gross or "",
            "item_names": list(dict.fromkeys(
                display_item_name(invoice.items, index).strip()
                for index in range(len(invoice.items))
                if display_item_name(invoice.items, index)
                and display_item_name(invoice.items, index).strip()
            )),
        } for invoice in invoices]

        def work():
            project = copy.deepcopy(self.project)
            recommendations = []
            failures = []
            recognized_results = {}
            for record_id in record_ids:
                if self.cancel.is_set():
                    break
                record = next((item for item in project.payment_records if item.id == record_id), None)
                if not record:
                    continue
                try:
                    result = recognize_payment_record(
                        Path(record.source), config, candidates, self.cancel,
                        lambda text: self.events.put(("status", text)),
                    )
                    record.recognition = result
                    recognized_results[record.id] = result
                    invoice_ids = [
                        invoice.id for invoice in invoices
                        if invoice.number in result["matched_invoice_numbers"]
                    ]
                    match_details = {
                        match["invoice_number"]: match
                        for match in result.get("invoice_matches", [])
                    }
                    recommendations.append({
                        "record_id": record.id,
                        "source": record.display_name,
                        "invoice_ids": invoice_ids,
                        "reasoning": result.get("reasoning", ""),
                        "recognition": result,
                        "match_details": match_details,
                    })
                except Cancelled:
                    break
                except Exception as exc:
                    failures.append(f"{record.display_name}：{exc}")
            invoice_by_number = {invoice.number: invoice for invoice in invoices}
            recommendation_by_record = {
                suggestion["record_id"]: suggestion for suggestion in recommendations
            }
            for partial_group in unique_partial_payment_groups(recognized_results, candidates):
                invoice = invoice_by_number.get(partial_group["invoice_number"])
                if not invoice:
                    continue
                for linked_record_id in partial_group["record_ids"]:
                    suggestion = recommendation_by_record.get(linked_record_id)
                    if not suggestion:
                        record = next((item for item in project.payment_records
                                       if item.id == linked_record_id), None)
                        if not record:
                            continue
                        suggestion = {
                            "record_id": linked_record_id,
                            "source": record.display_name,
                            "invoice_ids": [],
                            "reasoning": "",
                            "recognition": recognized_results[linked_record_id],
                            "match_details": {},
                        }
                        recommendations.append(suggestion)
                        recommendation_by_record[linked_record_id] = suggestion
                    if invoice.id not in suggestion["invoice_ids"]:
                        suggestion["invoice_ids"].append(invoice.id)
                    suggestion["match_details"][invoice.number] = {
                        "confidence": "high",
                        "evidence": ["item_name_match", "partial_payment_sum"],
                        "reasoning": (
                            f"所选多笔付款名称与发票商品名相符，金额合计 "
                            f"{partial_group['amount']} 元，与该票价税合计相等"
                        ),
                    }
            self.events.put(("project", project))
            self.events.put(("payment_suggestions", (recommendations, failures)))

        self.start(work, f"正在识别 {len(record_ids)} 份付款记录并比对发票")

    def show_payment_suggestions(self, recommendations, failures=()):
        pairs = [
            (suggestion, invoice_id,
             suggestion.get("match_details", {}).get(
                 next((invoice.number for invoice in self.project.invoices
                       if invoice.id == invoice_id), ""), {}
             ))
            for suggestion in recommendations for invoice_id in suggestion["invoice_ids"]
        ]
        if not pairs:
            details = ["未发现可确认的发票关联建议。"]
            details.extend(suggestion["source"] + "：" + (suggestion["reasoning"] or "模型未给出充分匹配依据")
                           for suggestion in recommendations)
            details.extend(failures)
            messagebox.showinfo("AI识别结果", "\n".join(details), parent=self)
            return

        dialog = tk.Toplevel(self)
        dialog.title("确认付款记录关联建议")
        dialog.transient(self)
        dialog.geometry("820x560")
        dialog.minsize(680, 420)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(2, weight=1)
        ttk.Label(
            dialog,
            text="AI建议仅供参考。核对提取信息，取消勾选不应关联的项目后再确认。",
            foreground="#596760", wraplength=760,
        ).grid(row=0, column=0, sticky="w", padx=16, pady=(14, 8))
        details = []
        for suggestion in recommendations:
            result = suggestion.get("recognition", {})
            fields = [
                f"日期 {result.get('date') or '未识别'}",
                f"金额 {result.get('amount') or '未识别'}",
                f"付款方 {result.get('payer') or '未识别'}",
                f"收款方 {result.get('payee') or '未识别'}",
            ]
            if result.get("order_description"):
                fields.append(f"订单/商品 {result['order_description']}")
            if result.get("transaction_id"):
                fields.append(f"流水号 {result['transaction_id']}")
            details.append(f"{suggestion['source']}：{'；'.join(fields)}")
        if failures:
            details.extend("识别失败：" + failure for failure in failures)
        summary = tk.Text(dialog, height=min(5, max(2, len(details))), wrap="word",
                          borderwidth=0, padx=8, pady=6, background="#ffffff",
                          foreground="#27322e")
        summary.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 8))
        summary.insert("1.0", "\n".join(details) or "本次没有可显示的识别字段。")
        summary.configure(state="disabled")
        table = ttk.Treeview(dialog, columns=("payment", "invoice", "amount", "reason"),
                             show="headings", selectmode="browse")
        for key, title, width in (
            ("payment", "付款记录", 210), ("invoice", "建议发票", 230),
            ("amount", "发票价税合计", 120), ("reason", "识别依据", 240),
        ):
            table.heading(key, text=title)
            table.column(key, width=width, anchor="w", stretch=key in ("payment", "reason"))
        table.grid(row=2, column=0, sticky="nsew", padx=16)
        scrollbar = ttk.Scrollbar(dialog, orient="vertical", command=table.yview)
        scrollbar.grid(row=2, column=1, sticky="ns", pady=0)
        table.configure(yscrollcommand=scrollbar.set)
        lookup = {invoice.id: invoice for invoice in self.project.invoices}
        pair_by_row = {}
        for index, (suggestion, invoice_id, match) in enumerate(pairs):
            invoice = lookup.get(invoice_id)
            if not invoice:
                continue
            row_id = str(index)
            evidence_labels = {
                "item_name_match": "商品名",
                "total_exact": "总价相等",
                "split_total_sum": "拆分总价相等",
            }
            evidence = "、".join(
                evidence_labels.get(code, code) for code in match.get("evidence", [])
            )
            confidence = {"high": "高", "medium": "中"}.get(match.get("confidence"), "需复核")
            reason = match.get("reasoning") or suggestion["reasoning"] or "未提供具体说明"
            explanation = f"{confidence}置信 · {evidence or '无结构化证据'} · {reason}"
            table.insert("", "end", iid=row_id,
                         values=(suggestion["source"], invoice.number,
                                 invoice.total_gross or "", explanation))
            pair_by_row[row_id] = (suggestion["record_id"], invoice_id)
        ttk.Label(dialog, text="单击列表行可切换是否应用该关联建议。",
                  foreground="#596760").grid(row=3, column=0, sticky="w", padx=16, pady=(7, 0))
        selected_rows = set(pair_by_row)
        table.tag_configure("selected", background="#e1eee8")
        for row_id in selected_rows:
            table.item(row_id, tags=("selected",))

        def toggle(event):
            row_id = table.identify_row(event.y)
            if not row_id:
                return
            if row_id in selected_rows:
                selected_rows.remove(row_id)
                table.item(row_id, tags=())
            else:
                selected_rows.add(row_id)
                table.item(row_id, tags=("selected",))

        table.bind("<Button-1>", toggle)

        def apply():
            applied = 0
            for row_id in selected_rows:
                record_id, invoice_id = pair_by_row[row_id]
                self.project.link_payment_to_invoice(record_id, invoice_id)
                applied += 1
            if applied:
                self.mark_changed(f"确认AI建议关联 {applied} 项")
            dialog.destroy()
            if failures:
                messagebox.showwarning("部分识别失败", "\n".join(failures), parent=self)

        actions = ttk.Frame(dialog, padding=16)
        actions.grid(row=4, column=0, columnspan=2, sticky="ew")
        ttk.Button(actions, text="取消", command=dialog.destroy).pack(side="right", padx=(8, 0))
        ttk.Button(actions, text="确认所选关联", style="Accent.TButton", command=apply).pack(side="right")
        dialog.bind("<Escape>", lambda event: dialog.destroy())
        dialog.grab_set()
        table.focus_set()

    def import_payment_records(self):
        if not self.guard() or not self.project:
            return
        paths = filedialog.askopenfilenames(
            parent=self, title="选择付款记录", initialdir=HOME_DIR,
            filetypes=[("付款记录", "*.pdf *.jpg *.jpeg *.png"), ("所有文件", "*.*")],
        )
        if not paths:
            return
        project = copy.deepcopy(self.project)
        added = duplicates = 0
        for path in paths:
            try:
                _, created = project.add_payment_record(Path(path))
                added += bool(created)
                duplicates += not created
            except Exception as exc:
                messagebox.showerror("导入失败", f"{Path(path).name}\n{exc}", parent=self)
        project.revision += int(added > 0)
        self.project = project
        self.mark_changed(f"导入付款记录 {added} 份")
        self.status.set(f"导入付款记录 {added} 份，重复 {duplicates} 份")

    def link_selected_payments(self):
        if not self.guard() or not self.project or not hasattr(self, "group_tree"):
            return
        invoice_ids = list(self.group_tree.selection())
        record_ids = list(self.payment_tree.selection()) if hasattr(self, "payment_tree") else []
        if not invoice_ids or not record_ids:
            messagebox.showinfo("选择待关联内容", "请在左侧选择发票，并在右侧选择付款记录。", parent=self)
            return
        for record_id in record_ids:
            for invoice_id in invoice_ids:
                self.project.link_payment_to_invoice(record_id, invoice_id)
        self.mark_changed("关联付款记录")

    def unlink_selected_payments(self):
        if not self.guard() or not self.project or not hasattr(self, "group_tree"):
            return
        invoice_ids = list(self.group_tree.selection())
        record_ids = list(self.payment_tree.selection()) if hasattr(self, "payment_tree") else []
        for record_id in record_ids:
            record = next((item for item in self.project.payment_records if item.id == record_id), None)
            if record:
                for invoice_id in invoice_ids:
                    if invoice_id in record.invoice_ids:
                        self.project.unlink_payment_from_invoice(record_id, invoice_id)
        self.mark_changed("解除付款记录关联")

    def open_payment_source(self, event=None):
        if not hasattr(self, "payment_tree") or not self.payment_tree.selection():
            return
        record_id = self.payment_tree.selection()[0]
        record = next((item for item in self.project.payment_records if item.id == record_id), None)
        if record and Path(record.source).is_file():
            os.startfile(record.source)

    def selected(self):
        if not self.project or not self.selected_id:
            return None
        return next((invoice for invoice in self.project.invoices if invoice.id == self.selected_id), None)

    def select_invoice(self, event=None):
        if self.current_step == 3 and self.review_invoice_combo and self.review_invoice_combo.winfo_exists():
            self.select_invoice_combo()
            return
        if not self.invoice_tree:
            return
        selection = self.invoice_tree.selection()
        if not selection:
            return
        identifier = self.invoice_tree.focus() if self.invoice_tree.focus() in selection else selection[0]
        changed = self.selected_id != identifier
        self.selected_id = identifier
        if self.current_step == 3:
            self.refresh_detail_tree()
            if changed:
                self.page = 0
                self.zoom = 1.0
            self.load_invoice_preview()

    def select_invoice_combo(self, event=None):
        combo = getattr(self, "review_invoice_combo", None)
        if not combo or not combo.winfo_exists():
            return
        identifier = self.review_invoice_labels.get(combo.get())
        if not identifier:
            return
        if self.selected_id != identifier:
            self.page = 0
            self.zoom = 1.0
        self.selected_id = identifier
        self.refresh_detail_tree()
        self.load_invoice_preview()

    def load_invoice_preview(self):
        invoice = self.selected()
        pdf = next((Path(path) for path in invoice.sources
                    if path.lower().endswith(".pdf") and Path(path).is_file()), None) if invoice else None
        self.load_document_page(self.review_canvas, pdf)

    def load_document_page(self, canvas, pdf):
        page = self.page
        key = (pdf, page) if pdf else None
        canvas.zoom = self.zoom
        canvas.fit_page = self.view_mode.get() == "整页"
        canvas.schedule()
        if key is not None and key == canvas.request:
            return
        self.preview_image = None
        self.page_count = 0
        self.page_label.set("读取中" if pdf else "0 / 0")

        def ready(image, pages, error):
            self.preview_image, self.page_count = image, pages
            self.page_label.set(f"{page + 1 if pages else 0} / {pages}")
            if error:
                self.status.set(f"预览读取失败：{error}")

        canvas.load(key, partial(render_page, pdf, page, 2200) if pdf else None, ready,
                    "正在读取页面…" if pdf else "当前没有可预览的 PDF 页面")

    def zoom_preview(self, event):
        self.zoom = max(0.5, min(3.0, self.zoom * (1.2 if event.delta > 0 else 1 / 1.2)))
        canvas = self.review_canvas if self.current_step == 3 else self.preview_canvas
        canvas.zoom = self.zoom
        canvas.schedule()
        return "break"

    def change_page(self, step):
        if not 0 <= self.page + step < self.page_count:
            return
        self.page += step
        if self.current_step == 3:
            self.load_invoice_preview()
        else:
            self.load_group_preview()

    def open_source(self):
        invoice = self.selected()
        source = next((path for path in invoice.sources if Path(path).is_file()), None) if invoice else None
        if source:
            os.startfile(source)

    def import_folder(self):
        if not self.guard():
            return
        folder = filedialog.askdirectory(parent=self, title="选择发票文件夹", initialdir=HOME_DIR)
        if not folder:
            return
        excluded = {"invoice_tool", "发票整理工具", ".venv", ".git", "__pycache__", "build", "dist",
                    "output", "outputs", "sources", "records", ".autosave"}
        files = []
        for base, dirs, names in os.walk(folder):
            dirs[:] = [directory for directory in dirs if directory not in excluded]
            files.extend(Path(base) / name for name in names if Path(name).suffix.lower() in (".pdf", ".xml"))
        self.import_paths(files)

    def import_files(self):
        if not self.guard():
            return
        files = filedialog.askopenfilenames(
            parent=self, initialdir=HOME_DIR, filetypes=[("PDF 和 XML", "*.pdf *.xml"), ("所有文件", "*.*")]
        )
        self.import_paths([Path(path) for path in files])

    def import_reimbursement_forms(self):
        if not self.guard() or not self.project:
            return
        paths = filedialog.askopenfilenames(
            parent=self, initialdir=HOME_DIR, title="选择学校官网报销单",
            filetypes=[("PDF", "*.pdf"), ("所有文件", "*.*")],
        )
        if not paths:
            return
        files = [Path(path) for path in paths]

        def work():
            project = copy.deepcopy(self.project)
            added, duplicates, failures = 0, 0, []
            for index, path in enumerate(files, 1):
                if self.cancel.is_set():
                    break
                try:
                    extracted = extract_reimbursement_pdf_text(path)
                    _, created = project.add_reimbursement_form(path, extracted)
                    added += bool(created)
                    duplicates += not created
                except Exception as exc:
                    failures.append(f"{path.name}：{exc}")
                self.events.put(("status", f"正在读取报销单 {index}/{len(files)}"))
            project.reconcile_reimbursement_forms()
            project.revision += int(added > 0)
            self.events.put(("project", project))
            message = f"已导入 {added} 份报销单，重复 {duplicates} 份。"
            if failures:
                message += "\n" + "\n".join(failures)
            self.events.put(("log", message))

        self.start(work, "正在读取学校报销单")

    def selected_forms(self):
        if not self.project or not self.form_tree:
            return []
        ids = set(self.form_tree.selection())
        return [form for form in self.project.reimbursement_forms if form.id in ids]

    def edit_selected_form(self):
        forms = self.selected_forms()
        if not forms or not self.guard():
            return
        form = forms[0]
        initial = {
            "invoice_numbers": "\n".join(form.invoice_numbers),
            "date": form.date,
            "project_code": form.project_code,
        }

        def commit(values):
            date = values["date"]
            if date:
                datetime.strptime(date, "%Y-%m-%d")
            code = re.sub(r"\s+", "", values["project_code"]).upper()
            if code and not re.fullmatch(r"AQ\d+", code):
                raise ValueError("项目编号应为 AQ 开头的编号")
            numbers = list(dict.fromkeys(re.findall(r"\d{8,30}", values["invoice_numbers"])))
            form.invoice_numbers = numbers
            form.date = date
            form.project_code = code
            form.warnings = []
            form.status = "ready" if numbers and date and code else "needs_review"
            self.project.reconcile_reimbursement_forms()
            self.mark_changed("修改学校报销单识别字段")

        Form(self, "核对学校报销单", [
            ("invoice_numbers", "发票号码（每行一项）"),
            ("date", "报销日期 YYYY-MM-DD"),
            ("project_code", "项目编号"),
        ], initial, commit, multiline=("invoice_numbers",))

    def recognize_selected_forms(self):
        forms = self.selected_forms()
        if not forms or not self.guard() or not self.project:
            return
        if not self.settings.get("api_key"):
            self.api_dialog()
            return
        needs_ocr = [form for form in forms if form.warnings or not form.invoice_numbers
                     or not form.date or not form.project_code]
        if not needs_ocr:
            messagebox.showinfo("无需图像识别", "所选报销单的发票号码、日期和项目编号均已提取。", parent=self)
            return
        if not messagebox.askyesno(
            "使用图像识别",
            f"{len(needs_ocr)} 份报销单存在未提取字段。\n将报销单页面图像发送到当前配置的识别 API，继续吗？",
            parent=self,
        ):
            return
        config = dict(self.settings)
        ids = {form.id for form in needs_ocr}

        def work():
            project = copy.deepcopy(self.project)
            for form in project.reimbursement_forms:
                if form.id not in ids or self.cancel.is_set():
                    continue
                result = recognize_reimbursement_pdf_image(
                    Path(form.source), config, self.cancel,
                    lambda text: self.events.put(("status", text)),
                )
                form.invoice_numbers = list(dict.fromkeys(form.invoice_numbers + result["invoice_numbers"]))
                form.date = result["date"] or form.date
                form.project_code = result["project_code"] or form.project_code
                form.warnings = result["warnings"]
                form.extraction_method = result["extraction_method"]
                form.status = result["status"]
            project.reconcile_reimbursement_forms()
            project.revision += 1
            self.events.put(("project", project))
            self.events.put(("log", "学校报销单图像识别完成，请在第一步核对识别字段与匹配结果。"))

        self.start(work, f"正在识别 {len(ids)} 份学校报销单")

    def import_paths(self, paths):
        if not paths or not self.project:
            return
        paths = sorted(set(Path(path).resolve() for path in paths))
        total = len(paths)

        def work():
            project = copy.deepcopy(self.project)
            added = duplicates = 0
            issues = []
            processed = 0
            for path in paths:
                if self.cancel.is_set():
                    break
                processed += 1
                if path.suffix.lower() not in (".pdf", ".xml"):
                    self.events.put(("status", f"正在检查文件 {processed}/{total}"))
                    continue
                try:
                    invoice, created = project.add_file(path, copy_source=True)
                    if created:
                        added += 1
                        if path.suffix.lower() == ".xml":
                            try:
                                read_xml(invoice, Path(invoice.sources[0]))
                                project.merge_identical(invoice)
                            except Exception as exc:
                                invoice.state = "error"
                                invoice.error = str(exc)
                                issues.append(f"{path.name}：{exc}")
                        project.revision += 1
                    else:
                        duplicates += 1
                except Exception as exc:
                    issues.append(f"{path.name}：{exc}")
                if processed == 1 or processed == total or processed % 5 == 0:
                    self.events.put(("status", f"正在导入 {processed}/{total}"))
            project.reconcile_reimbursement_forms()
            project.events.append({"time": datetime.now().isoformat(timespec="seconds"),
                                   "action": "导入", "added": added, "duplicates": duplicates,
                                   "issues": issues})
            project.events.append({"time": datetime.now().isoformat(timespec="seconds"),
                                   "action": "批量导入完成" if not self.cancel.is_set() else "批量导入已停止",
                                   "processed": processed, "total": total})
            self.events.put(("project", project))
            message = f"导入 {added} 份来源，识别到 {duplicates} 个相同文件，处理 {processed}/{total} 个文件。"
            if issues:
                message += "\n" + "\n".join(issues)
            self.events.put(("log", message))

        self.start(work, "正在复制来源文件并检查重复内容")

    def remove_invoices(self):
        if not self.guard() or not self.invoice_tree:
            return
        identifiers = self.invoice_tree.selection()
        if not identifiers:
            return
        if not messagebox.askyesno("移出项目", f"从项目中移出 {len(identifiers)} 张发票？原始来源文件保留。", parent=self):
            return
        self.project.remove(identifiers)
        self.selected_id = None
        self.mark_changed("移出发票")

    def recognize_selected(self):
        if self.invoice_tree:
            self.recognize(list(self.invoice_tree.selection()))

    def recognize_pending(self):
        if self.project:
            ids = [invoice.id for invoice in self.project.invoices if invoice.state in ("pending", "error")]
            self.recognize(ids)

    def recognize(self, identifiers):
        if not self.guard() or not self.project or not identifiers:
            return
        if not self.settings.get("api_key"):
            self.api_dialog()
            return
        if any(self.project.get(identifier).items for identifier in identifiers):
            if not messagebox.askyesno("重新识别", "重新识别会替换当前明细并取消核对状态。是否继续？", parent=self):
                return
        config = dict(self.settings)

        def work():
            project = copy.deepcopy(self.project)
            for identifier in identifiers:
                if self.cancel.is_set():
                    break
                original = project.get(identifier)
                candidate = copy.deepcopy(original)
                try:
                    if not any(source.lower().endswith(".pdf") for source in candidate.sources):
                        read_xml(candidate, Path(candidate.sources[0]))
                    else:
                        recognize_pdf(candidate, config, self.cancel,
                                      lambda text: self.events.put(("status", text)))
                    index = project.invoices.index(original)
                    project.invoices[index] = candidate
                    project.merge_identical(candidate)
                    project.reconcile_reimbursement_forms()
                    project.revision += 1
                    self.events.put(("project", copy.deepcopy(project)))
                    self.events.put(("log", f"{candidate.number or '发票'}：识别到 {len(candidate.items)} 项，等待核对。"))
                except Cancelled:
                    break
                except Exception as exc:
                    original.state = "error" if not original.items else original.state
                    original.error = str(exc)
                    if original.items:
                        original.snapshot("重新识别失败，保留旧明细")
                        original.warnings.append("最近一次重新识别失败：" + str(exc))
                    project.revision += 1
                    self.events.put(("project", copy.deepcopy(project)))
                    self.events.put(("log", f"{Path(original.sources[0]).name}：{exc}"))

        self.start(work, f"准备识别 {len(identifiers)} 张发票")

    def new_group(self):
        if not self.guard() or not self.project:
            return
        name = simpledialog.askstring("新建验收单分组", "分组名称", parent=self)
        if not name or not name.strip():
            return
        name = name.strip()
        if name in self.project.groups:
            messagebox.showerror("分组名称重复", "请使用不同的分组名称。", parent=self)
            return
        self.project.groups.append(name)
        self.selected_group.set(name)
        if hasattr(self, "group_assignment"):
            self.group_assignment.set(name)
        self.mark_changed("新建分组")

    def rename_group(self):
        if not self.guard() or not self.project or not self.group_assignment.get():
            return
        old = self.group_assignment.get()
        name = simpledialog.askstring("重命名分组", "新名称", initialvalue=old, parent=self)
        if not name or not name.strip() or name.strip() == old:
            return
        if name.strip() in self.project.groups:
            messagebox.showerror("分组名称重复", "请使用不同的分组名称。", parent=self)
            return
        name = name.strip()
        self.project.groups[self.project.groups.index(old)] = name
        for invoice in self.project.invoices:
            if invoice.group == old:
                invoice.group = name
        if self.selected_group.get() == old:
            self.selected_group.set(name)
        self.mark_changed("重命名分组")

    def delete_group(self):
        if not self.guard() or not self.project or not self.group_assignment.get():
            return
        group = self.group_assignment.get()
        if not messagebox.askyesno("删除分组", f"删除“{group}”并将发票移回未分组？", parent=self):
            return
        self.project.groups.remove(group)
        for invoice in self.project.invoices:
            if invoice.group == group:
                invoice.group = ""
        self.group_assignment.set("")
        self.selected_group.set("")
        self.mark_changed("删除分组")

    def assign_group(self):
        if not self.guard() or not self.project or not hasattr(self, "group_tree"):
            return
        form = self.current_form()
        if not form:
            messagebox.showinfo("选择报销单", "请先导入并选择一份学校报销单。", parent=self)
            return
        identifiers = self.group_tree.selection()
        if not identifiers:
            return
        for identifier in identifiers:
            if not self.project.issues(self.project.get(identifier)):
                self.project.link_invoice_to_form(identifier, form.id)
        self.mark_changed("将发票加入报销单")

    def unassign_group(self):
        if not self.guard() or not self.project or not self.current_form() or not hasattr(self, "group_tree"):
            return
        form = self.current_form()
        for identifier in self.group_tree.selection():
            self.project.unlink_invoice_from_form(identifier, form.id)
        self.mark_changed("将发票从报销单移除")

    def edit_invoice(self):
        invoice = self.selected()
        if not invoice or not self.guard():
            return
        fields = [("number", "发票号码"), ("seller", "供应商"), ("buyer", "购买方"),
                  ("date", "开票日期"), ("total_net", "票面不含税合计"),
                  ("total_tax", "票面税额合计"), ("total_gross", "票面价税合计")]

        def commit(values):
            for key in ("total_net", "total_tax", "total_gross"):
                if values[key]:
                    decimal(values[key])
            invoice.snapshot("修改票面信息")
            for key, value in values.items():
                setattr(invoice, key, (value or None) if key.startswith("total_") else value)
            invoice.state = "recognized"
            self.mark_changed("修改发票信息")

        Form(self, "修改票面信息", fields, invoice.__dict__, commit)

    def edit_item(self, new=False):
        invoice = self.selected()
        if not invoice or not self.guard() or not self.detail_tree:
            return
        selected = self.detail_tree.selection()
        if not new and not selected:
            return
        item = Item() if new else next(item for item in invoice.items if item.id == selected[0])
        fields = [("discount", "折扣项"), ("name", "材料名称"), ("spec", "规格型号"),
                  ("unit", "单位"), ("quantity", "数量"),
                  ("net", "不含税金额"), ("tax", "税额"),
                  ("gross_amount", "折扣含税金额（可单独填写）"), ("page", "来源页码")]

        def commit(values):
            candidate = copy.deepcopy(item)
            page = int(values["page"]) if values["page"] else item.page or 1
            for key, value in values.items():
                setattr(candidate, key, page if key == "page" else value)
            problems = candidate.issues(1)
            if problems:
                raise ValueError("\n".join(problems))
            invoice.snapshot("新增明细" if new else "修改明细")
            for key, value in values.items():
                setattr(item, key, page if key == "page" else value)
            if new:
                invoice.items.append(item)
            invoice.state = "recognized"
            self.mark_changed("新增明细" if new else "修改明细")

        initial = dict(item.__dict__, discount=is_discount_item(item))
        Form(self, "新增发票明细" if new else "编辑发票明细", fields, initial,
             commit, ("name", "spec"), boolean_fields=("discount",))

    def add_item(self):
        self.edit_item(True)

    def delete_item(self):
        invoice = self.selected()
        if not self.guard() or not invoice or not self.detail_tree:
            return
        identifiers = self.detail_tree.selection()
        if not identifiers or not messagebox.askyesno("删除明细", "删除所选发票明细？", parent=self):
            return
        invoice.snapshot("删除明细")
        invoice.items = [item for item in invoice.items if item.id not in identifiers]
        self.mark_changed("删除发票明细")

    def review(self):
        invoice = self.selected()
        if not self.guard() or not invoice or not self.project:
            return
        candidate = copy.deepcopy(invoice)
        candidate.reviewed = True
        issues = self.project.conflicts(invoice) + candidate.issues()
        if issues:
            messagebox.showerror("尚不能确认", "\n".join(issues), parent=self)
            return
        note = ""
        if invoice.warnings or not invoice.complete:
            note = simpledialog.askstring(
                "核对备注", "请记录识别疑点的人工核对结果：\n" + "\n".join(invoice.warnings), parent=self
            )
            if not note or not note.strip():
                return
        invoice.reviewed = True
        invoice.review_note = note.strip()
        invoice.history.append({"time": datetime.now().isoformat(timespec="seconds"),
                                "action": "人工确认全部页面及明细", "note": invoice.review_note})
        self.mark_changed("确认发票明细")
        self.advance_to_next_review_invoice(invoice.id)

    def advance_to_next_review_invoice(self, current_id):
        if not self.project:
            return
        invoices = self.project.invoices
        if len(invoices) <= 1:
            self.status.set("当前发票已核对完成")
            return
        current_index = next(
            (index for index, invoice in enumerate(invoices) if invoice.id == current_id), -1
        )
        ordered = invoices[current_index + 1:] + invoices[:current_index]
        next_invoice = next(
            (invoice for invoice in ordered if self.project.issues(invoice)), None
        )
        if next_invoice is None:
            self.status.set("当前项目的发票已全部核对完成")
            return
        self.select_invoice_id(next_invoice.id)
        self.status.set("已完成当前发票，已跳转到下一张待核对发票")

    def select_invoice_id(self, identifier):
        self.page = 0
        self.zoom = 1.0
        self.selected_id = identifier
        if self.current_step != 3:
            return
        if self.invoice_tree and self.invoice_tree.winfo_exists() and self.invoice_tree.exists(identifier):
            self.invoice_tree.selection_set(identifier)
            self.invoice_tree.focus(identifier)
            self.select_invoice()
            return
        combo = getattr(self, "review_invoice_combo", None)
        if combo and combo.winfo_exists():
            label = next(
                (text for text, value in self.review_invoice_labels.items() if value == identifier), None
            )
            if label:
                combo.set(label)
                self.select_invoice_combo()

    def choose_template(self):
        if not self.guard():
            return
        filename = filedialog.askopenfilename(
            parent=self, title="选择验收单模板", initialdir=HOME_DIR,
            filetypes=[("Excel", "*.xls *.xlsx")]
        )
        if filename and self.project:
            try:
                self.project.install_template(Path(filename))
            except Exception as exc:
                messagebox.showerror("无法使用模板", str(exc), parent=self)
                return
            self.mark_changed("更改验收单模板")
            self.status.set("验收单模板已更新")

    def preview_is_current(self, group):
        preview = self.project.previews.get(group, {}) if self.project else {}
        return bool(self.project
                    and preview.get("rule_version") == EXPORT_RULE_VERSION
                    and preview.get("revision") == self.project.revision
                    and Path(preview.get("pdf", "")).is_file())

    def export_is_current(self, group):
        if not self.project:
            return False
        return any(item.get("group") == group and item.get("revision") == self.project.revision
                   and item.get("rule_version") == EXPORT_RULE_VERSION
                   and Path(item.get("packet_pdf", "")).is_file()
                   and Path(item.get("path", "")).is_dir() for item in self.project.exports)

    def update_preview_status(self):
        if not hasattr(self, "preview_status"):
            return
        group = self.selected_group.get()
        if not group:
            self.preview_status.set("先在“发票分组”中创建并分配发票。")
        elif self.preview_is_current(group):
            self.preview_status.set("预览已与当前项目版本一致。")
        elif group in self.project.previews:
            self.preview_status.set("项目内容或金额规则已更新，请重新生成预览。")
        else:
            self.preview_status.set("尚无预览。")

    def preview_group_changed(self, event=None):
        self.selected_group.set(self.group_label_to_id.get(self.preview_group_var.get(), ""))
        self.page = 0
        self.load_group_preview()
        self.update_preview_status()

    def export_group_changed(self, event=None):
        self.selected_group.set(self.group_label_to_id.get(self.export_group_var.get(), ""))
        self.refresh_step_summaries()

    def load_group_preview(self):
        if not hasattr(self, "preview_canvas"):
            return
        group = self.selected_group.get()
        preview = self.project.previews.get(group, {}) if self.project and group else {}
        pdf = Path(preview.get("pdf", ""))
        self.load_document_page(self.preview_canvas, pdf if self.preview_is_current(group) and pdf.is_file() else None)

    def generate_preview(self):
        if not self.guard() or not self.project:
            return
        group = self.selected_group.get()
        self.generate_previews([group] if group else [])

    def generate_all_previews(self):
        if not self.guard() or not self.project:
            return
        self.generate_previews([form.id for form in self.project.reimbursement_forms])

    def generate_previews(self, groups):
        if not self.project or not groups:
            messagebox.showinfo("没有可预览的分组", "请先在“发票分组”中创建并分配发票。", parent=self)
            return
        try:
            snapshots = {group: self.project.export_invoices(group) for group in groups}
            template = Path(self.project.template)
            if not template.is_file():
                raise ValueError("验收单模板不存在，请重新选择模板。")
        except Exception as exc:
            messagebox.showerror("无法生成预览", str(exc), parent=self)
            return
        revision = self.project.revision

        def work():
            folder = self.project.root / ".autosave" / "previews"
            project = copy.deepcopy(self.project)
            for group in groups:
                if self.cancel.is_set():
                    break
                form = next(item for item in project.reimbursement_forms if item.id == group)
                output = export_group(template, folder, form.display_name, snapshots[group],
                                      form.date, form.project_code)
                pdf = next(output.glob("*.pdf"))
                project.session_files.append(str(output))
                project.previews[group] = {
                    "revision": revision, "folder": str(output), "pdf": str(pdf),
                    "rule_version": EXPORT_RULE_VERSION,
                    "created": datetime.now().isoformat(timespec="seconds"),
                }
                self.events.put(("project", copy.deepcopy(project)))
                self.events.put(("preview", group))

        self.start(work, f"正在生成 {len(groups)} 份验收单预览")

    def export_current_group(self):
        group = self.selected_group.get()
        self.export_groups([group] if group else [])

    def export_all_groups(self):
        if self.project:
            self.export_groups([form.id for form in self.project.reimbursement_forms])

    def export_groups(self, groups):
        if not self.guard() or not self.project:
            return
        if not groups:
            messagebox.showinfo("没有可生成的分组", "先返回“发票分组”创建并分配发票。", parent=self)
            return
        if not Path(self.project.template).is_file():
            messagebox.showerror("缺少模板", "请先选择有效的验收单模板。", parent=self)
            return
        snapshots = {}
        for group in groups:
            try:
                snapshots[group] = self.project.export_invoices(group)
            except ValueError as exc:
                messagebox.showerror("分组尚未通过核对", f"{group}\n{exc}", parent=self)
                return
        missing_previews = [group for group in groups if not self.preview_is_current(group)]
        if missing_previews:
            messagebox.showerror(
                "预览需要更新",
                "请先在“单据预览”中为以下分组生成最新预览：\n" + "\n".join(missing_previews),
                parent=self,
            )
            return
        template = Path(self.project.template)
        revision = self.project.revision

        def work():
            project = copy.deepcopy(self.project)
            for group in groups:
                if self.cancel.is_set():
                    break
                form = next(item for item in project.reimbursement_forms if item.id == group)
                output = export_group(template, project.root / "output", form.display_name,
                                      snapshots[group], form.date, form.project_code)
                audit = json.loads((output / "明细追溯.json").read_text(encoding="utf-8"))
                acceptance_pdf = next(output.glob("*.pdf"))
                packet_pdf = output / f"{safe_name(form.display_name)}_完整报销册.pdf"
                assemble_packet(form, acceptance_pdf, snapshots[group], project.payment_records, packet_pdf)
                project.exports.append({
                    "group": group, "display_name": form.display_name,
                    "packet_pdf": str(packet_pdf), "revision": revision,
                    "created": datetime.now().isoformat(timespec="seconds"),
                    "rule_version": EXPORT_RULE_VERSION,
                    "rows": audit["item_count"], "total": audit["gross_total"], "path": str(output),
                })
                project.revision = revision
                self.events.put(("project", copy.deepcopy(project)))
                self.events.put(("log", f"{group}：已生成 {audit['item_count']} 项，合计 {audit['gross_total']} 元"))
            self.events.put(("project", project))
            self.events.put(("export_done", project.root / "output"))

        self.start(work, f"正在生成 {len(groups)} 套报销册")

    def open_output_folder(self):
        if self.project:
            output = self.project.root / "output"
            output.mkdir(parents=True, exist_ok=True)
            os.startfile(output)

    def api_dialog(self):
        if not self.guard():
            return
        dialog = tk.Toplevel(self)
        dialog.title("图像识别 API 设置")
        dialog.transient(self)
        dialog.columnconfigure(1, weight=1)
        variables = {}
        for row, (key, label) in enumerate((("base_url", "API 地址"), ("model", "图像模型"),
                                            ("api_key", "API 密钥"))):
            ttk.Label(dialog, text=label).grid(row=row, column=0, padx=16, pady=12, sticky="w")
            var = tk.StringVar(value=self.settings.get(key, ""))
            ttk.Entry(dialog, textvariable=var, width=54,
                      show="*" if key == "api_key" else "").grid(row=row, column=1,
                                                                  padx=(0, 16), pady=12, sticky="ew")
            variables[key] = var
        remember = tk.BooleanVar(value=self.settings.get("remember", False))
        json_mode = tk.BooleanVar(value=self.settings.get("json_mode", True))
        ttk.Checkbutton(dialog, text="在此 Windows 用户下加密保存密钥",
                        variable=remember).grid(row=3, column=1, sticky="w", pady=6)
        ttk.Checkbutton(dialog, text="JSON 输出模式", variable=json_mode).grid(
            row=4, column=1, sticky="w", pady=6)
        status = tk.StringVar()
        ttk.Label(dialog, textvariable=status, wraplength=480).grid(
            row=5, column=0, columnspan=2, padx=16, pady=6)

        def values():
            value = {key: variable.get().strip() for key, variable in variables.items()}
            endpoint(value["base_url"])
            value.update(remember=remember.get(), json_mode=json_mode.get())
            return value

        def save():
            try:
                value = values()
                preferences.save(self.settings_path, value)
                self.settings = value
                dialog.destroy()
            except Exception as exc:
                messagebox.showerror("设置无效", str(exc), parent=dialog)

        def test():
            try:
                value = values()
            except Exception as exc:
                status.set(str(exc))
                return
            status.set("正在测试图像输入…")
            test_button.configure(state="disabled")
            result_queue = queue.Queue()

            def run():
                try:
                    image = Image.new("RGB", (600, 200), "white")
                    draw = ImageDraw.Draw(image)
                    try:
                        font = ImageFont.truetype("arial.ttf", 54)
                    except OSError:
                        font = ImageFont.load_default()
                    draw.text((30, 45), "42.48 + 0.42", fill="black", font=font)
                    data = call_api(value, image,
                                    'Read two numbers from the image. Return JSON: {"left":"...", "right":"..."}.')
                    if decimal(data.get("left")) != decimal("42.48") or decimal(data.get("right")) != decimal("0.42"):
                        raise ValueError("接口可连接，但图像识别测试未通过")
                    result_queue.put("图像识别测试通过")
                except Exception as exc:
                    result_queue.put(str(exc))

            def poll_result():
                if not dialog.winfo_exists():
                    return
                try:
                    status.set(result_queue.get_nowait())
                    test_button.configure(state="normal")
                except queue.Empty:
                    dialog.after(100, poll_result)

            threading.Thread(target=run, daemon=True).start()
            dialog.after(100, poll_result)

        buttons = ttk.Frame(dialog, padding=16)
        buttons.grid(row=6, column=0, columnspan=2, sticky="e")
        test_button = ttk.Button(buttons, text="测试图像识别", command=test)
        test_button.pack(side="left", padx=8)
        ttk.Button(buttons, text="保存设置", command=save, style="Accent.TButton").pack(side="left")
        dialog.grab_set()

    def start(self, work, label):
        if self.busy:
            return
        self.busy = True
        self.cancel.clear()
        self.update_nav()
        if self.project:
            self.update_footer_buttons()
        self.progress.grid()
        self.progress.start(24)
        self.status.set(label)
        self.stop_button.grid()
        self.stop_button.configure(state="normal")

        def run():
            try:
                work()
            except Exception as exc:
                logging.exception("Background operation failed")
                self.events.put(("error", str(exc)))
            finally:
                self.events.put(("done", None))

        threading.Thread(target=run, daemon=True).start()

    def cancel_job(self):
        if self.busy:
            self.cancel.set()
            self.status.set("已请求停止，正在等待当前文件处理结束")
            self.stop_button.configure(state="disabled")

    def poll(self):
        try:
            # Bound UI work per tick so a burst of progress events cannot
            # starve repainting, input, or the close handler.
            for _ in range(24):
                kind, value = self.events.get_nowait()
                if kind == "project":
                    self.project = value
                    self.current_step = value.current_step
                    self.selected_id = self.selected_id if self.selected() else None
                    self.save()
                elif kind == "status":
                    self.status.set(value)
                elif kind == "log":
                    self.log_messages.append(value)
                    if self.current_step == 3 and hasattr(self, "log_text"):
                        self.set_text(self.log_text, "\n\n".join(self.log_messages[-200:]))
                    self.status.set(value.split("\n", 1)[0])
                elif kind == "error":
                    messagebox.showerror("处理失败", value, parent=self)
                    self.status.set("处理失败：" + value)
                elif kind == "preview":
                    self.selected_group.set(value)
                    self.page = 0
                    self.load_group_preview()
                    self.update_preview_status()
                elif kind == "payment_suggestions":
                    recommendations, failures = value
                    self.show_payment_suggestions(recommendations, failures)
                elif kind == "export_done":
                    self.status.set(f"已生成文件：{value}")
                    self.refresh_visible_step()
                elif kind == "done":
                    self.busy = False
                    self.progress.stop()
                    self.progress.grid_remove()
                    self.stop_button.configure(state="disabled")
                    self.stop_button.grid_remove()
                    self.refresh_visible_step()
                    self.update_nav()
                    if self.cancel.is_set():
                        self.status.set("任务已停止，已完成的项目进度已自动保存")
                    if self._close_after_task:
                        self._close_after_task = False
                        self.after_idle(self.close)
                        break
        except queue.Empty:
            pass
        if not self._closing:
            self._poll_after_id = self.after(100, self.poll)

    def selected_id_value(self):
        return self.selected_id

    def guard(self):
        if self.busy:
            messagebox.showinfo("任务处理中", "请等待当前任务结束。", parent=self)
            return False
        return True


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (OSError, AttributeError):
        pass
    data_dir = Path(os.environ.get("LOCALAPPDATA", str(APP_DIR))) / "InvoiceOrganizer"
    data_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=data_dir / "application.log", level=logging.WARNING, encoding="utf-8")
    kernel = ctypes.windll.kernel32
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    mutex_name = "Local\\InvoiceOrganizer_" + hashlib.sha256(str(APP_DIR).encode("utf-8")).hexdigest()[:24]
    mutex = kernel.CreateMutexW(None, False, mutex_name)
    if kernel.GetLastError() == 183:
        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo("发票整理工具", "工具已经运行，请切换到已打开的窗口。")
        root.destroy()
        kernel.CloseHandle(mutex)
        return
    try:
        project_path = Path(sys.argv[1]) if len(sys.argv) > 1 else None
        app = App(project_path)
        app.mainloop()
    except Exception as exc:
        logging.exception("Application failed")
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("无法启动", str(exc))
        root.destroy()
    finally:
        if mutex:
            kernel.CloseHandle(mutex)


if __name__ == "__main__":
    main()
