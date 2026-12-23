"""Standalone desktop GUI for exporting UESTC EAMS enrollment & weight snapshots.

Purely factual export (no weight prediction or bidding recommendation).
Designed to be packaged into a single Windows `.exe` via PyInstaller.
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Any

import export_elect_snapshot as exp
from eams_auth import DEFAULT_ENTRY_URL, find_default_browser_executable


def _enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class SnapshotExporterGUI:
    """Native Tkinter desktop window for exporting enrollment snapshots."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("电子科大选课与权重快照导出工具")
        self.root.geometry("920x660")
        self.root.minsize(780, 560)

        self.last_output: Path | None = None
        self.is_running = False

        self.source_var = tk.StringVar(value="browser")
        self.format_var = tk.StringVar(value="xlsx")
        self.auto_open_dir_var = tk.BooleanVar(value=True)

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        default_path = exp.EXPORTS_DIR / f"选课快照_{stamp}.xlsx"
        self.output_var = tk.StringVar(value=str(default_path))

        self.status_var = tk.StringVar(value="就绪：请选择数据来源后点击「开始抓取并导出」")

        self._setup_styles()
        self._build_ui()
        self.format_var.trace_add("write", self._on_format_changed)

    def _setup_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            if "vista" in style.theme_names():
                style.theme_use("vista")
            elif "clam" in style.theme_names():
                style.theme_use("clam")
        except Exception:
            pass

        default_font = ("Microsoft YaHei UI", 9)
        style.configure(".", font=default_font)
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 14, "bold"), foreground="#0F172A")
        style.configure("Sub.TLabel", font=("Microsoft YaHei UI", 9), foreground="#475569")
        style.configure("Primary.TButton", font=("Microsoft YaHei UI", 10, "bold"), padding=(14, 6))
        style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("Treeview", rowheight=24)

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=14)
        outer.pack(fill=tk.BOTH, expand=True)

        # Header
        header = ttk.Frame(outer)
        header.pack(fill=tk.X, pady=(0, 10))
        ttk.Label(header, text="电子科大选课与权重快照导出工具", style="Title.TLabel").pack(anchor=tk.W)
        ttk.Label(
            header,
            text="导出当前客观选课情况、人数/容量与已投权重，并在最后一列留空「最后是否选中」用于后续统计（不含权重预测）。",
            style="Sub.TLabel",
        ).pack(anchor=tk.W, pady=(2, 0))

        # Options panel
        opt_frame = ttk.LabelFrame(outer, text="导出设置", padding=10)
        opt_frame.pack(fill=tk.X, pady=(0, 10))

        # Row 0: Data source
        row0 = ttk.Frame(opt_frame)
        row0.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(row0, text="数据来源：", width=10).pack(side=tk.LEFT)
        ttk.Radiobutton(row0, text="打开浏览器登录教务系统", variable=self.source_var, value="browser").pack(side=tk.LEFT, padx=(0, 14))
        ttk.Radiobutton(row0, text="演示数据（离线体验）", variable=self.source_var, value="demo").pack(side=tk.LEFT)

        # Row 1: Default browser info & format
        row1 = ttk.Frame(opt_frame)
        row1.pack(fill=tk.X, pady=(0, 6))
        def_exe = find_default_browser_executable()
        def_label = f"系统默认 ({Path(def_exe).name})" if def_exe else "系统默认 (自动回退 Edge/Chrome)"
        ttk.Label(row1, text="登录浏览器：", width=10).pack(side=tk.LEFT)
        ttk.Label(row1, text=def_label, foreground="#334155").pack(side=tk.LEFT, padx=(0, 24))
        ttk.Label(row1, text="导出格式：").pack(side=tk.LEFT)
        ttk.Radiobutton(row1, text="Excel (.xlsx，含统计公式与下拉框)", variable=self.format_var, value="xlsx").pack(side=tk.LEFT, padx=(4, 14))
        ttk.Radiobutton(row1, text="CSV (.csv)", variable=self.format_var, value="csv").pack(side=tk.LEFT)

        # Row 2: Output path
        row2 = ttk.Frame(opt_frame)
        row2.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(row2, text="保存路径：", width=10).pack(side=tk.LEFT)
        ttk.Entry(row2, textvariable=self.output_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        ttk.Button(row2, text="浏览...", width=9, command=self._choose_output).pack(side=tk.LEFT)

        # Row 3: Auto-open dir
        row3 = ttk.Frame(opt_frame)
        row3.pack(fill=tk.X, pady=(4, 0))
        ttk.Checkbutton(row3, text="导出完成后自动打开所在文件夹", variable=self.auto_open_dir_var).pack(side=tk.LEFT, padx=(74, 0))

        # Action bar
        act_bar = ttk.Frame(outer)
        act_bar.pack(fill=tk.X, pady=(0, 8))
        self.btn_run = ttk.Button(act_bar, text="开始抓取并导出", style="Primary.TButton", command=self._start_export)
        self.btn_run.pack(side=tk.LEFT)
        self.btn_open_file = ttk.Button(act_bar, text="打开导出文件", state=tk.DISABLED, command=self._open_last_file)
        self.btn_open_file.pack(side=tk.LEFT, padx=(10, 0))
        self.btn_open_dir = ttk.Button(act_bar, text="打开导出目录", command=self._open_exports_dir)
        self.btn_open_dir.pack(side=tk.LEFT, padx=(8, 0))

        self.progress = ttk.Progressbar(act_bar, mode="indeterminate", length=180)
        self.progress.pack(side=tk.RIGHT, padx=(10, 0))
        ttk.Label(act_bar, textvariable=self.status_var, foreground="#334155").pack(side=tk.RIGHT, padx=(8, 0))

        # Preview table (elected courses)
        preview_frame = ttk.LabelFrame(outer, text="已选课程预览（导出后可在 Excel 最后一列「最后是否选中」填写 是/否）", padding=6)
        preview_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        cols = ("platform", "name", "kind", "credits", "teachers", "count", "weight", "final")
        self.tree = ttk.Treeview(preview_frame, columns=cols, show="headings", selectmode="browse")
        col_specs = [
            ("platform", "平台", 72, tk.CENTER),
            ("name", "课程名称", 220, tk.W),
            ("kind", "性质", 56, tk.CENTER),
            ("credits", "学分", 52, tk.CENTER),
            ("teachers", "教师", 130, tk.W),
            ("count", "已选/容量", 82, tk.CENTER),
            ("weight", "已投权重", 76, tk.CENTER),
            ("final", "最后是否选中", 96, tk.CENTER),
        ]
        for cid, label, width, anchor in col_specs:
            self.tree.heading(cid, text=label)
            self.tree.column(cid, width=width, anchor=anchor)

        yscroll = ttk.Scrollbar(preview_frame, orient=tk.VERTICAL, command=self.tree.yview)
        xscroll = ttk.Scrollbar(preview_frame, orient=tk.HORIZONTAL, command=self.tree.xview)
        self.tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)

        self.tree.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        preview_frame.rowconfigure(0, weight=1)
        preview_frame.columnconfigure(0, weight=1)

        # Log panel
        log_frame = ttk.LabelFrame(outer, text="运行日志", padding=4)
        log_frame.pack(fill=tk.X)
        self.log_box = scrolledtext.ScrolledText(log_frame, height=6, font=("Consolas", 9), state=tk.DISABLED)
        self.log_box.pack(fill=tk.X)

        self._append_log("程序已启动。提示：选择「打开浏览器登录教务系统」前，请先关闭其他浏览器里已打开的选课页面，以免重复登录互踢。")

    def _on_format_changed(self, *_args: Any) -> None:
        fmt = self.format_var.get().lower()
        cur = self.output_var.get().strip()
        if not cur:
            return
        p = Path(cur)
        target_suffix = f".{fmt}"
        if p.suffix.lower() != target_suffix:
            self.output_var.set(str(p.with_suffix(target_suffix)))

    def _choose_output(self) -> None:
        fmt = self.format_var.get().lower()
        cur = Path(self.output_var.get().strip() or (exp.EXPORTS_DIR / f"选课快照.{fmt}"))
        filetypes = (
            [("Excel 工作簿", "*.xlsx"), ("所有文件", "*.*")]
            if fmt == "xlsx"
            else [("CSV 文件", "*.csv"), ("所有文件", "*.*")]
        )
        chosen = filedialog.asksaveasfilename(
            title="选择导出文件保存位置",
            initialdir=str(cur.parent if cur.parent.exists() else exp.EXPORTS_DIR),
            initialfile=cur.name,
            defaultextension=f".{fmt}",
            filetypes=filetypes,
        )
        if chosen:
            self.output_var.set(chosen)

    def _append_log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_box.configure(state=tk.NORMAL)
        self.log_box.insert(tk.END, f"[{ts}] {msg}\n")
        self.log_box.see(tk.END)
        self.log_box.configure(state=tk.DISABLED)

    def _ui_log(self, msg: str) -> None:
        self.root.after(0, lambda: (self._append_log(msg), self.status_var.set(msg)))

    def _populate_preview(self, records: list[dict[str, Any]]) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        elected = sorted(
            [r for r in records if r["elected"]],
            key=lambda r: (r["platform"], r["no"], r["id"]),
        )
        for rec in elected:
            row = rec["row"]
            sc_str = "" if row[12] == "" else str(row[12])
            lc_str = "" if row[13] == "" else str(row[13])
            count_text = f"{sc_str}/{lc_str}" if (sc_str or lc_str) else "-"
            weight_text = "" if row[17] == "" else str(row[17])
            self.tree.insert(
                "",
                tk.END,
                values=(row[1], row[5], row[6], row[8], row[9], count_text, weight_text, "（待填写）"),
            )

    def _set_running(self, running: bool) -> None:
        self.is_running = running
        self.btn_run.configure(state=tk.DISABLED if running else tk.NORMAL)
        if running:
            self.progress.start(12)
        else:
            self.progress.stop()

    def _start_export(self) -> None:
        if self.is_running:
            return
        source = self.source_var.get()
        fmt = self.format_var.get().lower()
        out_raw = self.output_var.get().strip()
        out_path, actual_fmt = exp._resolve_output_path(out_raw or None, fmt)
        self.output_var.set(str(out_path))

        self._set_running(True)
        self._append_log(f"开始任务：来源={source}，格式={actual_fmt}，输出={out_path}")

        def worker() -> None:
            try:
                exported_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                if source == "demo":
                    records, cashes = exp.fetch_snapshot_from_demo(
                        exported_at=exported_at,
                        progress_cb=self._ui_log,
                    )
                else:
                    records, cashes = exp.fetch_snapshot_from_browser(
                        entry_url=DEFAULT_ENTRY_URL,
                        browser_prefer="default",
                        exported_at=exported_at,
                        progress_cb=self._ui_log,
                    )

                self._ui_log(f"正在写入文件：{out_path.name} ...")
                if actual_fmt == "csv":
                    exp.export_to_csv(records, out_path, only_elected=False)
                else:
                    exp.export_to_xlsx(records, cashes, out_path)

                elected_cnt = sum(1 for r in records if r["elected"])
                done_msg = f"导出完成：共 {len(records)} 门课程（已选 {elected_cnt} 门）"

                def on_success() -> None:
                    self.last_output = out_path
                    self.btn_open_file.configure(state=tk.NORMAL)
                    self._populate_preview(records)
                    self._append_log(done_msg)
                    self._append_log(f"已保存至：{out_path}")
                    self.status_var.set(done_msg)
                    self._set_running(False)
                    if self.auto_open_dir_var.get():
                        self._open_exports_dir(out_path.parent)
                    messagebox.showinfo("导出成功", f"{done_msg}\n\n文件已保存至：\n{out_path}")

                self.root.after(0, on_success)
            except Exception as exc:
                err_msg = str(exc)

                def on_error() -> None:
                    self._append_log(f"导出失败：{err_msg}")
                    self.status_var.set("导出失败，请查看运行日志")
                    self._set_running(False)
                    messagebox.showerror("导出失败", err_msg)

                self.root.after(0, on_error)

        threading.Thread(target=worker, daemon=True).start()

    def _open_last_file(self) -> None:
        if self.last_output and self.last_output.exists():
            os.startfile(str(self.last_output))
        else:
            messagebox.showinfo("提示", "尚未生成导出文件，或文件已被移动。")

    def _open_exports_dir(self, folder: Path | None = None) -> None:
        target = folder or (self.last_output.parent if self.last_output else exp.EXPORTS_DIR)
        target.mkdir(parents=True, exist_ok=True)
        os.startfile(str(target))


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    # Optional non-interactive smoke test flag for verifying the frozen `.exe`
    if len(args) >= 2 and args[0] == "--smoke-demo":
        out_path = Path(args[1]).resolve()
        records, cashes = exp.fetch_snapshot_from_demo()
        exp.export_to_xlsx(records, cashes, out_path)
        return 0 if out_path.exists() else 1

    _enable_dpi_awareness()
    root = tk.Tk()
    SnapshotExporterGUI(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
